"""Deterministic correction patch generation, validation, and atomic apply.

Implements Phase 4 §4.2:
1. Input validation and root confinement (Markdown files only).
2. Exact-match uniqueness check (0 -> target_not_found, >=2 -> ambiguous_target).
3. Unified diff generation and 5-rule static high-impact assessment.
4. Non-destructive pre-apply checks: ``git apply --check`` (or stdlib patch
   verification fallback for non-git KBs), YAML frontmatter syntax check, and
   full-KB ``validate_wiki`` inside a shadow directory.
5. Dry-run branch (never touches canonical files).
6. Atomic apply via same-directory temp file + ``os.replace`` with rollback.
7. Optional incremental sync of the derived SQLite index (if already present).
8. Optional scoped ``git commit`` when ``commit=True`` (CLI only).
9. Append-only audit recording in ``maintenance.sqlite3`` (``correction_records``).

No weight, confidence, or score columns are stored or emitted.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._common import OkfError
from ._maint_schema import (
    CORRECTION_STATUSES,
    MAINT_SCHEMA_SQL,
    MAINT_SCHEMA_VERSION,
    resolve_maint_db_path,
)
from .frontmatter import FrontmatterError, parse_frontmatter
from .model import extract_links
from .suppression import utc_now_iso
from .validate import validate_wiki

__all__ = [
    "CorrectionError",
    "STRUCTURAL_FRONTMATTER_KEYS",
    "apply_correction",
    "assess_correction_impact",
    "list_correction_records",
    "load_correction_spec",
    "render_correction_text",
]

STRUCTURAL_FRONTMATTER_KEYS: frozenset[str] = frozenset({
    "type",
    "basis",
    "sources",
    "verified",
    "generated",
    "relations",
    "event_at",
    "x-okfkb-domain",
    "x-okfkb-revisions",
    "okf_version",
})

_VALID_STATUSES = frozenset(CORRECTION_STATUSES)
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_SKIP_SHADOW_DIRS = frozenset({".okf", ".git"})


class CorrectionError(OkfError, ValueError):
    """Caller-correctable error for ``okf correct`` (exit code 2)."""


@dataclass(frozen=True)
class _FileEdit:
    rel_path: str
    target_path: Path
    old_text: str
    new_text: str
    old_bytes: bytes
    new_bytes: bytes
    file_diff: str
    added_lines: int
    deleted_lines: int


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _make_record_id(
    created_at: str,
    patch_sha256: str,
    reason: str,
    *,
    dry_run: bool,
) -> str:
    """Return a unique record ID per attempt (dry-run vs apply never collide)."""
    payload = (
        f"{created_at}|{patch_sha256}|{reason}|"
        f"{int(dry_run)}|{os.getpid()}|{time.monotonic_ns()}"
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"corr-{digest}"


def _confine_note_path(root: Path, raw_note: str) -> tuple[str, Path]:
    if not isinstance(raw_note, str) or not raw_note.strip():
        raise CorrectionError("note path must be a non-empty string")
    root_resolved = root.resolve()
    raw_path = Path(raw_note)
    candidate = raw_path if raw_path.is_absolute() else (root_resolved / raw_path)
    resolved = candidate.resolve()
    if resolved == root_resolved or root_resolved not in resolved.parents:
        raise CorrectionError(f"note path escapes wiki root: {raw_note}")
    if resolved.suffix.lower() != ".md":
        raise CorrectionError(f"note path must be a .md file: {raw_note}")
    if not resolved.is_file():
        raise CorrectionError(f"note file not found: {raw_note}")
    rel = resolved.relative_to(root_resolved).as_posix()
    return rel, resolved


def load_correction_spec(spec_path: str | Path) -> list[dict[str, str]]:
    """Load and validate a ``--spec`` JSON file containing ``edits``."""
    path = Path(spec_path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError as exc:
        raise CorrectionError(f"cannot read spec file: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CorrectionError(f"invalid spec JSON: {exc}") from exc

    if not isinstance(data, Mapping):
        raise CorrectionError("spec JSON must be an object with an 'edits' list")
    edits = data.get("edits")
    if not isinstance(edits, list) or not edits:
        raise CorrectionError("spec JSON 'edits' must be a non-empty list")

    normalized: list[dict[str, str]] = []
    for idx, item in enumerate(edits):
        if not isinstance(item, Mapping):
            raise CorrectionError(f"spec edits[{idx}] must be an object")
        note = item.get("note")
        old = item.get("old")
        new = item.get("new")
        if not isinstance(note, str) or not note.strip():
            raise CorrectionError(f"spec edits[{idx}].note must be a non-empty string")
        if not isinstance(old, str) or not old:
            raise CorrectionError(f"spec edits[{idx}].old must be a non-empty string")
        if not isinstance(new, str):
            raise CorrectionError(f"spec edits[{idx}].new must be a string")
        if old == new:
            raise CorrectionError(f"spec edits[{idx}]: old and new text are identical")
        normalized.append({"note": note, "old": old, "new": new})
    return normalized


def _generate_unified_diff(rel_path: str, old_text: str, new_text: str) -> str:
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            n=3,
        )
    )
    out: list[str] = []
    for line in diff_lines:
        if line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n\\ No newline at end of file\n")
    return "".join(out)


def _count_diff_changes(diff_text: str) -> tuple[int, int]:
    added = 0
    deleted = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            deleted += 1
    return added, deleted


def _relative_link_counter(body: str, rel_path: str) -> Counter[tuple[str, str | None]]:
    counts: Counter[tuple[str, str | None]] = Counter()
    for link in extract_links(body, rel_path):
        if link.external:
            continue
        counts[(link.target, link.resolved)] += 1
    return counts


def _strip_frontmatter_best_effort(text: str) -> tuple[dict[str, Any] | None, str]:
    try:
        meta, body = parse_frontmatter(text)
        return meta, body
    except FrontmatterError:
        return None, text


def assess_correction_impact(
    file_changes: Sequence[tuple[str, str, str, str]],
) -> tuple[bool, list[str]]:
    """Evaluate the 5 static high-impact rules for a set of file changes.

    Each item in ``file_changes`` is ``(rel_path, old_text, new_text, file_diff)``.
    Returns ``(high_impact, reasons)``.
    """
    reasons: list[str] = []
    if len(file_changes) > 1:
        reasons.append(f"multiple_files:{len(file_changes)}")

    total_added = 0
    total_deleted = 0
    ratio_triggered = False
    fm_triggered = False
    link_triggered = False

    for rel_path, old_text, new_text, file_diff in file_changes:
        added, deleted = _count_diff_changes(file_diff)
        total_added += added
        total_deleted += deleted
        changed = added + deleted

        total_lines = len(old_text.splitlines())
        if total_lines >= 10 and changed / total_lines > 0.25:
            if not ratio_triggered:
                reasons.append(
                    f"change_ratio_exceeded:{rel_path}({changed}/{total_lines})"
                )
                ratio_triggered = True

        old_meta, old_body = _strip_frontmatter_best_effort(old_text)
        new_meta, new_body = _strip_frontmatter_best_effort(new_text)
        if old_meta is not None and new_meta is not None:
            for key in sorted(STRUCTURAL_FRONTMATTER_KEYS):
                old_present = key in old_meta
                new_present = key in new_meta
                if old_present != new_present or old_meta.get(key) != new_meta.get(key):
                    if not fm_triggered:
                        reasons.append(f"frontmatter_structural_key_changed:{key}")
                        fm_triggered = True
                    break

        if not link_triggered:
            old_links = _relative_link_counter(old_body, rel_path)
            new_links = _relative_link_counter(new_body, rel_path)
            if old_links != new_links:
                reasons.append(f"relative_link_changed:{rel_path}")
                link_triggered = True

    if total_added + total_deleted > 10:
        reasons.append(f"diff_lines_exceeded:{total_added + total_deleted}")

    return (bool(reasons), reasons)


def _verify_unified_diff_stdlib(old_text: str, diff_text: str, new_text: str) -> bool:
    """Verify a single-file unified diff using stdlib only."""
    if not diff_text.strip():
        return old_text == new_text
    old_lines = old_text.splitlines(keepends=True)
    diff_lines = diff_text.splitlines(keepends=True)
    result: list[str] = []
    old_idx = 0
    i = 0

    while i < len(diff_lines):
        line = diff_lines[i]
        if line.startswith(("--- ", "+++ ")):
            i += 1
            continue
        match = _HUNK_RE.match(line)
        if not match:
            i += 1
            continue
        start_old = int(match.group(1))
        target_old_idx = max(0, start_old - 1) if start_old > 0 else 0
        if target_old_idx < old_idx or target_old_idx > len(old_lines):
            return False
        result.extend(old_lines[old_idx:target_old_idx])
        old_idx = target_old_idx
        i += 1

        while i < len(diff_lines):
            hline = diff_lines[i]
            if hline.startswith("@@ "):
                break
            if hline.startswith("\\ No newline"):
                if result and result[-1].endswith("\n"):
                    result[-1] = result[-1][:-1]
                i += 1
                continue
            if not hline:
                i += 1
                continue
            tag = hline[0]
            content = hline[1:]
            if tag == " ":
                if old_idx >= len(old_lines):
                    return False
                if old_lines[old_idx] != content:
                    # Handle last line without trailing newline
                    if old_lines[old_idx] + "\n" == content:
                        result.append(content)
                        old_idx += 1
                        i += 1
                        continue
                    return False
                result.append(old_lines[old_idx])
                old_idx += 1
            elif tag == "-":
                if old_idx >= len(old_lines):
                    return False
                if old_lines[old_idx] != content:
                    if old_lines[old_idx] + "\n" == content:
                        old_idx += 1
                        i += 1
                        continue
                    return False
                old_idx += 1
            elif tag == "+":
                result.append(content)
            else:
                return False
            i += 1

    result.extend(old_lines[old_idx:])
    return "".join(result) == new_text


def _detect_git_root(wiki_root: Path) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(wiki_root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout.strip()
    if not raw:
        return None
    return Path(raw).resolve()


def _prefix_diff_paths(diff_text: str, prefix: str) -> str:
    if not prefix or prefix == ".":
        return diff_text
    out: list[str] = []
    for line in diff_text.splitlines(keepends=True):
        if line.startswith("--- a/"):
            out.append(f"--- a/{prefix}/{line[6:]}")
        elif line.startswith("+++ b/"):
            out.append(f"+++ b/{prefix}/{line[6:]}")
        else:
            out.append(line)
    return "".join(out)


def _run_git_apply_check(
    git_root: Path,
    wiki_root: Path,
    patch_diff: str,
) -> tuple[str, list[str]]:
    rel_prefix = ""
    try:
        rel = wiki_root.resolve().relative_to(git_root.resolve()).as_posix()
        if rel != ".":
            rel_prefix = rel
    except ValueError:
        return "skipped_non_git", []

    prefixed = _prefix_diff_paths(patch_diff, rel_prefix)
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "apply", "--check", "-"],
            input=prefixed,
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return "skipped_non_git", []

    if proc.returncode == 0:
        return "passed", []
    msg = (proc.stderr or proc.stdout or "git apply --check failed").strip()
    return "failed", [f"git apply --check: {msg}"]


def _build_shadow_wiki(
    wiki_root: Path,
    shadow_root: Path,
    replacements: Mapping[str, bytes],
) -> None:
    """Populate ``shadow_root`` with new bytes for edited files and symlinks/copies for the rest."""
    root_resolved = wiki_root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SHADOW_DIRS)
        rel_dir = Path(dirpath).relative_to(root_resolved)
        dst_dir = shadow_root / rel_dir
        dst_dir.mkdir(parents=True, exist_ok=True)
        for name in sorted(filenames):
            src_file = Path(dirpath) / name
            rel_file = src_file.relative_to(root_resolved).as_posix()
            dst_file = dst_dir / name
            if rel_file in replacements:
                dst_file.write_bytes(replacements[rel_file])
            else:
                try:
                    os.symlink(src_file, dst_file)
                except (OSError, NotImplementedError):
                    shutil.copy2(src_file, dst_file)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.okf_tmp_",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _suggested_git_command(target_files: Sequence[str], reason: str) -> str:
    quoted_files = " ".join(shlex.quote(p) for p in target_files)
    msg = shlex.quote(f"okf correction: {reason}")
    return f"git add -- {quoted_files} && git commit -m {msg} -- {quoted_files}"


def _run_git_commit(
    git_root: Path | None,
    wiki_root: Path,
    target_files: Sequence[str],
    reason: str,
) -> tuple[str, str | None, list[str]]:
    if git_root is None:
        return "skipped_non_git", None, []
    try:
        rel = wiki_root.resolve().relative_to(git_root.resolve()).as_posix()
        prefix = "" if rel == "." else rel
    except ValueError:
        return "skipped_non_git", None, []

    prefixed_targets = [
        f"{prefix}/{p}" if prefix else p for p in target_files
    ]
    try:
        staged = subprocess.run(
            ["git", "-C", str(git_root), "diff", "--cached", "--name-only", "--", *prefixed_targets],
            capture_output=True,
            text=True,
            check=False,
        )
        if staged.returncode != 0:
            err = (staged.stderr or "git diff --cached failed").strip()
            return "failed", None, [err]
        if staged.stdout.strip():
            return (
                "failed",
                None,
                ["target file(s) already have staged changes; refusing to commit"],
            )

        add_proc = subprocess.run(
            ["git", "-C", str(git_root), "add", "--", *prefixed_targets],
            capture_output=True,
            text=True,
            check=False,
        )
        if add_proc.returncode != 0:
            err = (add_proc.stderr or "git add failed").strip()
            return "failed", None, [err]

        commit_proc = subprocess.run(
            [
                "git",
                "-C",
                str(git_root),
                "commit",
                "-m",
                f"okf correction: {reason}",
                "--",
                *prefixed_targets,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if commit_proc.returncode != 0:
            err = (commit_proc.stderr or commit_proc.stdout or "git commit failed").strip()
            return "failed", None, [err]

        rev = subprocess.run(
            ["git", "-C", str(git_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        sha = rev.stdout.strip() if rev.returncode == 0 else None
        return "committed", sha or None, []
    except (FileNotFoundError, OSError, subprocess.SubprocessError) as exc:
        return "failed", None, [str(exc)]


@contextmanager
def _open_maint_db_rw(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(MAINT_SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO maint_meta(key, value) VALUES('schema_version', ?)",
            (MAINT_SCHEMA_VERSION,),
        )
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _record_correction(
    db_path: Path,
    *,
    record_id: str,
    created_at: str,
    status: str,
    reason: str,
    actor: str,
    target_files: Sequence[str],
    patch_diff: str,
    patch_sha256: str,
    high_impact: bool,
    impact_reasons: Sequence[str],
    forced_high_impact: bool,
    git_apply_check: str,
    patch_check: str,
    frontmatter_check: str,
    validate_check: str,
    validation_errors: Sequence[str],
    db_rebuilt: bool,
    commit_status: str,
    commit_sha: str | None,
) -> None:
    with _open_maint_db_rw(db_path) as conn:
        conn.execute(
            """
            INSERT INTO correction_records(
                record_id, created_at, status, reason, actor,
                target_files_json, patch_diff, patch_sha256,
                high_impact, impact_reasons_json, forced_high_impact,
                git_apply_check, patch_check, frontmatter_check,
                validate_check, validation_errors_json,
                db_rebuilt, commit_status, commit_sha
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                created_at,
                status,
                reason,
                actor,
                json.dumps(list(target_files), ensure_ascii=False),
                patch_diff,
                patch_sha256,
                1 if high_impact else 0,
                json.dumps(list(impact_reasons), ensure_ascii=False),
                1 if forced_high_impact else 0,
                git_apply_check,
                patch_check,
                frontmatter_check,
                validate_check,
                json.dumps(list(validation_errors), ensure_ascii=False),
                1 if db_rebuilt else 0,
                commit_status,
                commit_sha,
            ),
        )


def apply_correction(
    wiki_root: str | Path,
    edits: Sequence[Mapping[str, str]],
    *,
    reason: str,
    dry_run: bool = False,
    force_high_impact: bool = False,
    strict_provenance: bool = False,
    check_evidence: bool = False,
    evidence_dir: str | Path | None = None,
    no_rebuild_db: bool = False,
    db_path: str | Path | None = None,
    maint_db: str | Path | None = None,
    commit: bool = False,
    actor: str = "operator",
    propagate_reaudit: bool = False,
    reaudit_hops: int = 1,
) -> dict[str, Any]:
    """Validate and optionally apply one or more exact-match corrections."""
    root = Path(wiki_root)
    if not root.is_dir():
        raise CorrectionError(f"wiki root directory not found: {wiki_root}")
    if not isinstance(reason, str) or not reason.strip():
        raise CorrectionError("reason must be a non-empty string")
    reason_clean = reason.strip()
    actor_clean = (actor or "operator").strip() or "operator"
    if not edits:
        raise CorrectionError("at least one edit is required")

    # [1] Input validation and path confinement
    grouped: dict[str, tuple[Path, list[tuple[str, str]]]] = {}
    for idx, edit in enumerate(edits):
        note_raw = edit.get("note", "")
        old_val = edit.get("old")
        new_val = edit.get("new")
        if not isinstance(old_val, str) or not old_val:
            raise CorrectionError(f"edit[{idx}].old must be a non-empty string")
        if not isinstance(new_val, str):
            raise CorrectionError(f"edit[{idx}].new must be a string")
        if old_val == new_val:
            raise CorrectionError(f"edit[{idx}]: old and new text are identical")
        rel, resolved = _confine_note_path(root, note_raw)
        if rel not in grouped:
            grouped[rel] = (resolved, [])
        grouped[rel][1].append((old_val, new_val))

    target_files = sorted(grouped.keys())
    maint_db_path = resolve_maint_db_path(root, maint_db)
    created_at = utc_now_iso()

    def _finish(
        *,
        status: str,
        applied: bool,
        patch_diff: str,
        high_impact: bool,
        impact_reasons: list[str],
        git_apply_check: str,
        patch_check: str,
        frontmatter_check: str,
        validate_check: str,
        validation_errors: list[str],
        db_rebuilt: bool,
        commit_status: str,
        commit_sha: str | None,
        commit_errors: list[str] | None = None,
        reaudit_flagged: list[str] | None = None,
    ) -> dict[str, Any]:
        patch_sha = _sha256_text(patch_diff)
        record_id = _make_record_id(
            created_at, patch_sha, reason_clean, dry_run=dry_run
        )
        _record_correction(
            maint_db_path,
            record_id=record_id,
            created_at=created_at,
            status=status,
            reason=reason_clean,
            actor=actor_clean,
            target_files=target_files,
            patch_diff=patch_diff,
            patch_sha256=patch_sha,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            forced_high_impact=bool(high_impact and force_high_impact and not dry_run),
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check=frontmatter_check,
            validate_check=validate_check,
            validation_errors=validation_errors,
            db_rebuilt=db_rebuilt,
            commit_status=commit_status,
            commit_sha=commit_sha,
        )
        commit_info: dict[str, Any] = {
            "status": commit_status,
            "sha": commit_sha,
            "suggested_command": _suggested_git_command(target_files, reason_clean),
        }
        if commit_errors:
            commit_info["errors"] = commit_errors
        payload: dict[str, Any] = {
            "record_id": record_id,
            "status": status,
            "applied": applied,
            "dry_run": dry_run,
            "reason": reason_clean,
            "actor": actor_clean,
            "target_files": target_files,
            "high_impact": high_impact,
            "impact_reasons": impact_reasons,
            "checks": {
                "git_apply_check": git_apply_check,
                "patch_check": patch_check,
                "frontmatter_check": frontmatter_check,
                "validate_check": validate_check,
                "validation_errors": validation_errors,
            },
            "db_rebuilt": db_rebuilt,
            "commit": commit_info,
            "diff": patch_diff,
        }
        if reaudit_flagged is not None:
            payload["reaudit_flagged"] = reaudit_flagged
        return payload

    # [2] Exact-match uniqueness check across all targets
    file_edits: list[_FileEdit] = []
    for rel in target_files:
        resolved, ops = grouped[rel]
        try:
            old_bytes = resolved.read_bytes()
            old_text = old_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise CorrectionError(f"cannot read UTF-8 note {rel}: {exc}") from exc

        working = old_text
        for old_val, new_val in ops:
            count = working.count(old_val)
            if count == 0:
                return _finish(
                    status="target_not_found",
                    applied=False,
                    patch_diff="",
                    high_impact=False,
                    impact_reasons=[],
                    git_apply_check="not_run",
                    patch_check="not_run",
                    frontmatter_check="not_run",
                    validate_check="not_run",
                    validation_errors=[f"{rel}: target text not found"],
                    db_rebuilt=False,
                    commit_status="not_requested",
                    commit_sha=None,
                )
            if count >= 2:
                return _finish(
                    status="ambiguous_target",
                    applied=False,
                    patch_diff="",
                    high_impact=False,
                    impact_reasons=[],
                    git_apply_check="not_run",
                    patch_check="not_run",
                    frontmatter_check="not_run",
                    validate_check="not_run",
                    validation_errors=[
                        f"{rel}: target text matched {count} times (must match exactly once)"
                    ],
                    db_rebuilt=False,
                    commit_status="not_requested",
                    commit_sha=None,
                )
            working = working.replace(old_val, new_val, 1)

        file_diff = _generate_unified_diff(rel, old_text, working)
        added, deleted = _count_diff_changes(file_diff)
        file_edits.append(
            _FileEdit(
                rel_path=rel,
                target_path=resolved,
                old_text=old_text,
                new_text=working,
                old_bytes=old_bytes,
                new_bytes=working.encode("utf-8"),
                file_diff=file_diff,
                added_lines=added,
                deleted_lines=deleted,
            )
        )

    # [3] Unified diff & high-impact assessment
    patch_diff = "".join(fe.file_diff for fe in file_edits)
    high_impact, impact_reasons = assess_correction_impact(
        [(fe.rel_path, fe.old_text, fe.new_text, fe.file_diff) for fe in file_edits]
    )

    if high_impact and not force_high_impact and not dry_run:
        return _finish(
            status="needs_owner_review",
            applied=False,
            patch_diff=patch_diff,
            high_impact=True,
            impact_reasons=impact_reasons,
            git_apply_check="not_run",
            patch_check="not_run",
            frontmatter_check="not_run",
            validate_check="not_run",
            validation_errors=[],
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )

    # [4a] Patch applicability check (git apply --check or stdlib fallback)
    validation_errors: list[str] = []
    git_root = _detect_git_root(root)
    if git_root is not None:
        git_apply_check, git_errors = _run_git_apply_check(git_root, root, patch_diff)
        validation_errors.extend(git_errors)
    else:
        git_apply_check = "skipped_non_git"

    patch_ok = all(
        _verify_unified_diff_stdlib(fe.old_text, fe.file_diff, fe.new_text)
        for fe in file_edits
    )
    patch_check = "passed" if patch_ok else "failed"
    if not patch_ok:
        validation_errors.append("stdlib unified diff verification failed")

    if git_apply_check == "failed" or not patch_ok:
        return _finish(
            status="validation_failed",
            applied=False,
            patch_diff=patch_diff,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check="not_run",
            validate_check="not_run",
            validation_errors=validation_errors,
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )

    # [4b] YAML frontmatter syntax check
    fm_errors: list[str] = []
    for fe in file_edits:
        try:
            parse_frontmatter(fe.new_text)
        except FrontmatterError as exc:
            fm_errors.append(f"{fe.rel_path}: {exc}")
    if fm_errors:
        return _finish(
            status="validation_failed",
            applied=False,
            patch_diff=patch_diff,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check="failed",
            validate_check="not_run",
            validation_errors=fm_errors,
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )
    frontmatter_check = "passed"

    # [4c] Full-KB validate_wiki inside shadow copy
    replacements = {fe.rel_path: fe.new_bytes for fe in file_edits}
    with tempfile.TemporaryDirectory(prefix="okf_shadow_") as tmp_dir:
        shadow_root = Path(tmp_dir) / "wiki"
        _build_shadow_wiki(root, shadow_root, replacements)
        ev_dir: str | Path | None = evidence_dir
        if check_evidence and ev_dir is None and (root / "evidence").is_dir():
            ev_dir = root / "evidence"
        report = validate_wiki(
            shadow_root,
            strict_provenance=strict_provenance,
            check_evidence=check_evidence,
            evidence_dir=ev_dir,
        )
    if not report.ok:
        return _finish(
            status="validation_failed",
            applied=False,
            patch_diff=patch_diff,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check=frontmatter_check,
            validate_check="failed",
            validation_errors=list(report.errors),
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )
    validate_check = "passed"

    # [5] Dry-run branch
    if dry_run:
        status = "needs_owner_review" if (high_impact and not force_high_impact) else "dry_run_ok"
        return _finish(
            status=status,
            applied=False,
            patch_diff=patch_diff,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check=frontmatter_check,
            validate_check=validate_check,
            validation_errors=[],
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )

    # [6] Atomic apply with rollback
    written: list[_FileEdit] = []
    try:
        for fe in file_edits:
            _atomic_write_bytes(fe.target_path, fe.new_bytes)
            written.append(fe)
    except OSError as exc:
        rollback_errors = [f"apply failed: {exc}"]
        for prev in reversed(written):
            try:
                _atomic_write_bytes(prev.target_path, prev.old_bytes)
            except OSError as rb_exc:
                rollback_errors.append(
                    f"rollback failed for {prev.rel_path}: {rb_exc}"
                )
        return _finish(
            status="apply_failed_rolled_back",
            applied=False,
            patch_diff=patch_diff,
            high_impact=high_impact,
            impact_reasons=impact_reasons,
            git_apply_check=git_apply_check,
            patch_check=patch_check,
            frontmatter_check=frontmatter_check,
            validate_check=validate_check,
            validation_errors=rollback_errors,
            db_rebuilt=False,
            commit_status="not_requested",
            commit_sha=None,
        )

    # [6b] Optional needs_reaudit propagation to dependent child notes
    reaudit_flagged: list[str] | None = None
    if propagate_reaudit:
        from .stamp import propagate_needs_reaudit

        prop_result = propagate_needs_reaudit(
            root,
            target_files,
            reason=f"correction:{reason_clean}",
            at=created_at,
            hops=reaudit_hops,
        )
        reaudit_flagged = list(prop_result["flagged"])

    # [7] Derived SQLite sync (only when target DB already exists)
    db_rebuilt = False
    if not no_rebuild_db:
        target_db = Path(db_path) if db_path is not None else (root / ".okf" / "index.sqlite3")
        if target_db.is_file():
            from .sqlite_backend import SQLiteSearchBackend

            backend = SQLiteSearchBackend(root, db_path=target_db, auto_sync=False)
            backend.sync()
            db_rebuilt = True

    # [8] Optional git commit
    commit_status = "not_requested"
    commit_sha: str | None = None
    commit_errors: list[str] = []
    if commit:
        commit_status, commit_sha, commit_errors = _run_git_commit(
            git_root, root, target_files, reason_clean
        )

    # [9] Record and return
    return _finish(
        status="applied",
        applied=True,
        patch_diff=patch_diff,
        high_impact=high_impact,
        impact_reasons=impact_reasons,
        git_apply_check=git_apply_check,
        patch_check=patch_check,
        frontmatter_check=frontmatter_check,
        validate_check=validate_check,
        validation_errors=[],
        db_rebuilt=db_rebuilt,
        commit_status=commit_status,
        commit_sha=commit_sha,
        commit_errors=commit_errors or None,
        reaudit_flagged=reaudit_flagged,
    )


def list_correction_records(
    wiki_root: str | Path,
    *,
    limit: int = 50,
    status: str | None = None,
    maint_db: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Read correction audit records without creating ``maintenance.sqlite3``."""
    if status is not None and status not in _VALID_STATUSES:
        raise CorrectionError(f"unknown correction status: {status}")
    db_path = resolve_maint_db_path(wiki_root, maint_db)
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "correction_records" not in tables:
            return []
        params: list[Any] = []
        where = ""
        if status is not None:
            where = "WHERE status = ?"
            params.append(status)
        params.append(max(1, int(limit)))
        rows = conn.execute(
            f"""
            SELECT * FROM correction_records
            {where}
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for row in rows:
        results.append(
            {
                "record_id": row["record_id"],
                "created_at": row["created_at"],
                "status": row["status"],
                "reason": row["reason"],
                "actor": row["actor"],
                "target_files": json.loads(row["target_files_json"]),
                "patch_sha256": row["patch_sha256"],
                "high_impact": bool(row["high_impact"]),
                "impact_reasons": json.loads(row["impact_reasons_json"]),
                "forced_high_impact": bool(row["forced_high_impact"]),
                "checks": {
                    "git_apply_check": row["git_apply_check"],
                    "patch_check": row["patch_check"],
                    "frontmatter_check": row["frontmatter_check"],
                    "validate_check": row["validate_check"],
                    "validation_errors": json.loads(row["validation_errors_json"]),
                },
                "db_rebuilt": bool(row["db_rebuilt"]),
                "commit": {
                    "status": row["commit_status"],
                    "sha": row["commit_sha"],
                },
                "diff": row["patch_diff"],
            }
        )
    return results


def render_correction_text(result: Mapping[str, Any]) -> str:
    """Format a correction result dict for human-readable CLI output."""
    lines = [
        f"record_id: {result['record_id']}",
        f"status: {result['status']} (applied={result['applied']}, dry_run={result['dry_run']})",
        f"targets: {', '.join(result['target_files'])}",
        f"high_impact: {result['high_impact']}"
        + (f" ({', '.join(result['impact_reasons'])})" if result["impact_reasons"] else ""),
    ]
    checks = result["checks"]
    lines.append(
        "checks: "
        f"git_apply={checks['git_apply_check']}, "
        f"patch={checks['patch_check']}, "
        f"frontmatter={checks['frontmatter_check']}, "
        f"validate={checks['validate_check']}"
    )
    for err in checks.get("validation_errors") or []:
        lines.append(f"  error: {err}")
    commit = result["commit"]
    if commit["status"] == "committed":
        lines.append(f"commit: committed ({commit['sha']})")
    elif commit["status"] == "not_requested":
        lines.append(f"suggested commit: {commit['suggested_command']}")
    else:
        lines.append(f"commit: {commit['status']}")
        for err in commit.get("errors") or []:
            lines.append(f"  commit error: {err}")
    if result.get("diff"):
        lines.append("")
        lines.append(result["diff"].rstrip("\n"))
    return "\n".join(lines)
