#!/usr/bin/env python3
"""Public-release guard for tracked repository content.

Checks for high-confidence secret material, forbidden paths, and
environment-specific bake-ins (local paths, specific KB names, personal
actor handles, optional operator-supplied forbidden terms, and
operational-form requirement wording). Never prints matching secret values.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SELF = Path(__file__).resolve().relative_to(ROOT).as_posix()

FORBIDDEN_PATHS = (
    re.compile(r"(^|/)\.secrets(/|$)"),
    re.compile(r"^data/external(/|$)"),
    re.compile(r"^plan(/|$)"),
    re.compile(r"(^|/)BUNDLE_README\.md$"),
    re.compile(r"(^|/)\.env(?:\.(?!example$)|$)"),
    re.compile(r"(^|/)\.okf(/|$)"),
    re.compile(r"(^|/)\.venv(/|$)"),
    re.compile(r"(^|/)__pycache__(/|$)"),
    re.compile(r"(^|/)\.ruff_cache(/|$)"),
    re.compile(r"(^|/)dist(/|$)"),
    re.compile(r"\.(?:pem|key|p12|pfx|sqlite3?|db|onnx|pt|pth|bin)$"),
)

SECRET_PATTERNS = (
    ("private-key",
     re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token",
     re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|"
                r"github_pat_[A-Za-z0-9_]{30,})\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
)

GENERIC_ASSIGNMENT = re.compile(
    r"(?i)\b(?:consumer_secret|consumer_key|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|password)\b\s*[:=]\s*[\"']([^\"']{8,})[\"']")
PLACEHOLDER = re.compile(
    r"(?i)(?:your|change[-_ ]?me|example|dummy|fake|test|redacted|"
    r"placeholder|\.\.\.|<[^>]+>|x{6,})")

# Environment-neutrality / anti-mixup checks.
# Private machine names and personal names must never be hardcoded here;
# pass them via OKF_FORBIDDEN_TERMS (comma-separated) in CI or local checks.
HYGIENE_PATTERNS = (
    ("internal absolute path",
     re.compile(r"/(?:workspace|root|home|Users)/")),
    ("home-relative path",
     re.compile(r"(?:^|[\s\"'`(\[])~/[A-Za-z0-9._-]+")),
    ("specific local KB name",
     re.compile(r"(?i)\b(?:okf-kb(?![-_]agent)|okf-growth|okf_growth|ops-kb)\b")),
    ("personal actor handle",
     re.compile(r"(?i)\bhuman:chottokun\b")),
    ("operational-form requirement wording",
     re.compile(
         r"(?i)(?:must\s+(?:be\s+stored\s+in|mirror\s+to|use)\s+"
         r"(?:Google\s*Drive|gdrive|~/)|"
         r"canonical[- ]local(?:\s+copy)?\s+(?:is\s+)?required|"
         r"Drive\s+mirror\s+(?:is\s+)?required|"
         r"Google\s*Drive\s*(?:へのミラー|に保存|を).*必須|"
         r"ローカル正本.*必須)")),
)

GENERIC_SKIP = ("tests/", SELF)
HYGIENE_SKIP_FILES = frozenset({"CHANGELOG.md"})
INLINE_ALLOW_MARKER = "public-guard: allow"


def _load_extra_terms() -> tuple[tuple[str, re.Pattern[str]], ...]:
    raw = os.environ.get("OKF_FORBIDDEN_TERMS", "")
    terms: list[tuple[str, re.Pattern[str]]] = []
    for item in raw.split(","):
        term = item.strip()
        if not term:
            continue
        terms.append((
            "forbidden local term",
            re.compile(re.escape(term), re.IGNORECASE),
        ))
    return tuple(terms)


def scan_text(
    rel: str,
    text: str,
    *,
    extra_terms: tuple[tuple[str, re.Pattern[str]], ...] = (),
) -> list[str]:
    findings: list[str] = []
    skip_hygiene_file = rel in HYGIENE_SKIP_FILES
    for line_no, line in enumerate(text.splitlines(), 1):
        for name, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(f"{rel}:{line_no}: {name}")
        if not rel.startswith(GENERIC_SKIP):
            match = GENERIC_ASSIGNMENT.search(line)
            if match and not PLACEHOLDER.search(match.group(1)):
                findings.append(
                    f"{rel}:{line_no}: credential-like assignment")
        if skip_hygiene_file or INLINE_ALLOW_MARKER in line:
            continue
        for name, pattern in HYGIENE_PATTERNS:
            if pattern.search(line):
                findings.append(f"{rel}:{line_no}: {name}")
        for name, pattern in extra_terms:
            if pattern.search(line):
                findings.append(f"{rel}:{line_no}: {name}")
    return findings


def tracked_files() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    return [item for item in result.stdout.decode("utf-8").split("\0") if item]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    extra_terms = _load_extra_terms()
    if args and args[0] == "--files":
        candidates = args[1:]
    else:
        candidates = tracked_files()

    findings: list[str] = []
    for rel in candidates:
        if any(pattern.search(rel) for pattern in FORBIDDEN_PATHS):
            findings.append(f"{rel}: forbidden path")
            continue
        if rel == SELF:
            continue
        path = ROOT / rel
        if not path.exists():
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            findings.append(f"{rel}: unreadable ({exc})")
            continue
        if b"\0" in data[:4096] or len(data) > 2_000_000:
            continue
        text = data.decode("utf-8", errors="replace")
        findings.extend(scan_text(rel, text, extra_terms=extra_terms))
    if findings:
        print("public release guard: FAILED", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        return 1
    print("public release guard: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
