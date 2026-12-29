"""DOI (Crossref/JaLC/CSL/OpenAlex) and arXiv ledger verification helpers."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from datetime import date
from typing import TYPE_CHECKING, Any

from okf_kb_agent._common import _atomic_write, _safe_name
from okf_kb_agent.wiki.model import GENRE_VALUES

from ._verify_parsers import (
    _parse_arxiv_abs_html,
    _parse_openalex_work,
    _reconstruct_openalex_abstract,
)
from ._verify_types import (
    ClassifiedTarget,
    EvidenceRecord,
    SourceApiError,
    SourceMetadata,
    SourceRateLimitError,
    VerificationChecks,
    VerificationResult,
    _evaluate_checks,
    classify_target,
)

if TYPE_CHECKING:
    from .verify import SourceVerifier

__all__ = [
    "doi_fallback_impl",
    "fetch_openalex_abstract_impl",
    "verify_arxiv_impl",
    "verify_doi_impl",
]


def verify_doi_impl(
    verifier: SourceVerifier,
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
    if genre is not None and genre not in GENRE_VALUES:
        raise ValueError(f"Unknown source genre: {genre!r} (expected one of {GENRE_VALUES})")
    classified = (
        target
        if isinstance(target, ClassifiedTarget)
        else classify_target(target)
    )
    bare_doi = classified.identifier
    safe_doi = _safe_name(bare_doi)
    today = date.today().isoformat()
    retrieved_at = today

    crossref_cache = verifier.cache_dir / "crossref" / f"{safe_doi}.json"
    cached = False
    raw_path: str | None = None
    sha256_digest: str | None = None
    agency: str | None = None
    via: str = "crossref"
    meta = SourceMetadata()
    extracted_issued: str | None = None
    all_years: set[int] = set()

    # 1. Try Crossref Cache
    if crossref_cache.exists() and not verifier.refresh:
        cached = True
        raw_path = str(crossref_cache)
        data_bytes = crossref_cache.read_bytes()
        sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
        payload = json.loads(data_bytes.decode("utf-8"))
        agency = "crossref"
        via = "crossref"
        meta, extracted_issued, all_years = verifier._parse_crossref_work(payload)
    else:
        # Step 1: Call Crossref Works API
        quoted_doi = urllib.parse.quote(bare_doi, safe="")
        url = f"https://api.crossref.org/works/{quoted_doi}"
        if verifier.mailto:
            quoted_mailto = urllib.parse.quote(verifier.mailto)
            url_with_mail = f"{url}?mailto={quoted_mailto}"
        else:
            url_with_mail = url

        status, _, body = verifier._http_request(url_with_mail, is_ledger=True, interval=1.5)
        if status == 200:
            agency = "crossref"
            via = "crossref"
            _atomic_write(crossref_cache, body.decode("utf-8", errors="replace"))
            raw_path = str(crossref_cache)
            sha256_digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
            payload = json.loads(body.decode("utf-8"))
            meta, extracted_issued, all_years = verifier._parse_crossref_work(payload)
        elif status == 404:
            # Step 2: Fallback
            agency, via, meta, extracted_issued, all_years, raw_path, sha256_digest = (
                verifier._doi_fallback(bare_doi, safe_doi)
            )
            if agency is None:
                # Not found anywhere
                checks = VerificationChecks(
                    title_match=False if expect_title else None,
                    author_match=False if expect_author else None,
                    year_match=False if expect_year else None,
                )
                return VerificationResult(
                    ok=False,
                    status="not_found",
                    input=target if isinstance(target, str) else target.raw_id,
                    identifier=bare_doi,
                    identifier_type="doi",
                    kind=classified.kind,
                    registration_agency=None,
                    via="crossref",
                    retrieved_at=retrieved_at,
                    issued=issued or None,
                    metadata=meta,
                    checks=checks,
                    evidence=EvidenceRecord(cached=False),
                    okf_source=None,
                )
        else:
            raise SourceApiError(status, url, body.decode("utf-8", errors="replace"))

    # Fallback to OpenAlex for abstract if registry verification succeeded without one
    if meta.abstract is None:
        oa_abstract, oa_source = verifier._fetch_openalex_abstract(bare_doi, safe_doi)
        if oa_abstract:
            meta.abstract = oa_abstract
            meta.abstract_available = True
            meta.abstract_source = oa_source

    effective_issued = issued or extracted_issued
    checks, status_str, ok = _evaluate_checks(
        meta,
        expect_title=expect_title,
        expect_author=expect_author,
        expect_year=expect_year,
        check_claim=check_claim,
        all_years=all_years,
    )

    warnings: list[str] = []
    if meta.work_type == "posted-content" and classified.kind == "paper":
        warnings.append(
            "work_type is posted-content (preprint); consider kind=preprint"
        )

    evidence = EvidenceRecord(
        cached=cached,
        raw_path=raw_path,
        sha256=sha256_digest,
    )

    res = VerificationResult(
        ok=ok,
        status=status_str,
        input=target if isinstance(target, str) else target.raw_id,
        identifier=bare_doi,
        identifier_type="doi",
        kind=classified.kind,
        registration_agency=agency,
        via=via,
        retrieved_at=retrieved_at,
        issued=effective_issued,
        metadata=meta,
        checks=checks,
        evidence=evidence,
        warnings=warnings,
        genre=genre,
    )
    if ok:
        res.okf_source = res.format_okf_source()
        res.okf_source_entry = res.format_okf_source_entry()
    return res



def doi_fallback_impl(
    verifier: SourceVerifier, bare_doi: str, safe_doi: str
) -> tuple[str | None, str, SourceMetadata, str | None, set[int], str | None, str | None]:
    quoted_doi = urllib.parse.quote(bare_doi, safe="")
    # Step 2a: Check DOI RA
    ra_cache = verifier.cache_dir / "doi_ra" / f"{safe_doi}.json"
    ra_name: str | None = None
    if ra_cache.exists() and not verifier.refresh:
        ra_bytes = ra_cache.read_bytes()
        ra_list = json.loads(ra_bytes.decode("utf-8"))
        if isinstance(ra_list, list) and ra_list:
            ra_name = ra_list[0].get("RA")
    else:
        ra_url = f"https://doi.org/ra/{quoted_doi}"
        status, _, body = verifier._http_request(ra_url, is_ledger=True, interval=1.5)
        if status == 200:
            ra_list = json.loads(body.decode("utf-8"))
            if isinstance(ra_list, list) and ra_list:
                item = ra_list[0]
                if item.get("status") in ("DOI does not exist", "Invalid DOI"):
                    return None, "crossref", SourceMetadata(), None, set(), None, None
                ra_name = item.get("RA")
                _atomic_write(ra_cache, body.decode("utf-8", errors="replace"))

    # Step 2b: JaLC API if RA == "JaLC"
    if ra_name == "JaLC":
        jalc_cache = verifier.cache_dir / "jalc" / f"{safe_doi}.json"
        if jalc_cache.exists() and not verifier.refresh:
            jalc_bytes = jalc_cache.read_bytes()
            payload = json.loads(jalc_bytes.decode("utf-8"))
            meta, issued, years = verifier._parse_jalc_work(payload)
            sha = f"sha256:{hashlib.sha256(jalc_bytes).hexdigest()}"
            return "jalc", "jalc", meta, issued, years, str(jalc_cache), sha
        else:
            jalc_url = f"https://api.japanlinkcenter.org/dois/{quoted_doi}"
            status, _, body = verifier._http_request(
                jalc_url,
                headers={"Accept": "application/json"},
                is_ledger=True,
                interval=1.5,
            )
            if status == 200:
                _atomic_write(jalc_cache, body.decode("utf-8", errors="replace"))
                payload = json.loads(body.decode("utf-8"))
                meta, issued, years = verifier._parse_jalc_work(payload)
                sha = f"sha256:{hashlib.sha256(body).hexdigest()}"
                return "jalc", "jalc", meta, issued, years, str(jalc_cache), sha

    # Step 2c: doi.org content negotiation
    csl_cache = verifier.cache_dir / "doi_csl" / f"{safe_doi}.json"
    if csl_cache.exists() and not verifier.refresh:
        csl_bytes = csl_cache.read_bytes()
        payload = json.loads(csl_bytes.decode("utf-8"))
        meta, issued, years = verifier._parse_csl_json(payload)
        sha = f"sha256:{hashlib.sha256(csl_bytes).hexdigest()}"
        agency = ra_name.lower() if ra_name else "datacite"
        return agency, agency, meta, issued, years, str(csl_cache), sha
    else:
        doi_url = f"https://doi.org/{urllib.parse.quote(bare_doi, safe='/')}"
        status, _, body = verifier._http_request(
            doi_url,
            headers={"Accept": "application/vnd.citationstyles.csl+json"},
            is_ledger=True,
            interval=1.5,
        )
        if status == 200:
            _atomic_write(csl_cache, body.decode("utf-8", errors="replace"))
            payload = json.loads(body.decode("utf-8"))
            meta, issued, years = verifier._parse_csl_json(payload)
            sha = f"sha256:{hashlib.sha256(body).hexdigest()}"
            agency = ra_name.lower() if ra_name else "datacite"
            return agency, agency, meta, issued, years, str(csl_cache), sha

    return None, "crossref", SourceMetadata(), None, set(), None, None



def fetch_openalex_abstract_impl(
    verifier: SourceVerifier, bare_doi: str, safe_doi: str
) -> tuple[str | None, str | None]:
    """Fetch abstract from OpenAlex for a DOI, returning (abstract, abstract_source).

    Caches the raw JSON at cache_dir / 'openalex' / f'{safe_doi}.json'.
    Returns (None, None) gracefully on any error or missing abstract.
    """
    openalex_cache = verifier.cache_dir / "openalex" / f"{safe_doi}.json"
    payload: dict[str, Any] | None = None

    if openalex_cache.exists() and not verifier.refresh:
        try:
            data_bytes = openalex_cache.read_bytes()
            payload = json.loads(data_bytes.decode("utf-8"))
        except Exception:
            payload = None

    if payload is None:
        quoted_doi = urllib.parse.quote(bare_doi, safe="")
        url = f"https://api.openalex.org/works/https://doi.org/{quoted_doi}"
        if verifier.mailto:
            quoted_mailto = urllib.parse.quote(verifier.mailto)
            url_with_mail = f"{url}?mailto={quoted_mailto}"
        else:
            url_with_mail = url

        try:
            status, _, body = verifier._http_request(
                url_with_mail, is_ledger=True, interval=1.5
            )
            if status == 200:
                _atomic_write(openalex_cache, body.decode("utf-8", errors="replace"))
                payload = json.loads(body.decode("utf-8"))
        except Exception:
            return None, None

    if isinstance(payload, dict):
        inverted = payload.get("abstract_inverted_index")
        abstract = _reconstruct_openalex_abstract(inverted)
        if abstract:
            return abstract, "openalex"

    return None, None



def verify_arxiv_impl(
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
    bare_id = classified.raw_id
    safe_id = _safe_name(bare_id)
    today = date.today().isoformat()
    retrieved_at = today

    arxiv_dir = verifier.cache_dir / "arxiv"
    cache_path = arxiv_dir / f"{safe_id}.xml"
    abs_cache_path = arxiv_dir / f"{safe_id}.html"
    oa_cache_path = arxiv_dir / f"{safe_id}.json"
    meta_path = arxiv_dir / f"{safe_id}.meta.json"

    cached = False
    raw_path: str | None = None
    sha256_digest: str | None = None
    url = f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(bare_id)}"
    via = "arxiv"
    registration_agency = "arxiv"
    fallback_warning: str | None = None
    versionless_id = re.sub(r"v\d+$", "", bare_id)

    def _make_not_found(
        meta_obj: SourceMetadata, *, is_cached: bool, via_val: str, warn_list: list[str]
    ) -> VerificationResult:
        checks_nf = VerificationChecks(
            title_match=False if expect_title else None,
            author_match=False if expect_author else None,
            year_match=False if expect_year else None,
        )
        return VerificationResult(
            ok=False,
            status="not_found",
            input=target if isinstance(target, str) else target.raw_id,
            identifier=classified.identifier,
            identifier_type="arxiv",
            kind=classified.kind,
            registration_agency=None,
            via=via_val,
            retrieved_at=retrieved_at,
            issued=issued or None,
            metadata=meta_obj,
            checks=checks_nf,
            evidence=EvidenceRecord(cached=is_cached),
            warnings=warn_list,
            okf_source=None,
        )

    def _read_sidecar() -> dict[str, Any]:
        if not meta_path.is_file():
            return {}
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    cache_hit = False
    if not verifier.refresh:
        if cache_path.exists():
            cache_hit = True
            cached = True
            raw_path = str(cache_path)
            data_bytes = cache_path.read_bytes()
            sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
            xml_text = data_bytes.decode("utf-8", errors="replace")
            meta, extracted_issued, all_years, found = verifier._parse_arxiv_atom(xml_text)
            if not found:
                return _make_not_found(meta, is_cached=True, via_val="arxiv", warn_list=[])
        elif abs_cache_path.exists():
            sidecar = _read_sidecar()
            abs_url = f"https://arxiv.org/abs/{urllib.parse.quote(bare_id, safe='/')}"
            data_bytes = abs_cache_path.read_bytes()
            html_text = data_bytes.decode("utf-8", errors="replace")
            meta, extracted_issued, all_years, found = _parse_arxiv_abs_html(
                html_text, default_url=abs_url
            )
            if found:
                cache_hit = True
                cached = True
                raw_path = str(abs_cache_path)
                sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
                via = "arxiv-abs"
                registration_agency = "arxiv"
                url = str(sidecar.get("url") or abs_url)
                fallback_warning = str(
                    sidecar.get("fallback_warning")
                    or "arXiv API unavailable (cached fallback); verified via fallback surface"
                )
        elif oa_cache_path.exists():
            sidecar = _read_sidecar()
            arxiv_doi = f"10.48550/arXiv.{versionless_id}".lower()
            oa_url = f"https://api.openalex.org/works/https://doi.org/{urllib.parse.quote(arxiv_doi, safe='')}"
            data_bytes = oa_cache_path.read_bytes()
            try:
                oa_payload = json.loads(data_bytes.decode("utf-8"))
            except Exception:
                oa_payload = None
            if isinstance(oa_payload, dict):
                meta, extracted_issued, all_years, found = _parse_openalex_work(
                    oa_payload, bare_id=bare_id
                )
                if found:
                    cache_hit = True
                    cached = True
                    raw_path = str(oa_cache_path)
                    sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
                    via = "openalex"
                    registration_agency = "openalex"
                    url = str(sidecar.get("url") or oa_url)
                    fallback_warning = str(
                        sidecar.get("fallback_warning")
                        or "arXiv API unavailable (cached fallback); verified via fallback surface"
                    )

    if not cache_hit:
        try:
            status, _, body = verifier._http_request(url, is_ledger=True, interval=3.0)
            if status != 200:
                raise SourceApiError(status, url, body.decode("utf-8", errors="replace"))

            xml_text = body.decode("utf-8", errors="replace")
            meta, extracted_issued, all_years, found = verifier._parse_arxiv_atom(xml_text)
            if not found:
                return _make_not_found(meta, is_cached=False, via_val="arxiv", warn_list=[])

            _atomic_write(cache_path, xml_text)
            raw_path = str(cache_path)
            data_bytes = cache_path.read_bytes()
            sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
            for stale in (abs_cache_path, oa_cache_path):
                if stale.exists():
                    stale.unlink(missing_ok=True)
        except SourceRateLimitError as rate_exc:
            fallback_warning = (
                f"arXiv API unavailable ({rate_exc}); verified via fallback surface"
            )
            resolved_fallback = False

            # Stage 1: arXiv abstract HTML page
            abs_url = f"https://arxiv.org/abs/{urllib.parse.quote(bare_id, safe='/')}"
            try:
                abs_status, _, abs_body = verifier._http_request(
                    abs_url, is_ledger=False, interval=1.5
                )
                if abs_status == 404:
                    return _make_not_found(
                        SourceMetadata(),
                        is_cached=False,
                        via_val="arxiv-abs",
                        warn_list=[fallback_warning],
                    )
                if abs_status == 200:
                    html_text = abs_body.decode("utf-8", errors="replace")
                    meta, extracted_issued, all_years, found = _parse_arxiv_abs_html(
                        html_text, default_url=abs_url
                    )
                    if found:
                        _atomic_write(abs_cache_path, html_text)
                        raw_path = str(abs_cache_path)
                        data_bytes = abs_cache_path.read_bytes()
                        sha256_digest = f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
                        via = "arxiv-abs"
                        registration_agency = "arxiv"
                        url = abs_url
                        resolved_fallback = True
                        for stale in (cache_path, oa_cache_path):
                            if stale.exists():
                                stale.unlink(missing_ok=True)
            except (SourceRateLimitError, SourceApiError):
                pass

            # Stage 2: OpenAlex by versionless arXiv DOI
            if not resolved_fallback:
                arxiv_doi = f"10.48550/arXiv.{versionless_id}".lower()
                quoted_doi = urllib.parse.quote(arxiv_doi, safe="")
                oa_url = f"https://api.openalex.org/works/https://doi.org/{quoted_doi}"
                if verifier.mailto:
                    oa_url_req = f"{oa_url}?mailto={urllib.parse.quote(verifier.mailto)}"
                else:
                    oa_url_req = oa_url
                try:
                    oa_status, _, oa_body = verifier._http_request(
                        oa_url_req, is_ledger=False, interval=1.5
                    )
                    if oa_status == 200:
                        oa_text = oa_body.decode("utf-8", errors="replace")
                        try:
                            oa_payload = json.loads(oa_text)
                        except json.JSONDecodeError:
                            oa_payload = None
                        if isinstance(oa_payload, dict):
                            meta, extracted_issued, all_years, found = _parse_openalex_work(
                                oa_payload, bare_id=bare_id
                            )
                            if found:
                                _atomic_write(oa_cache_path, oa_text)
                                raw_path = str(oa_cache_path)
                                data_bytes = oa_cache_path.read_bytes()
                                sha256_digest = (
                                    f"sha256:{hashlib.sha256(data_bytes).hexdigest()}"
                                )
                                via = "openalex"
                                registration_agency = "openalex"
                                url = oa_url
                                resolved_fallback = True
                                for stale in (cache_path, abs_cache_path):
                                    if stale.exists():
                                        stale.unlink(missing_ok=True)
                except (SourceRateLimitError, SourceApiError):
                    pass

            if not resolved_fallback:
                raise rate_exc

    effective_issued = issued or extracted_issued

    meta_payload: dict[str, Any] = {
        "identifier": f"arXiv:{bare_id}",
        "identifier_type": "arxiv",
        "kind": classified.kind,
        "url": url,
        "via": via,
        "retrieved_at": retrieved_at,
        "sha256": sha256_digest,
        "title": meta.title,
        "issued": effective_issued,
    }
    if fallback_warning:
        meta_payload["fallback_warning"] = fallback_warning
    _atomic_write(
        meta_path,
        json.dumps(meta_payload, indent=2, ensure_ascii=False),
    )
    checks, status_str, ok = _evaluate_checks(
        meta,
        expect_title=expect_title,
        expect_author=expect_author,
        expect_year=expect_year,
        check_claim=check_claim,
        all_years=all_years,
    )

    warnings: list[str] = []
    if fallback_warning:
        warnings.append(fallback_warning)
    if via == "openalex" and versionless_id != bare_id:
        warnings.append(
            f"OpenAlex is version-agnostic; resolved versionless arXiv:{versionless_id} for requested {bare_id}"
        )
    if meta.published_doi:
        warnings.append(
            f"published DOI {meta.published_doi} exists; policy prefers Version of Record (paper:{meta.published_doi})"
        )

    evidence = EvidenceRecord(
        cached=cached,
        raw_path=raw_path,
        meta_path=str(meta_path),
        sha256=sha256_digest,
    )

    res = VerificationResult(
        ok=ok,
        status=status_str,
        input=target if isinstance(target, str) else target.raw_id,
        identifier=classified.identifier,
        identifier_type="arxiv",
        kind=classified.kind,
        registration_agency=registration_agency,
        via=via,
        retrieved_at=retrieved_at,
        issued=effective_issued,
        metadata=meta,
        checks=checks,
        evidence=evidence,
        warnings=warnings,
        genre=genre,
    )
    if ok:
        res.okf_source = res.format_okf_source()
        res.okf_source_entry = res.format_okf_source_entry()
    return res

