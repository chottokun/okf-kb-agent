"""OKF source verification tool (okf verify-source).

Provides deterministic ledger verification (Crossref, JaLC, DataCite, arXiv)
and Web URL snapshot capturing with publisher extraction and SHA-256 evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any, Callable

from okf_kb_agent import __version__
from okf_kb_agent._common import RateLimiter, _atomic_write, _safe_name
from okf_kb_agent.wiki.model import GENRE_VALUES

from ._verify_ledgers import (
    doi_fallback_impl,
    fetch_openalex_abstract_impl,
    verify_arxiv_impl,
    verify_doi_impl,
)
from ._verify_parsers import (
    _ArxivAbsParser,
    _HtmlSnapshotParser,
    _extract_markdown_title,
    _extract_pdf_text,
    _extract_response_url,
    _normalize_arxiv_author,
    _normalize_date_str,
    _parse_arxiv_abs_html,
    _parse_date_parts,
    _parse_openalex_work,
    _reconstruct_openalex_abstract,
    _run_pdftotext,
    _strip_jats_xml,
    parse_arxiv_atom,
    parse_crossref_work,
    parse_csl_json,
    parse_jalc_work,
)
from ._verify_snapshots import (
    MAX_SNAPSHOT_BYTES,
    _sanitize_local_identifier,
    finalize_snapshot_result,
    load_cached_snapshot,
    set_snapshot_orphan_reason,
    snapshot_key_for_file,
    snapshot_key_for_url,
    verify_file_impl,
    verify_url_impl,
)
from ._verify_types import (
    ClassifiedTarget,
    EvidenceRecord,
    SourceApiError,
    SourceMetadata,
    SourceOfflineError,
    SourceRateLimitError,
    SourceVerifyError,
    VerificationChecks,
    VerificationResult,
    _claim_in_content,
    _clean_space,
    _evaluate_checks,
    _normalize_claim_text,
    classify_target,
)

__all__ = [
    "ClassifiedTarget",
    "DEFAULT_CACHE_DIR",
    "EvidenceRecord",
    "MAX_SNAPSHOT_BYTES",
    "SourceApiError",
    "SourceMetadata",
    "SourceOfflineError",
    "SourceRateLimitError",
    "SourceVerifier",
    "SourceVerifyError",
    "VerificationChecks",
    "VerificationResult",
    "classify_target",
    "set_snapshot_orphan_reason",
    "snapshot_key_for_file",
    "snapshot_key_for_url",
]

DEFAULT_CACHE_DIR = Path("data/external/source_verify")
_atomic_write_bytes = _atomic_write


class SourceVerifier:
    """Verifier for DOIs, arXiv IDs, and Web URLs with cache and politeness."""

    def __init__(
        self,
        *,
        cache_dir: Path | str | None = None,
        transports: Callable[[urllib.request.Request, float], Any] | None = None,
        limiter: RateLimiter | None = None,
        offline: bool = False,
        refresh: bool = False,
        mailto: str | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        retries: int = 2,
        timeout: float = 30.0,
        sleep: float | None = None,
        no_rate_state: bool = False,
    ) -> None:
        self.cache_dir = Path(cache_dir or DEFAULT_CACHE_DIR)
        self.transports = transports
        self.offline = offline
        self.refresh = refresh
        self.mailto = (
            mailto
            or os.environ.get("OKF_VERIFY_MAILTO")
            or os.environ.get("CROSSREF_MAILTO")
        )
        self.sleeper = sleeper
        self.clock = clock
        self.retries = max(0, int(retries))
        self.timeout = float(timeout)
        self.default_sleep = sleep
        self._last_final_url: str = ""

        state_path = None
        if not no_rate_state:
            state_path = (
                os.environ.get("OKF_VERIFY_RATE_STATE")
                or self.cache_dir.parent / "source_verify_rate_state.json"
            )

        self.limiter = limiter or RateLimiter(
            min_interval=self.default_sleep if self.default_sleep is not None else 1.5,
            clock=clock,
            sleeper=sleeper,
            state_path=state_path,
        )

    def _get_ua(self) -> str:
        if self.mailto:
            return f"okf-kb-agent/{__version__} (research; cache-first; mailto:{self.mailto})"
        return f"okf-kb-agent/{__version__} (research; cache-first)"

    def _http_request(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        is_ledger: bool = True,
        interval: float = 1.5,
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers = {"User-Agent": self._get_ua()}
        if headers:
            req_headers.update(headers)

        req = urllib.request.Request(url, headers=req_headers)

        effective_interval = (
            self.default_sleep if self.default_sleep is not None else interval
        )
        self.limiter.min_interval = effective_interval
        self.limiter.wait()

        for attempt in range(self.retries + 1):
            if self.offline:
                raise SourceOfflineError(f"Offline mode: cache miss for {url}")
            try:
                if self.transports is not None:
                    resp = self.transports(req, self.timeout)
                else:
                    resp = urllib.request.urlopen(req, timeout=self.timeout)

                self._last_final_url = _extract_response_url(resp, url)

                with resp:
                    body = resp.read()
                    status = getattr(resp, "status", 200)
                    resp_headers = {}
                    if hasattr(resp, "headers") and resp.headers:
                        resp_headers = {k: v for k, v in resp.headers.items()}
                    return status, resp_headers, body
            except urllib.error.HTTPError as exc:
                self._last_final_url = _extract_response_url(exc, url)
                status = exc.code
                # Read and close the error body immediately: HTTPError wraps the
                # response stream and leaks it (ResourceWarning) if left open.
                with closing(exc):
                    body = exc.read() if hasattr(exc, "read") else b""
                resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers else {}

                if status == 404:
                    return 404, resp_headers, body
                if status == 429:
                    retry_after_hdr = resp_headers.get("Retry-After", "0")
                    try:
                        retry_after = float(retry_after_hdr)
                    except ValueError:
                        retry_after = 0.0
                    if attempt < self.retries:
                        wait_s = max(retry_after, 2.5 * (2**attempt))
                        self.sleeper(wait_s)
                        continue
                    raise SourceRateLimitError(
                        f"Rate limit exceeded (HTTP 429) for {url}"
                    ) from exc
                if status in (500, 502, 503, 504):
                    if attempt < self.retries:
                        wait_s = 2.5 * (2**attempt)
                        self.sleeper(wait_s)
                        continue
                    raise SourceApiError(status, url, body.decode("utf-8", errors="replace")) from exc
                if status in (401, 403):
                    if is_ledger:
                        raise SourceRateLimitError(
                            f"Access forbidden (HTTP {status}) on ledger API {url}"
                        ) from exc
                    return status, resp_headers, body
                raise SourceApiError(status, url, body.decode("utf-8", errors="replace")) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < self.retries:
                    self.sleeper(2.5 * (2**attempt))
                    continue
                raise SourceApiError(0, url, str(exc)) from exc

        raise SourceApiError(0, url, "Max retries exceeded")

    def verify(
        self,
        target: str,
        *,
        kind: str | None = None,
        genre: str | None = None,
        issued: str | None = None,
        expect_title: str | None = None,
        expect_author: str | None = None,
        expect_year: int | None = None,
        check_claim: list[str] | None = None,
        verify_landing: bool = False,
    ) -> VerificationResult:
        if genre is not None and genre not in GENRE_VALUES:
            raise ValueError(f"Unknown source genre: {genre!r} (expected one of {GENRE_VALUES})")
        classified = classify_target(target, kind=kind)
        if classified.identifier_type == "doi":
            return self.verify_doi(
                classified,
                genre=genre,
                issued=issued,
                expect_title=expect_title,
                expect_author=expect_author,
                expect_year=expect_year,
                check_claim=check_claim,
                verify_landing=verify_landing,
            )
        if classified.identifier_type == "arxiv":
            return self.verify_arxiv(
                classified,
                genre=genre,
                issued=issued,
                expect_title=expect_title,
                expect_author=expect_author,
                expect_year=expect_year,
                check_claim=check_claim,
            )
        if classified.identifier_type == "url":
            return self.verify_url(
                classified,
                genre=genre,
                issued=issued,
                expect_title=expect_title,
                expect_author=expect_author,
                expect_year=expect_year,
                check_claim=check_claim,
            )
        raise NotImplementedError(
            f"Identifier type {classified.identifier_type} implemented in later units"
        )

    def verify_doi(
        self,
        target: ClassifiedTarget | str,
        *,
        genre: str | None = None,
        issued: str | None = None,
        expect_title: str | None = None,
        expect_author: str | None = None,
        expect_year: int | None = None,
        check_claim: list[str] | None = None,
        verify_landing: bool = False,
    ) -> VerificationResult:
        return verify_doi_impl(
            self,
            target,
            genre=genre,
            issued=issued,
            expect_title=expect_title,
            expect_author=expect_author,
            expect_year=expect_year,
            check_claim=check_claim,
            verify_landing=verify_landing,
        )

    def _doi_fallback(
        self, bare_doi: str, safe_doi: str
    ) -> tuple[str | None, str, SourceMetadata, str | None, set[int], str | None, str | None]:
        return doi_fallback_impl(self, bare_doi, safe_doi)

    def _fetch_openalex_abstract(
        self, bare_doi: str, safe_doi: str
    ) -> tuple[str | None, str | None]:
        return fetch_openalex_abstract_impl(self, bare_doi, safe_doi)

    def _parse_crossref_work(
        self, payload: dict[str, Any]
    ) -> tuple[SourceMetadata, str | None, set[int]]:
        return parse_crossref_work(payload)

    def _parse_jalc_work(
        self, payload: dict[str, Any]
    ) -> tuple[SourceMetadata, str | None, set[int]]:
        return parse_jalc_work(payload)

    def _parse_csl_json(
        self, payload: dict[str, Any]
    ) -> tuple[SourceMetadata, str | None, set[int]]:
        return parse_csl_json(payload)

    def _parse_arxiv_atom(
        self, xml_text: str
    ) -> tuple[SourceMetadata, str | None, set[int], bool]:
        return parse_arxiv_atom(xml_text)

    def verify_arxiv(
        self,
        target: ClassifiedTarget | str,
        *,
        genre: str | None = None,
        issued: str | None = None,
        expect_title: str | None = None,
        expect_author: str | None = None,
        expect_year: int | None = None,
        check_claim: list[str] | None = None,
    ) -> VerificationResult:
        return verify_arxiv_impl(
            self,
            target,
            genre=genre,
            issued=issued,
            expect_title=expect_title,
            expect_author=expect_author,
            expect_year=expect_year,
            check_claim=check_claim,
        )

    def verify_url(
        self,
        target: ClassifiedTarget | str,
        *,
        genre: str | None = None,
        issued: str | None = None,
        expect_title: str | None = None,
        expect_author: str | None = None,
        expect_year: int | None = None,
        check_claim: list[str] | None = None,
    ) -> VerificationResult:
        return verify_url_impl(
            self,
            target,
            genre=genre,
            issued=issued,
            expect_title=expect_title,
            expect_author=expect_author,
            expect_year=expect_year,
            check_claim=check_claim,
        )

    def _load_cached_snapshot(
        self,
        snapshots_dir: Path,
        key: str,
        meta_path: Path,
        today: str,
    ) -> dict[str, Any]:
        return load_cached_snapshot(snapshots_dir, key, meta_path, today)

    def _finalize_snapshot_result(self, **kwargs: Any) -> VerificationResult:
        return finalize_snapshot_result(**kwargs)

    @staticmethod
    def _extract_markdown_title(text: str) -> str | None:
        return _extract_markdown_title(text)

    def verify_file(
        self,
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
        return verify_file_impl(
            self,
            file_path,
            kind=kind,
            genre=genre,
            issued=issued,
            expect_title=expect_title,
            expect_author=expect_author,
            expect_year=expect_year,
            check_claim=check_claim,
        )
