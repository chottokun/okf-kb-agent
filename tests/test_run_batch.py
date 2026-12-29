"""Tests for scripts/run_batch.sh (agent-neutral runner, probe, watchdog, markers)."""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_batch.sh"


def make_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _executable_tempdir() -> tempfile.TemporaryDirectory[str]:
    """Return a TemporaryDirectory on a filesystem that permits script execution."""
    candidate = tempfile.TemporaryDirectory()
    probe = make_executable(Path(candidate.name) / ".exec_probe", "exit 0\n")
    try:
        res = subprocess.run([str(probe)], capture_output=True, timeout=5)
        if res.returncode == 0:
            probe.unlink(missing_ok=True)
            return candidate
    except OSError:
        pass
    candidate.cleanup()
    fallback_root = ROOT / ".pytest_cache"
    fallback_root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=fallback_root, prefix="run_batch_")


class RunBatchWrapperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _executable_tempdir()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.work_dir = self.base / "work"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        (self.work_dir / "prompt.md").write_text(
            "Collect 3 concepts.\n", encoding="utf-8"
        )

    def run_wrapper(self, *args: str, env: dict[str, str] | None = None):
        merged_env = os.environ.copy()
        for key in (
            "RUN_BATCH_CMD",
            "RUN_BATCH_PROBE_CMD",
            "RUN_BATCH_ERROR_PATTERN",
            "RUN_BATCH_NO_PROBE",
            "RUN_BATCH_MODEL",
            "RUN_BATCH_PROMPT_FILE",
        ):
            merged_env.pop(key, None)
        if env:
            merged_env.update(env)
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=ROOT,
            env=merged_env,
            text=True,
            capture_output=True,
            timeout=20,
        )

    def test_bash_syntax_check_passes(self):
        res = subprocess.run(
            ["bash", "-n", str(SCRIPT)],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_requires_explicit_command_or_env(self):
        res = self.run_wrapper("--work-dir", str(self.work_dir))
        self.assertEqual(res.returncode, 2)
        self.assertIn("RUN_BATCH_CMD", res.stderr)

    def test_custom_command_success_skips_probe_when_unset(self):
        ok_cmd = make_executable(
            self.base / "bin" / "ok_cmd",
            'echo "BATCH_WORK_DONE: $*"\nexit 0\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--poll-interval", "1",
            "--", str(ok_cmd), "arg1",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("PROBE_SKIP", log)
        self.assertNotIn("PROBE_OK", log)
        self.assertIn("BATCH_STARTED pid=", log)
        self.assertIn("BATCH_WORK_DONE: arg1", log)
        self.assertIn("END_REASON:ok", log)
        self.assertIn("EXIT:0", log)

    def test_run_batch_cmd_env_receives_template_vars(self):
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--model", "generic-model",
            "--poll-interval", "1",
            env={
                "RUN_BATCH_CMD": (
                    'echo "MODEL=$RUN_BATCH_MODEL '
                    'PROMPT=$RUN_BATCH_PROMPT_FILE"'
                ),
            },
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("MODEL=generic-model", log)
        self.assertIn(str(self.work_dir / "prompt.md"), log)
        self.assertIn("END_REASON:ok", log)
        self.assertIn("EXIT:0", log)

    def test_probe_fail_on_error_pattern_aborts_before_batch(self):
        marker = self.base / "batch_ran.flag"
        probe_fail = make_executable(
            self.base / "bin" / "probe_fail",
            'echo "HTTP 429 rate limit exceeded"\nexit 0\n',
        )
        batch_cmd = make_executable(
            self.base / "bin" / "batch_cmd",
            f'touch "{marker}"\nexit 0\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--probe-cmd", str(probe_fail),
            "--", str(batch_cmd),
        )
        self.assertEqual(res.returncode, 42)
        self.assertFalse(marker.exists(), "batch command must not run on probe failure")
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("PROBE_FAIL", log)
        self.assertIn("END_REASON:probe_fail", log)
        self.assertIn("EXIT:42", log)
        self.assertNotIn("BATCH_STARTED", log)

    def test_probe_fail_on_nonzero_exit_aborts_before_batch(self):
        marker = self.base / "batch_ran.flag"
        probe_fail = make_executable(
            self.base / "bin" / "probe_fail_rc",
            'echo "unavailable"\nexit 3\n',
        )
        batch_cmd = make_executable(
            self.base / "bin" / "batch_cmd",
            f'touch "{marker}"\nexit 0\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--probe-cmd", str(probe_fail),
            "--", str(batch_cmd),
        )
        self.assertEqual(res.returncode, 42)
        self.assertFalse(marker.exists())
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("PROBE_FAIL", log)
        self.assertIn("END_REASON:probe_fail", log)
        self.assertIn("EXIT:42", log)

    def test_default_error_pattern_kills_hanging_child_and_marks_quota(self):
        probe_ok = make_executable(
            self.base / "bin" / "probe_ok",
            'echo "ready"\nexit 0\n',
        )
        quota_hang = make_executable(
            self.base / "bin" / "quota_hang",
            'echo "step 1: starting"\n'
            'echo "Error: Rate limit reached (429)"\n'
            'sleep 30\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--probe-cmd", str(probe_ok),
            "--idle-timeout", "10",
            "--poll-interval", "1",
            "--kill-grace", "1",
            "--", str(quota_hang),
        )
        self.assertEqual(res.returncode, 43)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("PROBE_OK", log)
        self.assertIn("WATCHDOG_QUOTA:", log)
        self.assertIn("END_REASON:quota", log)
        self.assertIn("EXIT:43", log)

    def test_custom_error_pattern_env_overrides_default(self):
        custom_err = make_executable(
            self.base / "bin" / "custom_err",
            'echo "SENTINEL_BACKOFF triggered"\n'
            'sleep 30\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--idle-timeout", "10",
            "--poll-interval", "1",
            "--kill-grace", "1",
            "--", str(custom_err),
            env={"RUN_BATCH_ERROR_PATTERN": "sentinel_backoff"},
        )
        self.assertEqual(res.returncode, 43)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("END_REASON:quota", log)
        self.assertIn("EXIT:43", log)

    def test_idle_timeout_kills_silent_hanging_child(self):
        silent_hang = make_executable(
            self.base / "bin" / "silent_hang",
            'trap "" TERM\n'
            'sleep 30\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--idle-timeout", "2",
            "--poll-interval", "1",
            "--kill-grace", "1",
            "--", str(silent_hang),
        )
        self.assertEqual(res.returncode, 124)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("WATCHDOG_KILL:", log)
        self.assertIn("END_REASON:idle_timeout", log)
        self.assertIn("EXIT:124", log)

    def test_nonzero_command_exit_without_error_pattern_marks_cmd_fail(self):
        fail_cmd = make_executable(
            self.base / "bin" / "fail_cmd",
            'echo "unexpected failure"\nexit 7\n',
        )
        res = self.run_wrapper(
            "--work-dir", str(self.work_dir),
            "--poll-interval", "1",
            "--", str(fail_cmd),
        )
        self.assertEqual(res.returncode, 7)
        log = (self.work_dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("END_REASON:cmd_fail", log)
        self.assertIn("EXIT:7", log)


if __name__ == "__main__":
    unittest.main()
