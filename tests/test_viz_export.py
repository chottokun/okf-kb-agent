"""Unit tests for standalone HTML visualizer export (viz_export) and policy config."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from okf_kb_agent.wiki.relations_rules import RELATIONS_FILENAME
from okf_kb_agent.wiki.viz_export import (
    POLICY_CONFIG_ENV,
    POLICY_CONFIG_RELATIVE_PATH,
    REFUSE_SENTINEL_NAME,
    RefusedKBError,
    VizPolicy,
    VizPolicyError,
    _ref_mentions_excluded,
    _verify_no_leaks,
    build_viz_data,
    discover_viz_policy_path,
    export_viz_html,
    load_viz_policy,
    main as viz_main,
    render_viz_html,
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _snapshot_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            hashes[p.relative_to(root).as_posix()] = hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
    return hashes


def _find_forbidden_keys(obj: Any, path: str = "$") -> list[str]:
    forbidden = {"weight", "confidence", "score"}
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).casefold() in forbidden:
                hits.append(f"{path}.{k}")
            hits.extend(_find_forbidden_keys(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            hits.extend(_find_forbidden_keys(item, f"{path}[{i}]"))
    return hits


def _build_synthetic_kb(root: Path, *, include_rules: bool = True) -> None:
    _write(root / "index.md", "---\nokf_version: '0.3'\n---\n# Synthetic KB\n")
    if include_rules:
        _write(
            root / RELATIONS_FILENAME,
            (
                "version: 1\n"
                "relations:\n"
                "  introduces:\n"
                "    inverse: documented_in\n"
                "  documented_in:\n"
                "    inverse: introduces\n"
                "  contrasts_with:\n"
                "    symmetric: true\n"
                "  depends_on:\n"
                "    inverse: required_by\n"
                "    transitive: true\n"
                "  required_by:\n"
                "    inverse: depends_on\n"
            ),
        )
    _write(
        root / "refs" / "fowler-2005.md",
        (
            "---\n"
            "type: reference\n"
            "title: Fowler 2005\n"
            "event_at: \"2005-12-12\"\n"
            "generated:\n"
            "  by: builder\n"
            "  at: \"2026-12-31T00:00:00Z\"\n"
            "relations:\n"
            "  - rel: introduces\n"
            "    target: concepts/event-sourcing.md\n"
            "  - rel: introduces\n"
            "    target: concepts/cqrs-projection.md\n"
            "---\n"
            "Reference introducing event sourcing and CQRS projection.\n"
        ),
    )
    _write(
        root / "concepts" / "event-sourcing.md",
        (
            "---\n"
            "type: concept\n"
            "title: Event Sourcing\n"
            "event_at: \"2005\"\n"
            "generated:\n"
            "  by: builder\n"
            "  at: \"2026-12-31T00:00:00Z\"\n"
            "relations:\n"
            "  - rel: documented_in\n"
            "    target: refs/fowler-2005.md\n"
            "  - rel: depends_on\n"
            "    target: concepts/audit-log.md\n"
            "  - rel: contrasts_with\n"
            "    target: concepts/crud-state.md\n"
            "---\n"
            "Event sourcing stores state changes as an append-only sequence.\n"
        ),
    )
    _write(
        root / "concepts" / "audit-log.md",
        (
            "---\n"
            "type: concept\n"
            "title: Audit Log\n"
            "generated:\n"
            "  by: builder\n"
            "  at: \"2026-12-31T00:00:00Z\"\n"
            "relations:\n"
            "  - rel: depends_on\n"
            "    target: concepts/append-only.md\n"
            "---\n"
            "Undated audit log concept.\n"
        ),
    )
    _write(
        root / "concepts" / "append-only.md",
        (
            "---\n"
            "type: concept\n"
            "title: Append Only\n"
            "event_at: \"2022-06\"\n"
            "generated:\n"
            "  by: builder\n"
            "  at: \"2026-12-31T00:00:00Z\"\n"
            "relations:\n"
            "  - rel: depends_on\n"
            "    target: concepts/event-sourcing.md\n"
            "---\n"
            "Append-only storage prevents in-place mutation (forms cycle).\n"
        ),
    )
    _write(
        root / "concepts" / "crud-state.md",
        (
            "---\n"
            "type: concept\n"
            "title: CRUD State\n"
            "event_at: \"1999\"\n"
            "generated:\n"
            "  by: builder\n"
            "  at: \"2026-12-31T00:00:00Z\"\n"
            "---\n"
            "Mutable current-state persistence.\n"
        ),
    )


class VizExportTests(unittest.TestCase):
    def test_01_synthetic_end_to_end_and_relations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            data = build_viz_data(root, label="Synth KB")

            self.assertEqual(data["kb_label"], "Synth KB")
            self.assertTrue(data["rules_present"])

            edges = data["edges"]
            both_intro = [
                e for e in edges
                if e["src"] == "refs/fowler-2005.md"
                and e["dst"] == "concepts/event-sourcing.md"
                and e["canonical_rel"] == "introduces"
            ]
            self.assertEqual(len(both_intro), 1)
            self.assertEqual(both_intro[0]["origin"], "explicit_both")

            both_doc = [
                e for e in edges
                if e["src"] == "concepts/event-sourcing.md"
                and e["dst"] == "refs/fowler-2005.md"
                and e["canonical_rel"] == "documented_in"
            ]
            self.assertEqual(len(both_doc), 1)
            self.assertEqual(both_doc[0]["origin"], "explicit_both")

            inv = [
                e for e in edges
                if e["src"] == "concepts/audit-log.md"
                and e["dst"] == "concepts/event-sourcing.md"
                and e["canonical_rel"] == "required_by"
            ]
            self.assertEqual(len(inv), 1)
            self.assertEqual(inv[0]["origin"], "inferred_inverse")
            self.assertTrue(inv[0]["is_inferred"])
            self.assertEqual(inv[0]["inferred_type"], "inverse")

            trans = [
                e for e in edges
                if e["src"] == "concepts/event-sourcing.md"
                and e["dst"] == "concepts/append-only.md"
                and e["canonical_rel"] == "depends_on"
                and e["origin"] == "inferred_transitive"
            ]
            self.assertEqual(len(trans), 1)
            self.assertEqual(trans[0]["hop_count"], 2)
            self.assertEqual(trans[0]["inferred_type"], "transitive")

            stubs = data["stub_gaps"]
            self.assertEqual(len(stubs), 1)
            self.assertEqual(stubs[0]["id"], "concepts/cqrs-projection.md")
            self.assertEqual(stubs[0]["in_degree"], 1)
            self.assertEqual(stubs[0]["provenance"][0]["src"], "refs/fowler-2005.md")
            self.assertEqual(stubs[0]["provenance"][0]["canonical_rel"], "introduces")

            pulls = {p["target"]: p for p in data["pulls"]}
            self.assertIn("concepts/cqrs-projection.md", pulls)
            self.assertGreaterEqual(pulls["concepts/cqrs-projection.md"]["introduces_count"], 1)

            no_tr = build_viz_data(root, include_transitive=False)
            self.assertEqual(no_tr["summary"]["inferred_by_type"]["transitive"], 0)
            self.assertEqual(data["summary"]["excluded_nodes"], 0)
            self.assertEqual(data["summary"]["excluded_edges"], 0)

    def test_02_determinism_and_non_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            out1 = Path(tmp) / "viz1.html"
            out2 = Path(tmp) / "viz2.html"
            _build_synthetic_kb(root)
            before = _snapshot_hashes(root)

            export_viz_html(root, out1, label="Det")
            export_viz_html(root, out2, label="Det")

            self.assertEqual(out1.read_bytes(), out2.read_bytes())
            self.assertEqual(_snapshot_hashes(root), before)
            self.assertFalse((root / ".okf").exists())

    def test_03_no_external_resources_in_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            html_out = render_viz_html(build_viz_data(root))

            self.assertIsNone(re.search(r"<script[^>]+src=", html_out, re.I))
            self.assertIsNone(re.search(r"<link[^>]+href=", html_out, re.I))
            self.assertIsNone(re.search(r"<img[^>]+src=", html_out, re.I))
            self.assertIsNone(re.search(r"@import", html_out, re.I))
            self.assertIsNone(
                re.search(r'(?:src|href)\s*=\s*["\']https?://', html_out, re.I)
            )

    def test_04_timeline_precision_and_no_padding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            data = build_viz_data(root)
            html_out = render_viz_html(data)

            known = {e["id"]: e for e in data["timeline"]["known_events"]}
            unknown = {e["id"]: e for e in data["timeline"]["unknown_events"]}

            self.assertEqual(known["concepts/event-sourcing.md"]["event_at"], "2005")
            self.assertEqual(known["concepts/event-sourcing.md"]["event_precision"], "year")
            self.assertEqual(known["concepts/append-only.md"]["event_at"], "2022-06")
            self.assertEqual(known["concepts/append-only.md"]["event_precision"], "month")
            self.assertEqual(known["refs/fowler-2005.md"]["event_at"], "2005-12-12")
            self.assertEqual(known["refs/fowler-2005.md"]["event_precision"], "day")

            self.assertNotIn("2005-01-01", json.dumps(data))
            self.assertNotIn("2005-01-01", html_out)
            self.assertNotIn("concepts/audit-log.md", known)
            self.assertIn("concepts/audit-log.md", unknown)
            self.assertIsNotNone(unknown["concepts/audit-log.md"]["recorded_at"])

    def test_05_load_viz_policy_toml_and_json_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            toml_path = d / "policy.toml"
            _write(
                toml_path,
                (
                    "version = 1\n"
                    'refuse_kb_tokens = ["alpha-private", "ALPHA-PRIVATE"]\n'
                    'exclude_tags = ["draft", "internal"]\n'
                    'exclude_tokens = ["secret"]\n'
                    "scrub_home_paths = true\n"
                    "\n"
                    "[scrub_terms]\n"
                    '"acme" = "org"\n'
                    '"acme corp" = "org-full"\n'
                ),
            )
            pol = load_viz_policy(toml_path)
            self.assertEqual(pol.refuse_kb_tokens, ("alpha-private",))
            self.assertEqual(pol.exclude_tags, ("draft", "internal"))
            self.assertEqual(pol.exclude_tokens, ("secret",))
            self.assertTrue(pol.scrub_home_paths)
            # Longest-first ordering
            self.assertEqual(pol.scrub_terms, (("acme corp", "org-full"), ("acme", "org")))

            json_path = d / "policy.json"
            _write(
                json_path,
                json.dumps({
                    "version": 1,
                    "exclude_tags": ["wip"],
                    "scrub_terms": {"foo": "bar"},
                }),
            )
            jpol = load_viz_policy(json_path)
            self.assertEqual(jpol.exclude_tags, ("wip",))
            self.assertEqual(jpol.scrub_terms, (("foo", "bar"),))
            self.assertFalse(jpol.scrub_home_paths)

            bad_cases = {
                "empty.toml": "",
                "empty.json": "{}",
                "missing_ver.toml": 'exclude_tags = ["a"]\n',
                "wrong_ver.toml": "version = 2\n",
                "bool_ver.json": '{"version": true}',
                "unknown_key.toml": "version = 1\nextra = true\n",
                "empty_token.toml": 'version = 1\nrefuse_kb_tokens = ["  "]\n',
                "empty_tag.json": '{"version": 1, "exclude_tags": [""]}',
                "empty_scrub_key.json": '{"version": 1, "scrub_terms": {"": "x"}}',
                "str_list.toml": 'version = 1\nexclude_tags = "draft"\n',
                "bad_bool.toml": 'version = 1\nscrub_home_paths = "yes"\n',
                "bad_fmt.yaml": "version: 1\n",
                "bad_toml.toml": "version = [unclosed\n",
                "bad_json.json": "{not json",
            }
            for fname, body in bad_cases.items():
                fp = d / fname
                _write(fp, body)
                with self.subTest(case=fname):
                    with self.assertRaises(VizPolicyError):
                        load_viz_policy(fp)

            with self.assertRaises(VizPolicyError):
                load_viz_policy(d / "nonexistent.toml")

    def test_06_discovery_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cli_cfg = base / "cli.toml"
            env_cfg = base / "env.toml"
            xdg_root = base / "xdg"
            xdg_cfg = xdg_root / POLICY_CONFIG_RELATIVE_PATH
            fake_home = base / "home"
            home_cfg = fake_home / ".config" / POLICY_CONFIG_RELATIVE_PATH
            for p in (cli_cfg, env_cfg, xdg_cfg, home_cfg):
                _write(p, "version = 1\n")

            # Explicit CLI wins over everything
            self.assertEqual(
                discover_viz_policy_path(
                    cli_cfg,
                    env={POLICY_CONFIG_ENV: str(env_cfg), "XDG_CONFIG_HOME": str(xdg_root)},
                    home=fake_home,
                ),
                cli_cfg,
            )
            # Env wins over XDG and home
            self.assertEqual(
                discover_viz_policy_path(
                    None,
                    env={POLICY_CONFIG_ENV: str(env_cfg), "XDG_CONFIG_HOME": str(xdg_root)},
                    home=fake_home,
                ),
                env_cfg,
            )
            # XDG wins over home
            self.assertEqual(
                discover_viz_policy_path(
                    None,
                    env={"XDG_CONFIG_HOME": str(xdg_root)},
                    home=fake_home,
                ),
                xdg_cfg,
            )
            # Falls back to home .config/okf-kb-agent/viz_policy.toml
            self.assertEqual(
                discover_viz_policy_path(None, env={}, home=fake_home),
                home_cfg,
            )
            # Returns None when absent
            self.assertIsNone(
                discover_viz_policy_path(None, env={}, home=base / "empty-home")
            )

    def test_07_cli_fail_closed_and_no_policy_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "kb"
            out_html = base / "out.html"
            out_json = base / "out.json"
            _build_synthetic_kb(root)

            env_cfg = base / "env.toml"
            _write(env_cfg, 'version = 1\nrefuse_kb_tokens = ["kb"]\n')

            with patch.dict(os.environ, {}, clear=True):
                with patch("okf_kb_agent.wiki.viz_export.Path.home", return_value=base / "no-home"):
                    stdout_buf = io.StringIO()
                    stderr_buf = io.StringIO()
                    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                        rc = viz_main([str(root), "-o", str(out_html), "--json-out", str(out_json)])
                    self.assertEqual(rc, 2)
                    self.assertEqual(stdout_buf.getvalue(), "")
                    self.assertTrue(stderr_buf.getvalue().strip())
                    self.assertFalse(out_html.exists())
                    self.assertFalse(out_json.exists())

            # --no-policy-config ignores OKF_VIZ_POLICY_CONFIG and exits 2 without --allow-unconfigured
            with patch.dict(os.environ, {POLICY_CONFIG_ENV: str(env_cfg)}, clear=True):
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
                    rc = viz_main([str(root), "-o", str(out_html), "--no-policy-config"])
                self.assertEqual(rc, 2)
                self.assertEqual(stdout_buf.getvalue(), "")
                self.assertFalse(out_html.exists())

                # With --allow-unconfigured, discovery is still ignored so env refuse rule does not apply
                stdout_buf2 = io.StringIO()
                with redirect_stdout(stdout_buf2):
                    rc2 = viz_main([
                        str(root), "-o", str(out_html),
                        "--no-policy-config", "--allow-unconfigured",
                    ])
                self.assertEqual(rc2, 0)
                self.assertTrue(out_html.exists())

            # Mutually exclusive flags exit 2
            stderr_buf3 = io.StringIO()
            with redirect_stderr(stderr_buf3):
                rc3 = viz_main([
                    str(root), "-o", str(out_html),
                    "--policy-config", str(env_cfg),
                    "--no-policy-config",
                ])
            self.assertEqual(rc3, 2)

            # API never implicitly reads host env config
            with patch.dict(os.environ, {POLICY_CONFIG_ENV: str(env_cfg)}, clear=True):
                data = build_viz_data(root, label="No Host Read")
            self.assertEqual(data["kb_label"], "No Host Read")

    def test_08_kb_self_refusal_sentinel_and_index_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Sentinel file always refuses, even with --allow-unconfigured
            kb_sentinel = base / "kb-sentinel"
            out = base / "should-not-exist.html"
            _build_synthetic_kb(kb_sentinel)
            _write(kb_sentinel / REFUSE_SENTINEL_NAME, "")

            with self.assertRaises(RefusedKBError):
                build_viz_data(kb_sentinel)

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                rc = viz_main([str(kb_sentinel), "-o", str(out), "--allow-unconfigured"])
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())

            # index.md viz_export: false always refuses
            kb_meta = base / "kb-meta"
            _build_synthetic_kb(kb_meta)
            _write(kb_meta / "index.md", "---\nokf_version: '0.3'\nviz_export: false\n---\n# Refused\n")

            with self.assertRaises(RefusedKBError):
                build_viz_data(kb_meta)

            stderr_buf2 = io.StringIO()
            with redirect_stderr(stderr_buf2):
                rc2 = viz_main([str(kb_meta), "-o", str(out), "--allow-unconfigured"])
            self.assertEqual(rc2, 2)
            self.assertFalse(out.exists())

    def test_09_refuse_tokens_casefold_substring_no_echo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret_token = "restricted-ops-99"
            root = Path(tmp) / f"my-{secret_token.upper()}-kb"
            out = Path(tmp) / "should-not-exist.html"
            _build_synthetic_kb(root)

            with self.assertRaises(RefusedKBError) as ctx:
                build_viz_data(root, refuse_kb_tokens=(secret_token,))
            self.assertNotIn(secret_token, str(ctx.exception).casefold())

            with self.assertRaises(RefusedKBError) as ctx2:
                build_viz_data(Path(tmp), label=f"Team-{secret_token.upper()}", refuse_kb_tokens=(secret_token,))
            self.assertNotIn(secret_token, str(ctx2.exception).casefold())

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                rc = viz_main([
                    str(root), "-o", str(out),
                    "--allow-unconfigured",
                    "--refuse-kb-token", secret_token,
                ])
            self.assertEqual(rc, 2)
            self.assertFalse(out.exists())
            self.assertNotIn(secret_token, stderr_buf.getvalue().casefold())

    def test_10_additive_merge_exact_tag_vs_boundary_token_and_orphan_stubs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            # Tag exact match vs prefix overlap
            _write(
                root / "concepts" / "exact-draft.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: Draft Note\n"
                    "tags: [DRAFT]\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Exact casefold tag match.\n"
                ),
            )
            _write(
                root / "concepts" / "draft-v2-keep.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: Revision Two\n"
                    "tags: [draft-v2]\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Must NOT be excluded by exact tag 'draft'.\n"
                ),
            )
            # Token boundary match vs substring non-match
            _write(
                root / "notes" / "clear-review.md",
                (
                    "---\n"
                    "type: note\n"
                    "title: Quarterly Review\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "relations:\n"
                    "  - rel: introduces\n"
                    "    target: concepts/exclusive-stub.md\n"
                    "---\n"
                    "Excluded by token 'clear' in path.\n"
                ),
            )
            _write(
                root / "concepts" / "nuclear-physics.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: Nuclear Physics\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Must NOT be excluded by token 'clear' (not on boundary).\n"
                ),
            )
            _write(
                root / "concepts" / "annual-note.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: Annual CLEAR Summary\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Excluded by token 'clear' in title.\n"
                ),
            )

            base_policy = VizPolicy(exclude_tags=("draft",))
            data = build_viz_data(
                root,
                policy=base_policy,
                exclude_tokens=("clear",),
            )
            ids = {n["id"] for n in data["nodes"]}
            self.assertNotIn("concepts/exact-draft.md", ids)
            self.assertIn("concepts/draft-v2-keep.md", ids)
            self.assertNotIn("notes/clear-review.md", ids)
            self.assertNotIn("concepts/annual-note.md", ids)
            self.assertNotIn("concepts/exclusive-stub.md", ids)
            self.assertIn("concepts/nuclear-physics.md", ids)
            self.assertGreaterEqual(data["summary"]["excluded_nodes"], 4)
            self.assertGreaterEqual(data["summary"]["excluded_edges"], 1)

            serialized = json.dumps(data)
            self.assertNotIn("exact-draft", serialized)
            self.assertNotIn("clear-review", serialized)
            self.assertNotIn("exclusive-stub", serialized)
            self.assertNotIn("Annual CLEAR Summary", serialized)

    def test_11_scrub_display_only_longest_first_and_leak_self_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            _write(
                root / "concepts" / "acme-note.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: \"Acme Corp at /home/alice/work and C:\\\\Users\\\\bob\\\\doc\"\n"  # public-guard: allow
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Display scrub test.\n"
                ),
            )
            data = build_viz_data(
                root,
                label="Acme Corp KB",
                scrub_terms={"Acme": "Org", "Acme Corp": "OrgFull"},
                scrub_home_paths=True,
            )
            # Longest-first on label and title
            self.assertEqual(data["kb_label"], "OrgFull KB")
            nodes_by_id = {n["id"]: n for n in data["nodes"]}
            # Structural id is preserved (display fields only)
            self.assertIn("concepts/acme-note.md", nodes_by_id)
            title = nodes_by_id["concepts/acme-note.md"]["title"]
            self.assertIn("OrgFull", title)
            self.assertNotIn("Acme", title)
            self.assertNotIn("/home/alice/", title)  # public-guard: allow
            self.assertNotIn("C:\\Users\\bob\\", title)
            self.assertIn("~/work", title)  # public-guard: allow
            self.assertIn("~\\doc", title)

            # Fail-closed leak self-check when replacement still contains scrub term
            out_html = Path(tmp) / "leak.html"
            with self.assertRaises(VizPolicyError):
                export_viz_html(
                    root,
                    out_html,
                    label="Acme Corp KB",
                    scrub_terms={"Acme": "Acme-v2"},
                )
            self.assertFalse(out_html.exists())

    def test_12_xss_title_escaped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            _write(
                root / "concepts" / "xss-node.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: \"</script><img src=x onerror=alert(1)>\"\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "XSS probe.\n"
                ),
            )
            html_out = render_viz_html(build_viz_data(root))
            self.assertNotIn("</script><img src=x onerror=alert(1)>", html_out)
            self.assertIn("\\u003c/script\\u003e\\u003cimg", html_out)

    def test_13_no_weight_confidence_score_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            data = build_viz_data(root)
            self.assertEqual(_find_forbidden_keys(data), [])

    def test_14_missing_rules_file_exports_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root, include_rules=False)
            data = build_viz_data(root)
            self.assertFalse(data["rules_present"])
            self.assertEqual(data["summary"]["inferred_edges"], 0)
            self.assertGreater(data["summary"]["explicit_edges"], 0)

    def test_15_cli_policy_config_and_repeatable_flags_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "kb"
            out_html = base / "out" / "viz.html"
            out_json = base / "out" / "viz.json"
            policy_path = base / "viz_policy.toml"
            _build_synthetic_kb(root)
            _write(
                root / "concepts" / "tag-drop-1.md",
                "---\ntype: concept\ntitle: Drop One\ntags: [t1]\ngenerated:\n  by: b\n  at: \"2026-12-31T00:00:00Z\"\n---\n",
            )
            _write(
                root / "concepts" / "tag-drop-2.md",
                "---\ntype: concept\ntitle: Drop Two\ntags: [t2]\ngenerated:\n  by: b\n  at: \"2026-12-31T00:00:00Z\"\n---\n",
            )
            _write(
                policy_path,
                'version = 1\nexclude_tags = ["t1"]\n',
            )

            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                rc = viz_main([
                    str(root),
                    "-o", str(out_html),
                    "--label", "Acme CLI",
                    "--policy-config", str(policy_path),
                    "--exclude-tag", "t2",
                    "--exclude-token", "nonexistent-tok",
                    "--scrub-term", "Acme=Org",
                    "--scrub-term", "CLI=View",
                    "--scrub-home-paths",
                    "--json-out", str(out_json),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(out_html.exists())
            self.assertTrue(out_json.exists())

            summary = json.loads(stdout_buf.getvalue().strip())
            self.assertEqual(summary["real_nodes"], 5)
            self.assertEqual(summary["virtual_stubs"], 1)
            self.assertEqual(summary["excluded_nodes"], 2)

            data_json = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data_json["kb_label"], "Org View")

    def test_16_scrub_node_tags_and_tag_leak_self_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)
            _write(
                root / "concepts" / "tagged-note.md",
                (
                    "---\n"
                    "type: concept\n"
                    "title: Tagged Note\n"
                    "tags:\n"
                    "  - \"Acme Corp\"\n"
                    "  - \"/home/alice/notes\"\n"  # public-guard: allow
                    "  - \"C:\\\\Users\\\\bob\\\\docs\"\n"
                    "generated:\n"
                    "  by: builder\n"
                    "  at: \"2026-12-31T00:00:00Z\"\n"
                    "---\n"
                    "Tag scrubbing test.\n"
                ),
            )
            data = build_viz_data(
                root,
                scrub_terms={"Acme": "Org", "Acme Corp": "OrgFull"},
                scrub_home_paths=True,
            )
            node = next(n for n in data["nodes"] if n["id"] == "concepts/tagged-note.md")
            self.assertIn("OrgFull", node["tags"])
            self.assertIn("~/notes", node["tags"])  # public-guard: allow
            self.assertIn("~\\docs", node["tags"])
            for tag in node["tags"]:
                self.assertNotIn("Acme", tag)
                self.assertNotIn("/home/alice/", tag)  # public-guard: allow
                self.assertNotIn("C:\\Users\\bob\\", tag)

            # Leak self-check fails closed when a scrub term survives in tags
            with self.assertRaises(VizPolicyError):
                build_viz_data(
                    root,
                    scrub_terms={"Acme": "Acme-v2"},
                )

            # Direct leak check catches unscrubbed home path in tags
            leaked_data = {
                "kb_label": "Clean",
                "rule_diagnostics": [],
                "nodes": [
                    {
                        "id": "concepts/a.md",
                        "display_path": "concepts/a.md",
                        "title": "Clean",
                        "tags": ["/home/alice/secret"],  # public-guard: allow
                    }
                ],
                "edges": [],
                "stub_gaps": [],
                "timeline": {"known_events": [], "unknown_events": []},
            }
            with self.assertRaises(VizPolicyError):
                _verify_no_leaks(
                    leaked_data,
                    VizPolicy(scrub_home_paths=True),
                    frozenset(),
                    (),
                )

    def test_17_bare_str_bytes_rejected_and_scrub_iterable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)

            for bad_kw in (
                {"refuse_kb_tokens": "kb"},
                {"refuse_kb_tokens": b"kb"},
                {"exclude_tags": "draft"},
                {"exclude_tags": b"draft"},
                {"exclude_tokens": "clear"},
                {"exclude_tokens": b"clear"},
                {"scrub_terms": "ab"},
                {"scrub_terms": b"ab"},
                {"scrub_terms": ["ab"]},
            ):
                with self.subTest(bad_kw=bad_kw):
                    with self.assertRaises(VizPolicyError):
                        build_viz_data(root, **bad_kw)

            # Generator of pairs accepted and applied longest-first
            gen_terms = ((k, v) for k, v in [("Acme", "Org"), ("Acme Corp", "OrgFull")])
            data = build_viz_data(root, label="Acme Corp KB", scrub_terms=gen_terms)
            self.assertEqual(data["kb_label"], "OrgFull KB")

            # Set of pairs accepted
            set_terms = {("Alpha", "Beta"), ("Gamma", "Delta")}
            data2 = build_viz_data(root, label="Alpha Gamma", scrub_terms=set_terms)
            self.assertEqual(data2["kb_label"], "Beta Delta")

    def test_18_kb_self_refusal_ancestors_dangling_and_malformed_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Sentinel in ancestor directory refuses nested KB
            anc_sent = base / "anc-sent"
            nested1 = anc_sent / "sub" / "kb"
            _build_synthetic_kb(nested1)
            _write(anc_sent / REFUSE_SENTINEL_NAME, "")
            with self.assertRaises(RefusedKBError):
                build_viz_data(nested1)

            # index.md viz_export: false in ancestor refuses nested KB
            anc_idx = base / "anc-idx"
            nested2 = anc_idx / "sub" / "kb"
            _build_synthetic_kb(nested2)
            _write(anc_idx / "index.md", "---\nokf_version: '0.3'\nviz_export: false\n---\n")
            with self.assertRaises(RefusedKBError):
                build_viz_data(nested2)

            # Dangling symlink sentinel counts (target and ancestor)
            kb_dang = base / "kb-dang"
            _build_synthetic_kb(kb_dang)
            (kb_dang / REFUSE_SENTINEL_NAME).symlink_to(base / "does-not-exist-target")
            with self.assertRaises(RefusedKBError):
                build_viz_data(kb_dang)

            anc_dang = base / "anc-dang"
            nested3 = anc_dang / "kb"
            _build_synthetic_kb(nested3)
            (anc_dang / REFUSE_SENTINEL_NAME).symlink_to(base / "does-not-exist-anc")
            with self.assertRaises(RefusedKBError):
                build_viz_data(nested3)

            # Malformed YAML index.md mentioning viz_export fails closed
            kb_mal_yaml = base / "kb-mal-yaml"
            _build_synthetic_kb(kb_mal_yaml)
            _write(kb_mal_yaml / "index.md", "---\nviz_export: false\nbad: [unclosed\n---\n")
            with self.assertRaises(RefusedKBError):
                build_viz_data(kb_mal_yaml)

            # Malformed UTF-8 index.md mentioning viz_export fails closed
            kb_mal_utf8 = base / "kb-mal-utf8"
            _build_synthetic_kb(kb_mal_utf8)
            (kb_mal_utf8 / "index.md").write_bytes(b"---\n\xff\xfe viz_export: false\n---\n")
            with self.assertRaises(RefusedKBError):
                build_viz_data(kb_mal_utf8)

            # Malformed YAML index.md NOT mentioning viz_export does not refuse
            kb_mal_other = base / "kb-mal-other"
            _build_synthetic_kb(kb_mal_other)
            _write(kb_mal_other / "index.md", "---\nbad: [unclosed\n---\n# Plain\n")
            data_ok = build_viz_data(kb_mal_other)
            self.assertEqual(data_ok["summary"]["real_nodes"], 5)

            # Unreadable index.md fails closed
            kb_unread = base / "kb-unread"
            _build_synthetic_kb(kb_unread)
            target_idx = kb_unread / "index.md"
            orig_read_bytes = Path.read_bytes

            def _mock_read_bytes(self_path: Path) -> bytes:
                if self_path == target_idx.resolve():
                    raise PermissionError("permission denied")
                return orig_read_bytes(self_path)

            with patch.object(Path, "read_bytes", _mock_read_bytes):
                with self.assertRaises(RefusedKBError):
                    build_viz_data(kb_unread)

    def test_19_policy_config_empty_and_broken_discovered_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "kb"
            out_html = base / "out.html"
            _build_synthetic_kb(root)

            # Empty --policy-config mutual exclusion and alone
            for argv in (
                [str(root), "-o", str(out_html), "--policy-config", "", "--no-policy-config"],
                [str(root), "-o", str(out_html), "--policy-config", ""],
                [str(root), "-o", str(out_html), "--policy-config", "   "],
            ):
                with self.subTest(argv=argv):
                    stderr_buf = io.StringIO()
                    with redirect_stderr(stderr_buf):
                        rc = viz_main(argv)
                    self.assertEqual(rc, 2)
                    self.assertFalse(out_html.exists())

            with self.assertRaises(VizPolicyError):
                discover_viz_policy_path("")

            # Broken symlink at discovered XDG config path fails closed
            xdg_broken = base / "xdg-broken"
            broken_cfg = xdg_broken / POLICY_CONFIG_RELATIVE_PATH
            broken_cfg.parent.mkdir(parents=True, exist_ok=True)
            broken_cfg.symlink_to(base / "missing-policy.toml")
            self.assertEqual(
                discover_viz_policy_path(None, env={"XDG_CONFIG_HOME": str(xdg_broken)}),
                broken_cfg,
            )
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_broken)}, clear=True):
                stderr_buf = io.StringIO()
                with redirect_stderr(stderr_buf):
                    rc = viz_main([str(root), "-o", str(out_html), "--allow-unconfigured"])
                self.assertEqual(rc, 2)
                self.assertFalse(out_html.exists())

            # Directory at discovered XDG config path fails closed
            xdg_dir = base / "xdg-dir"
            dir_cfg = xdg_dir / POLICY_CONFIG_RELATIVE_PATH
            dir_cfg.mkdir(parents=True, exist_ok=True)
            self.assertEqual(
                discover_viz_policy_path(None, env={"XDG_CONFIG_HOME": str(xdg_dir)}),
                dir_cfg,
            )
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_dir)}, clear=True):
                stderr_buf = io.StringIO()
                with redirect_stderr(stderr_buf):
                    rc = viz_main([str(root), "-o", str(out_html), "--allow-unconfigured"])
                self.assertEqual(rc, 2)
                self.assertFalse(out_html.exists())

    def test_20_exclude_token_leak_check_label_diags_and_ref_separators(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "kb"
            _build_synthetic_kb(root)

            # kb_label matching exclude_tokens fails leak self-check
            with self.assertRaises(VizPolicyError):
                build_viz_data(root, label="Team CLEAR Ops", exclude_tokens=("clear",))

            # rule_diagnostics matching exclude_tokens fails leak self-check
            diag_data = {
                "kb_label": "Clean",
                "rule_diagnostics": [
                    {
                        "severity": "warning",
                        "code": "unknown_inverse",
                        "rel": "custom_rel",
                        "message": "Inverse clear_target is not defined",
                    }
                ],
                "nodes": [],
                "edges": [],
                "stub_gaps": [],
                "timeline": {"known_events": [], "unknown_events": []},
            }
            tok_pats = (re.compile(r"(?<![A-Za-z0-9])clear(?![A-Za-z0-9])", re.IGNORECASE),)
            with self.assertRaises(VizPolicyError):
                _verify_no_leaks(diag_data, VizPolicy(), frozenset(), tok_pats)

            diag_rel_data = {
                "kb_label": "Clean",
                "rule_diagnostics": [
                    {
                        "severity": "warning",
                        "code": "unknown_inverse",
                        "rel": "clear-rel",
                        "message": "Inverse is not defined",
                    }
                ],
                "nodes": [],
                "edges": [],
                "stub_gaps": [],
                "timeline": {"known_events": [], "unknown_events": []},
            }
            with self.assertRaises(VizPolicyError):
                _verify_no_leaks(diag_rel_data, VizPolicy(), frozenset(), tok_pats)

            # evidence_ref dropped-id matching with #, :, ?, ;, /, space, and non-matching extensions
            dropped = {"concepts/dropped.md"}
            for ref in (
                "concepts/dropped.md",
                "concepts/dropped.md:12",
                "concepts/dropped.md#section-1",
                "concepts/dropped.md?v=1",
                "concepts/dropped.md;note",
                "concepts/dropped.md/extra",
                "concepts/dropped.md (ref)",
                "src:concepts/dropped.md#h2",
            ):
                with self.subTest(match_ref=ref):
                    self.assertTrue(_ref_mentions_excluded(ref, dropped, ()))

            for ref in (
                "concepts/dropped.md.bak",
                "concepts/dropped.md2",
                "other-concepts/dropped.md",
                "concepts/kept.md#section-1",
            ):
                with self.subTest(non_match_ref=ref):
                    self.assertFalse(_ref_mentions_excluded(ref, dropped, ()))


if __name__ == "__main__":
    unittest.main()
