"""Data models, exceptions, target classification, and claim evaluation for source verification."""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import asdict, dataclass, field
from typing import Any

from okf_kb_agent._common import OkfError
from okf_kb_agent.wiki.model import KNOWN_SOURCE_KINDS, parse_source_entry

__all__ = [
    "ClassifiedTarget",
    "EvidenceRecord",
    "SourceApiError",
    "SourceMetadata",
    "SourceOfflineError",
    "SourceRateLimitError",
    "SourceVerifyError",
    "VerificationChecks",
    "VerificationResult",
    "classify_target",
]


class SourceVerifyError(OkfError, RuntimeError):
    """Base exception for source verification errors."""


class SourceOfflineError(SourceVerifyError):
    """Raised when an operation requires network in offline mode."""


class SourceRateLimitError(SourceVerifyError):
    """Raised when rate limits or HTTP 429 retries are exceeded."""


class SourceApiError(SourceVerifyError):
    """Raised on upstream HTTP or API errors."""

    def __init__(self, status: int, url: str, body: str = "") -> None:
        super().__init__(f"HTTP {status} from {url}: {body[:200]}")
        self.status = status
        self.url = url
        self.body = body


@dataclass(frozen=True)
class ClassifiedTarget:
    kind: str
    identifier: str
    identifier_type: str  # "doi" | "arxiv" | "url"
    raw_id: str


@dataclass
class SourceMetadata:
    title: str | None = None
    alternate_titles: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    publisher: str | None = None
    year: int | None = None
    container_title: str | None = None
    work_type: str | None = None
    is_retracted: bool = False
    published_doi: str | None = None
    url: str | None = None
    abstract_available: bool = False
    abstract: str | None = None
    abstract_source: str | None = None


@dataclass
class VerificationChecks:
    title_match: bool | None = None
    author_match: bool | None = None
    year_match: bool | None = None
    claim_matches: dict[str, bool] = field(default_factory=dict)
    claims_checked: bool = False
    content_available: bool | None = None


@dataclass
class EvidenceRecord:
    cached: bool = False
    raw_path: str | None = None
    snapshot_path: str | None = None
    meta_path: str | None = None
    sha256: str | None = None


@dataclass
class VerificationResult:
    ok: bool
    status: str  # "verified" | "not_found" | "mismatch" | "unverified" | "error"
    input: str
    identifier: str
    identifier_type: str
    kind: str
    registration_agency: str | None
    via: str
    retrieved_at: str
    issued: str | None
    metadata: SourceMetadata
    checks: VerificationChecks
    evidence: EvidenceRecord
    okf_source: str | None = None
    okf_source_entry: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    snapshot: str | None = None
    genre: str | None = None

    def format_okf_source(self) -> str | None:
        """Format an OKF frontmatter source entry if verification succeeded."""
        if self.status != "verified":
            return None

        tokens = [f"{self.kind}:{self.identifier}"]
        if self.issued:
            tokens.append(f"issued={self.issued}")
        if self.retrieved_at:
            tokens.append(f"retrieved={self.retrieved_at}")
        if self.via:
            tokens.append(f"via={self.via}")
        if self.snapshot:
            tokens.append(f"snapshot={self.snapshot}")
        if self.genre:
            tokens.append(f"genre={self.genre}")

        source_str = " ".join(tokens)
        # Validate format against model parser
        parse_source_entry(source_str)
        return source_str

    def format_okf_source_entry(self) -> dict[str, Any] | None:
        """Format a v0.3 ``sources`` entry dict if verification succeeded."""
        source_str = self.okf_source or self.format_okf_source()
        if not source_str:
            return None
        from .convert import convert_source_string

        title = self.metadata.title if self.metadata and self.metadata.title else None
        entry, _ = convert_source_string(source_str, title=title)
        return entry

    def as_dict(self) -> dict[str, Any]:
        """Convert verification result to dictionary matching the JSON output contract."""
        return {
            "ok": self.ok,
            "status": self.status,
            "input": self.input,
            "identifier": self.identifier,
            "identifier_type": self.identifier_type,
            "kind": self.kind,
            "registration_agency": self.registration_agency,
            "via": self.via,
            "retrieved_at": self.retrieved_at,
            "issued": self.issued,
            "genre": self.genre,
            "metadata": asdict(self.metadata),
            "checks": asdict(self.checks),
            "evidence": asdict(self.evidence),
            "okf_source": self.okf_source or self.format_okf_source(),
            "okf_source_entry": (
                self.okf_source_entry or self.format_okf_source_entry()
            ),
            "warnings": list(self.warnings),
            "error": self.error,
        }


# Target classification

_DOI_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?(10\.\d{4,9}/[^\s]+)$",
    re.IGNORECASE,
)
_ARXIV_MODERN_RE = re.compile(r"^(?:arXiv:)?(\d{4}\.\d{4,5}(?:v\d+)?)$", re.IGNORECASE)
_ARXIV_OLD_RE = re.compile(
    r"^(?:arXiv:)?([a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?)$", re.IGNORECASE
)
_ARXIV_URL_RE = re.compile(
    r"^https?://(?:export\.)?arxiv\.org/(?:abs|pdf)/([^?#\s]+?)(?:\.pdf)?$",
    re.IGNORECASE,
)


def classify_target(target: str, *, kind: str | None = None) -> ClassifiedTarget:
    """Classify and normalize an input target into DOI, arXiv, or URL."""
    if not isinstance(target, str) or not target.strip():
        raise ValueError("Target must be a non-empty string")

    raw = target.strip()
    prefix_kind: str | None = None

    if ":" in raw:
        head, tail = raw.split(":", 1)
        if head in KNOWN_SOURCE_KINDS and tail:
            prefix_kind = head
            raw = tail.strip()

    effective_kind = kind or prefix_kind

    # Check DOI first
    m_doi = _DOI_RE.match(raw)
    if m_doi:
        bare_doi = m_doi.group(1).rstrip(".,;").lower()
        return ClassifiedTarget(
            kind=effective_kind or "paper",
            identifier=bare_doi,
            identifier_type="doi",
            raw_id=bare_doi,
        )

    # Check arXiv
    m_arx_url = _ARXIV_URL_RE.match(raw)
    if m_arx_url:
        bare_id = m_arx_url.group(1)
        return ClassifiedTarget(
            kind=effective_kind or "preprint",
            identifier=f"arXiv:{bare_id}",
            identifier_type="arxiv",
            raw_id=bare_id,
        )

    m_arx_mod = _ARXIV_MODERN_RE.match(raw)
    if m_arx_mod:
        bare_id = m_arx_mod.group(1)
        return ClassifiedTarget(
            kind=effective_kind or "preprint",
            identifier=f"arXiv:{bare_id}",
            identifier_type="arxiv",
            raw_id=bare_id,
        )

    m_arx_old = _ARXIV_OLD_RE.match(raw)
    if m_arx_old:
        bare_id = m_arx_old.group(1)
        return ClassifiedTarget(
            kind=effective_kind or "preprint",
            identifier=f"arXiv:{bare_id}",
            identifier_type="arxiv",
            raw_id=bare_id,
        )

    # Check Web URL
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        # Strip URL fragment
        cleaned_url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
        )
        return ClassifiedTarget(
            kind=effective_kind or "web",
            identifier=cleaned_url,
            identifier_type="url",
            raw_id=cleaned_url,
        )

    raise ValueError(f"Unrecognized or unsupported target format: {target!r}")


def _clean_space(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _normalize_claim_text(text: str) -> str:
    """Normalize text for claim matching: collapse whitespace, casefold, drop middle dots.

    Preserves signs such as '-' and '+' so '-10' does not match '10'.
    """
    return (
        _clean_space(text)
        .casefold()
        .replace("·", "")
        .replace("・", "")
    )


def _claim_in_content(norm_claim: str, norm_content: str) -> bool:
    """Return True if normalized claim matches normalized content on token boundaries."""
    if not norm_claim or not norm_content:
        return False
    pattern = re.escape(norm_claim)
    first_char = norm_claim[0]
    last_char = norm_claim[-1]
    if first_char.isdigit():
        pattern = r"(?<![\w-])(?<!\d\.)" + pattern
    elif first_char.isalnum():
        pattern = r"(?<![\w-])" + pattern
    elif first_char in ("-", "+"):
        pattern = r"(?<!\w)" + pattern
    if last_char.isdigit():
        pattern = pattern + r"(?!\w)(?!\.\d)"
    elif last_char.isalnum():
        pattern = pattern + r"(?!\w)"
    return re.search(pattern, norm_content) is not None


def _evaluate_checks(
    meta: SourceMetadata,
    *,
    expect_title: str | None = None,
    expect_author: str | None = None,
    expect_year: int | None = None,
    check_claim: list[str] | None = None,
    all_years: set[int] | None = None,
    text_to_check: str | None = None,
) -> tuple[VerificationChecks, str, bool]:
    years = set(all_years or ())
    if meta.year is not None:
        years.add(meta.year)

    # Title check
    title_match: bool | None = None
    if expect_title:
        exp_clean = _clean_space(expect_title).casefold()
        tokens_expect = set(re.findall(r"\w+", exp_clean))
        tokens_got = set(re.findall(r"\w+", (meta.title or "").casefold()))
        for alt in meta.alternate_titles:
            tokens_got |= set(re.findall(r"\w+", alt.casefold()))

        if not tokens_expect:
            title_match = True
        else:
            overlap = len(tokens_expect & tokens_got) / len(tokens_expect)
            title_match = (
                exp_clean in (meta.title or "").casefold()
                or any(exp_clean in alt.casefold() for alt in meta.alternate_titles)
                or overlap >= 0.8
            )

    # Author check
    author_match: bool | None = None
    if expect_author:
        exp_author = _clean_space(expect_author).casefold()
        author_match = any(exp_author in a.casefold() for a in meta.authors)

    # Year check
    year_match: bool | None = None
    if expect_year is not None:
        year_match = expect_year in years

    # Claim checks
    claims_list = list(check_claim or [])
    claims_checked = bool(claims_list)
    claim_matches: dict[str, bool] = {}
    content = text_to_check or meta.abstract or ""
    content_available: bool | None = bool(content.strip()) if claims_checked else None
    norm_content = _normalize_claim_text(content)
    for claim in claims_list:
        norm_claim = _normalize_claim_text(claim)
        claim_matches[claim] = _claim_in_content(norm_claim, norm_content)

    checks = VerificationChecks(
        title_match=title_match,
        author_match=author_match,
        year_match=year_match,
        claim_matches=claim_matches,
        claims_checked=claims_checked,
        content_available=content_available,
    )

    if meta.is_retracted:
        return checks, "mismatch", False
    if title_match is False or author_match is False or year_match is False:
        return checks, "mismatch", False
    if any(v is False for v in claim_matches.values()):
        return checks, "mismatch", False

    return checks, "verified", True
