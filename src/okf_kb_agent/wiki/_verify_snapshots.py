"""Snapshot key, sidecar, URL, and local-file verification helpers."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from okf_kb_agent._common import _atomic_write, _safe_name
from okf_kb_agent.wiki.model import GENRE_VALUES, KNOWN_SOURCE_KINDS

from ._verify_parsers import (
    _HtmlSnapshotParser,
    _extract_markdown_title,
    _extract_pdf_text,
)
from ._verify_types import (
    ClassifiedTarget,
    EvidenceRecord,
    SourceApiError,
    SourceMetadata,
    SourceVerifyError,
    VerificationChecks,
    VerificationResult,
    _evaluate_checks,
    classify_target,
)

if TYPE_CHECKING:
    from .verify import SourceVerifier

__all__ = [
    "MAX_SNAPSHOT_BYTES",
    "finalize_snapshot_result",
    "load_cached_snapshot",
    "set_snapshot_orphan_reason",
    "snapshot_key_for_file",
    "snapshot_key_for_url",
    "verify_file_impl",
    "verify_url_impl",
]

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024  # 10 MB


def snapshot_key_for_file(sha256_hex: str) -> str:
    """Return deterministic snapshot filename stem 'local_<sha256[:16]>' for a local file."""
    clean = sha256_hex.strip().removeprefix("sha256:").lower()
    if len(clean) < 16 or not re.fullmatch(r"[0-9a-f]+", clean):
        raise ValueError(f"Invalid sha256 hex digest: {sha256_hex!r}")
    return f"local_{clean[:16]}"


def _sanitize_local_identifier(filename: str) -> str:
    """Sanitize a local filename into a whitespace-free token safe for OKF source entries."""
    base = Path(filename).name.strip()
    cleaned = re.sub(r"[^\w.-]+", "_", base).strip("_")
    if not cleaned or cleaned.strip(".") == "":
        return "file"
    return cleaned


def snapshot_key_for_url(target_or_url: str | ClassifiedTarget) -> str:
    """Return deterministic snapshot filename stem '<netloc_safe>_<sha1[:16]>' for a URL."""
    classified = (
        target_or_url
        if isinstance(target_or_url, ClassifiedTarget)
        else classify_target(target_or_url)
    )
    if classified.identifier_type != "url":
        raise ValueError(
            f"Expected URL target, got {classified.identifier_type}: {target_or_url!r}"
        )
    url = classified.identifier  # URL fragment stripped by classify_target
    parsed = urllib.parse.urlsplit(url)
    netloc_safe = _safe_name(parsed.netloc)
    sha1_hash = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return f"{netloc_safe}_{sha1_hash}"


def set_snapshot_orphan_reason(
    cache_dir: Path | str,
    target_or_url: str | ClassifiedTarget,
    reason: str,
    *,
    file_path: Path | str | None = None,
) -> Path:
    """Record orphan/rejection reason into an existing snapshot's .meta.json file."""
    if not reason or not reason.strip():
        raise ValueError("orphan_reason must not be empty")
    cleaned_reason = reason.strip()
    snapshots_dir = Path(cache_dir) / "snapshots"
    if file_path is not None:
        p = Path(file_path)
        if not p.exists() or not p.is_file():
            raise SourceVerifyError(f"Local file not found: {file_path}")
        sha256_hex = hashlib.sha256(p.read_bytes()).hexdigest()
        key = snapshot_key_for_file(sha256_hex)
    elif (
        isinstance(target_or_url, str)
        and target_or_url.strip()
        and "/" not in target_or_url
        and "\\" not in target_or_url
        and ".." not in target_or_url
        and (snapshots_dir / f"{target_or_url.strip()}.meta.json").is_file()
    ):
        key = target_or_url.strip()
    else:
        key = snapshot_key_for_url(target_or_url)
    meta_path = snapshots_dir / f"{key}.meta.json"
    if not meta_path.is_file():
        label = str(file_path) if file_path is not None else str(target_or_url)
        raise SourceVerifyError(
            f"Snapshot metadata not found for {label}: {meta_path}"
        )
    meta_json = json.loads(meta_path.read_text("utf-8"))
    meta_json["orphan_reason"] = cleaned_reason
    _atomic_write(
        meta_path,
        json.dumps(meta_json, indent=2, ensure_ascii=False),
    )
    return meta_path


def load_cached_snapshot(
    snapshots_dir: Path,
    key: str,
    meta_path: Path,
    today: str,
) -> dict[str, Any]:
    meta_json = json.loads(meta_path.read_text("utf-8"))
    sha256_digest = meta_json.get("sha256")
    title = meta_json.get("title")
    extracted_publisher = meta_json.get("extracted_publisher")
    extracted_issued = meta_json.get("extracted_issued")
    retrieved_at = meta_json.get("retrieved_at", today)
    year: int | None = None
    if extracted_issued:
        try:
            year = int(extracted_issued[:4])
        except (ValueError, TypeError):
            pass

    companions = [
        p
        for p in snapshots_dir.glob(f"{key}.*")
        if not p.name.endswith(".meta.json")
        and not p.name.endswith(".extracted.txt")
        and not p.name.endswith(".tmp")
    ]
    if not companions:
        raise SourceVerifyError(f"Missing companion snapshot body for {meta_path}")
    body_file = companions[0]
    snapshot_path = str(body_file)
    orig_ext = str(meta_json.get("original_ext", "")).lower()
    is_pdf = body_file.suffix.lower() == ".pdf" or orig_ext == ".pdf"
    pdf_ok = True

    extracted_path = snapshots_dir / f"{key}.extracted.txt"
    if extracted_path.exists():
        text = extracted_path.read_text("utf-8")
        ext_name = meta_json.get("extractor")
        if ext_name in ("ascii_fallback", "pypdf_error"):
            pdf_ok = False
    else:
        body_bytes = body_file.read_bytes()
        if is_pdf:
            text, pdf_ok, *_ = _extract_pdf_text(body_bytes)
        elif body_file.suffix.lower() in (".html", ".htm"):
            parser = _HtmlSnapshotParser()
            parser.feed(body_bytes.decode("utf-8", errors="replace"))
            text = parser.get_visible_text()
        else:
            text = body_bytes.decode("utf-8", errors="replace")

    return {
        "sha256_digest": sha256_digest,
        "title": title,
        "extracted_publisher": extracted_publisher,
        "extracted_issued": extracted_issued,
        "retrieved_at": retrieved_at,
        "year": year,
        "snapshot_path": snapshot_path,
        "text": text,
        "is_pdf": is_pdf,
        "pdf_ok": pdf_ok,
        "genre": meta_json.get("genre"),
    }


def finalize_snapshot_result(
    *,
    raw_input: str,
    identifier: str,
    identifier_type: str,
    kind: str,
    via: str,
    retrieved_at: str,
    issued: str | None,
    extracted_issued: str | None,
    title: str | None,
    extracted_publisher: str | None,
    year: int | None,
    url: str | None,
    text: str,
    is_pdf: bool,
    pdf_ok: bool,
    cached: bool,
    snapshot_path: str | None,
    meta_path: Path,
    sha256_digest: str | None,
    expect_title: str | None,
    expect_author: str | None,
    expect_year: int | None,
    check_claim: list[str] | None,
    warnings: list[str],
    snapshot_key: str | None = None,
    genre: str | None = None,
) -> VerificationResult:
    meta = SourceMetadata(
        title=title,
        publisher=extracted_publisher,
        year=year,
        url=url,
        abstract_available=bool(text),
        abstract=text,
    )

    effective_issued = issued or extracted_issued
    all_years = {year} if year is not None else set()
    if effective_issued and len(effective_issued) >= 4:
        try:
            all_years.add(int(effective_issued[:4]))
        except ValueError:
            pass

    checks, status_str, ok = _evaluate_checks(
        meta,
        expect_title=expect_title,
        expect_author=expect_author,
        expect_year=expect_year,
        check_claim=check_claim,
        all_years=all_years,
        text_to_check=text,
    )

    if is_pdf and check_claim and not pdf_ok:
        warnings.append(
            "PDF text extraction requires pypdf extra (uv run --extra pdf ...)"
        )
        if (
            status_str == "mismatch"
            and not meta.is_retracted
            and checks.title_match is not False
            and checks.author_match is not False
            and checks.year_match is not False
        ):
            status_str = "unverified"

    evidence = EvidenceRecord(
        cached=cached,
        snapshot_path=snapshot_path,
        meta_path=str(meta_path),
        sha256=sha256_digest,
    )

    res = VerificationResult(
        ok=ok,
        status=status_str,
        input=raw_input,
        identifier=identifier,
        identifier_type=identifier_type,
        kind=kind,
        registration_agency=None,
        via=via,
        retrieved_at=retrieved_at,
        issued=effective_issued,
        metadata=meta,
        checks=checks,
        evidence=evidence,
        warnings=warnings,
        snapshot=snapshot_key,
        genre=genre,
    )
    if ok:
        res.okf_source = res.format_okf_source()
        res.okf_source_entry = res.format_okf_source_entry()
    return res


def verify_url_impl(
    verifier: SourceVerifier,
    target: ClassifiedTarget | str,
    *,
    genre: str | None = None,
    issued: str | None = None,
    expect_title: str | None = None,
    expect_author: str | None = None,
    expect_year: int | None = None,
    check_claim: list[str] | None = None,
) -> VerificationResult:
    if genre is not None and genre not in GENRE_VALUES:
        raise ValueError(f"Unknown source genre: {genre!r} (expected one of {GENRE_VALUES})")
    classified = (
        target
        if isinstance(target, ClassifiedTarget)
        else classify_target(target)
    )
    url = classified.identifier
    key = snapshot_key_for_url(classified)

    snapshots_dir = verifier.cache_dir / "snapshots"
    meta_path = snapshots_dir / f"{key}.meta.json"
    today = date.today().isoformat()
    retrieved_at = today

    cached = False
    snapshot_path: str | None = None
    sha256_digest: str | None = None
    title: str | None = None
    extracted_publisher: str | None = None
    extracted_issued: str | None = None
    year: int | None = None
    text: str = ""
    pdf_ok: bool = True
    is_pdf: bool = False
    effective_genre: str | None = genre
    warnings: list[str] = []

    if meta_path.exists() and not verifier.refresh:
        snap_state = verifier._load_cached_snapshot(snapshots_dir, key, meta_path, today)
        cached = True
        sha256_digest = snap_state["sha256_digest"]
        title = snap_state["title"]
        extracted_publisher = snap_state["extracted_publisher"]
        extracted_issued = snap_state["extracted_issued"]
        retrieved_at = snap_state["retrieved_at"]
        year = snap_state["year"]
        snapshot_path = snap_state["snapshot_path"]
        text = snap_state["text"]
        is_pdf = snap_state["is_pdf"]
        pdf_ok = snap_state["pdf_ok"]
        if effective_genre is None:
            effective_genre = snap_state.get("genre")
    else:
        status, resp_headers, body = verifier._http_request(
            url,
            headers={"Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8"},
            is_ledger=False,
            interval=1.5,
        )
        if len(body) > MAX_SNAPSHOT_BYTES:
            raise SourceVerifyError(
                f"Snapshot exceeds size limit of {MAX_SNAPSHOT_BYTES} bytes ({len(body)} bytes)"
            )

        if status in (401, 403):
            checks = VerificationChecks()
            return VerificationResult(
                ok=False,
                status="unverified",
                input=target if isinstance(target, str) else target.raw_id,
                identifier=url,
                identifier_type="url",
                kind=classified.kind,
                registration_agency=None,
                via="web",
                retrieved_at=today,
                issued=issued or None,
                metadata=SourceMetadata(),
                checks=checks,
                evidence=EvidenceRecord(cached=False),
                error=f"HTTP {status}: paywall or access restricted",
            )

        if status == 404:
            checks = VerificationChecks(
                title_match=False if expect_title else None,
                author_match=False if expect_author else None,
                year_match=False if expect_year else None,
            )
            return VerificationResult(
                ok=False,
                status="not_found",
                input=target if isinstance(target, str) else target.raw_id,
                identifier=url,
                identifier_type="url",
                kind=classified.kind,
                registration_agency=None,
                via="web",
                retrieved_at=today,
                issued=issued or None,
                metadata=SourceMetadata(),
                checks=checks,
                evidence=EvidenceRecord(cached=False),
            )

        if status != 200:
            raise SourceApiError(status, url, body.decode("utf-8", errors="replace"))

        content_type = resp_headers.get("Content-Type", "").lower()
        if "pdf" in content_type or url.lower().endswith(".pdf"):
            ext = "pdf"
        elif "html" in content_type or "xml" in content_type:
            ext = "html"
        elif "text/plain" in content_type:
            ext = "txt"
        else:
            ext = "html" if b"<html" in body.lower() else "bin"

        sha256_digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if ext == "pdf":
            is_pdf = True
            extracted_publisher = None
            extracted_issued = None
            title = None
            year = None
            text, pdf_ok, extractor = _extract_pdf_text(body)
        else:
            parser = _HtmlSnapshotParser()
            parser.feed(body.decode("utf-8", errors="replace"))
            title = parser.get_title()
            extracted_publisher = parser.get_publisher()
            extracted_issued, year = parser.get_date()
            text = parser.get_visible_text()
            extractor = "html.parser"

        body_path = snapshots_dir / f"{key}.{ext}"
        _atomic_write(body_path, body)
        snapshot_path = str(body_path)

        extracted_path = snapshots_dir / f"{key}.extracted.txt"
        _atomic_write(extracted_path, text)
        extracted_bytes = text.encode("utf-8")
        extracted_sha256 = f"sha256:{hashlib.sha256(extracted_bytes).hexdigest()}"

        meta_payload = {
            "url": url,
            "final_url": verifier._last_final_url or url,
            "extractor": extractor,
            "extracted_sha256": extracted_sha256,
            "status": status,
            "content_type": content_type or "application/octet-stream",
            "content_length": len(body),
            "retrieved_at": today,
            "timestamp": now_iso,
            "sha256": sha256_digest,
            "title": title,
            "extracted_publisher": extracted_publisher,
            "extracted_issued": extracted_issued,
        }
        if genre is not None:
            meta_payload["genre"] = genre
        _atomic_write(
            meta_path,
            json.dumps(meta_payload, indent=2, ensure_ascii=False),
        )

    return verifier._finalize_snapshot_result(
        raw_input=target if isinstance(target, str) else target.raw_id,
        identifier=url,
        identifier_type="url",
        kind=classified.kind,
        via="web",
        retrieved_at=retrieved_at,
        issued=issued,
        extracted_issued=extracted_issued,
        title=title,
        extracted_publisher=extracted_publisher,
        year=year,
        url=url,
        text=text,
        is_pdf=is_pdf,
        pdf_ok=pdf_ok,
        cached=cached,
        snapshot_path=snapshot_path,
        meta_path=meta_path,
        sha256_digest=sha256_digest,
        expect_title=expect_title,
        expect_author=expect_author,
        expect_year=expect_year,
        check_claim=check_claim,
        warnings=warnings,
        genre=effective_genre,
    )


def verify_file_impl(
    verifier: SourceVerifier,
    file_path: str | Path,
    *,
    kind: str | None = None,
    genre: str | None = None,
    issued: str | None = None,
    expect_title: str | None = None,
    expect_author: str | None = None,
    expect_year: int | None = None,
    check_claim: list[str] | None = None,
) -> VerificationResult:
    """Verify and snapshot a user-supplied local material file without network calls."""
    effective_kind = kind or "local-file"
    if effective_kind not in KNOWN_SOURCE_KINDS:
        raise ValueError(f"Unknown source kind: {effective_kind!r}")
    if genre is not None and genre not in GENRE_VALUES:
        raise ValueError(f"Unknown source genre: {genre!r} (expected one of {GENRE_VALUES})")

    path = Path(file_path)
    identifier = _sanitize_local_identifier(path.name if path.name else str(file_path))
    today = date.today().isoformat()

    if not path.exists() or not path.is_file():
        checks = VerificationChecks(
            title_match=False if expect_title else None,
            author_match=False if expect_author else None,
            year_match=False if expect_year else None,
        )
        return VerificationResult(
            ok=False,
            status="not_found",
            input=str(file_path),
            identifier=identifier,
            identifier_type="file",
            kind=effective_kind,
            registration_agency=None,
            via="local-file",
            retrieved_at=today,
            issued=issued or None,
            metadata=SourceMetadata(),
            checks=checks,
            evidence=EvidenceRecord(cached=False),
            error=f"Local file not found: {file_path}",
        )

    body = path.read_bytes()
    if len(body) > MAX_SNAPSHOT_BYTES:
        raise SourceVerifyError(
            f"Snapshot exceeds size limit of {MAX_SNAPSHOT_BYTES} bytes ({len(body)} bytes)"
        )

    sha256_hex = hashlib.sha256(body).hexdigest()
    sha256_digest = f"sha256:{sha256_hex}"
    key = snapshot_key_for_file(sha256_hex)

    snapshots_dir = verifier.cache_dir / "snapshots"
    meta_path = snapshots_dir / f"{key}.meta.json"
    retrieved_at = today
    cached = False
    snapshot_path: str | None = None
    title: str | None = None
    extracted_publisher: str | None = None
    extracted_issued: str | None = None
    year: int | None = None
    text: str = ""
    pdf_ok: bool = True
    is_pdf: bool = False
    effective_genre: str | None = genre
    warnings: list[str] = []

    if meta_path.exists() and not verifier.refresh:
        snap_state = verifier._load_cached_snapshot(snapshots_dir, key, meta_path, today)
        cached = True
        sha256_digest = snap_state["sha256_digest"] or sha256_digest
        title = snap_state["title"]
        extracted_publisher = snap_state["extracted_publisher"]
        extracted_issued = snap_state["extracted_issued"]
        retrieved_at = snap_state["retrieved_at"]
        year = snap_state["year"]
        snapshot_path = snap_state["snapshot_path"]
        text = snap_state["text"]
        is_pdf = snap_state["is_pdf"]
        pdf_ok = snap_state["pdf_ok"]
        if effective_genre is None:
            effective_genre = snap_state.get("genre")
    else:
        original_ext = path.suffix.lower().lstrip(".")
        if original_ext == "pdf" or body.startswith(b"%PDF"):
            stored_ext = "pdf"
            is_pdf = True
            text, pdf_ok, extractor = _extract_pdf_text(body)
        elif original_ext in ("html", "htm"):
            stored_ext = "html"
            parser = _HtmlSnapshotParser()
            parser.feed(body.decode("utf-8", errors="replace"))
            title = parser.get_title()
            extracted_publisher = parser.get_publisher()
            extracted_issued, year = parser.get_date()
            text = parser.get_visible_text()
            extractor = "html.parser"
        elif original_ext in ("md", "markdown"):
            # Save Markdown snapshots as .txt so okf validate's rglob('*.md') never parses them as concept notes.
            stored_ext = "txt"
            text = body.decode("utf-8", errors="replace")
            title = _extract_markdown_title(text)
            extractor = "utf-8"
        elif original_ext in ("txt", "json", "csv", "tsv", "xml", "log", "yaml", "yml", "rst"):
            stored_ext = original_ext
            text = body.decode("utf-8", errors="replace")
            extractor = "utf-8"
        else:
            try:
                text = body.decode("utf-8")
                stored_ext = "txt"
                extractor = "utf-8"
            except UnicodeDecodeError:
                text = ""
                stored_ext = "bin"
                extractor = "binary"

        body_path = snapshots_dir / f"{key}.{stored_ext}"
        _atomic_write(body_path, body)
        snapshot_path = str(body_path)

        extracted_path = snapshots_dir / f"{key}.extracted.txt"
        _atomic_write(extracted_path, text)
        extracted_bytes = text.encode("utf-8")
        extracted_sha256 = f"sha256:{hashlib.sha256(extracted_bytes).hexdigest()}"
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        meta_payload = {
            "source_type": "local-file",
            "original_filename": path.name,
            "original_ext": f".{original_ext}" if original_ext else "",
            "stored_ext": f".{stored_ext}",
            "extractor": extractor,
            "extracted_sha256": extracted_sha256,
            "content_length": len(body),
            "retrieved_at": today,
            "timestamp": now_iso,
            "sha256": sha256_digest,
            "title": title,
            "extracted_publisher": extracted_publisher,
            "extracted_issued": extracted_issued,
        }
        if genre is not None:
            meta_payload["genre"] = genre
        _atomic_write(
            meta_path,
            json.dumps(meta_payload, indent=2, ensure_ascii=False),
        )

    return verifier._finalize_snapshot_result(
        raw_input=str(file_path),
        identifier=identifier,
        identifier_type="file",
        kind=effective_kind,
        via="local-file",
        retrieved_at=retrieved_at,
        issued=issued,
        extracted_issued=extracted_issued,
        title=title,
        extracted_publisher=extracted_publisher,
        year=year,
        url=None,
        text=text,
        is_pdf=is_pdf,
        pdf_ok=pdf_ok,
        cached=cached,
        snapshot_path=snapshot_path,
        meta_path=meta_path,
        sha256_digest=sha256_digest,
        expect_title=expect_title,
        expect_author=expect_author,
        expect_year=expect_year,
        check_claim=check_claim,
        warnings=warnings,
        snapshot_key=key,
        genre=effective_genre,
    )
