"""HTML, PDF, Markdown, and registry API payload parsers for source verification."""
from __future__ import annotations

import html
import io
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import date
from html.parser import HTMLParser
from typing import Any

from ._verify_types import SourceMetadata, _clean_space

__all__ = [
    "parse_arxiv_atom",
    "parse_crossref_work",
    "parse_csl_json",
    "parse_jalc_work",
]


class _HtmlSnapshotParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_title = False
        self._in_time = False
        self._ignore_depth = 0
        self.title_candidates: list[str] = []
        self.publisher_candidates: dict[str, str] = {}
        self.date_candidates: dict[str, str] = {}
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._ignore_depth += 1
            return
        if t == "title":
            self._in_title = True
            return
        if t == "time":
            self._in_time = True
            attr_dict = {k.lower(): (v or "") for k, v in attrs}
            if "datetime" in attr_dict and attr_dict["datetime"].strip():
                self.date_candidates.setdefault("time_datetime", attr_dict["datetime"].strip())
            return

        if t == "meta":
            attr_dict = {k.lower(): (v or "") for k, v in attrs}
            name = (attr_dict.get("name") or attr_dict.get("property") or "").lower()
            content = attr_dict.get("content", "").strip()
            if not content:
                return

            # Title
            if name == "citation_title":
                self.title_candidates.insert(0, content)
            elif name in ("dc.title", "dcterms.title"):
                self.title_candidates.append(content)
            elif name == "og:title":
                self.title_candidates.append(content)

            # Publisher
            if name == "citation_publisher":
                self.publisher_candidates.setdefault("citation_publisher", content)
            elif name in (
                "citation_technical_report_institution",
                "citation_dissertation_institution",
            ):
                self.publisher_candidates.setdefault("citation_institution", content)
            elif name in ("dc.publisher", "dcterms.publisher"):
                self.publisher_candidates.setdefault("dc_publisher", content)
            elif name == "og:site_name":
                self.publisher_candidates.setdefault("og_site_name", content)

            # Date
            if name in ("citation_publication_date", "citation_date"):
                self.date_candidates.setdefault("citation_date", content)
            elif name == "article:published_time":
                self.date_candidates.setdefault("article_published_time", content)
            elif name in ("dc.date", "dcterms.issued"):
                self.date_candidates.setdefault("dc_date", content)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript") and self._ignore_depth > 0:
            self._ignore_depth -= 1
        elif t == "title":
            self._in_title = False
        elif t == "time":
            self._in_time = False

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        cleaned = data.strip()
        if self._in_title and cleaned:
            self.title_candidates.append(cleaned)
        if cleaned:
            self.text_parts.append(cleaned)

    def get_title(self) -> str | None:
        return self.title_candidates[0] if self.title_candidates else None

    def get_publisher(self) -> str | None:
        for k in (
            "citation_publisher",
            "citation_institution",
            "dc_publisher",
            "og_site_name",
        ):
            if k in self.publisher_candidates:
                return self.publisher_candidates[k]
        return None

    def get_date(self) -> tuple[str | None, int | None]:
        raw_date: str | None = None
        for k in (
            "citation_date",
            "article_published_time",
            "dc_date",
            "time_datetime",
        ):
            if k in self.date_candidates:
                raw_date = self.date_candidates[k]
                break

        if not raw_date:
            return None, None

        # Look for full date YYYY-MM-DD
        m_full = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw_date)
        if m_full:
            y, m, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
            cand = f"{y:04d}-{m:02d}-{d:02d}"
            try:
                date.fromisoformat(cand)
                return cand, y
            except ValueError:
                pass

        # Look for year only
        m_year = re.search(r"(\d{4})", raw_date)
        if m_year:
            return None, int(m_year.group(1))

        return None, None

    def get_visible_text(self) -> str:
        return _clean_space(" ".join(self.text_parts))


class _ArxivAbsParser(HTMLParser):
    """Extract citation_* meta tags from an arXiv /abs/<id> HTML page."""

    def __init__(self) -> None:
        super().__init__()
        self.title: str | None = None
        self.authors: list[str] = []
        self.dates: list[str] = []
        self.abstract: str | None = None
        self.dois: list[str] = []
        self.abs_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        name = (attr_dict.get("name") or attr_dict.get("property") or "").lower()
        content = _clean_space(attr_dict.get("content", ""))
        if not content:
            return
        if name == "citation_title" and self.title is None:
            self.title = content
        elif name == "citation_author":
            self.authors.append(content)
        elif name in ("citation_date", "citation_publication_date"):
            self.dates.append(content)
        elif name == "citation_abstract" and self.abstract is None:
            self.abstract = content
        elif name == "citation_doi":
            self.dois.append(content)
        elif name == "citation_abstract_html_url" and self.abs_url is None:
            self.abs_url = content


def _normalize_arxiv_author(raw: str) -> str:
    """Normalize 'Last, First' from citation_author into 'First Last'."""
    cleaned = _clean_space(raw)
    if "," not in cleaned:
        return cleaned
    last, first = cleaned.split(",", 1)
    last = _clean_space(last)
    first = _clean_space(first)
    if first and last:
        return f"{first} {last}"
    return cleaned


def _normalize_date_str(raw: str) -> tuple[str | None, int | None]:
    """Normalize YYYY/MM/DD or YYYY-MM-DD into (ISO date, year)."""
    m_full = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    if m_full:
        y, m, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        cand = f"{y:04d}-{m:02d}-{d:02d}"
        try:
            date.fromisoformat(cand)
            return cand, y
        except ValueError:
            pass
    m_year = re.search(r"(\d{4})", raw)
    if m_year:
        return None, int(m_year.group(1))
    return None, None


def _parse_arxiv_abs_html(
    html_text: str, *, default_url: str | None = None
) -> tuple[SourceMetadata, str | None, set[int], bool]:
    """Parse arXiv /abs/<id> HTML into (metadata, issued_date, all_years, found).

    Requires a non-empty ``citation_title`` meta tag; otherwise returns found=False
    so bot-challenge or layout-changed 200 pages fall through instead of verifying.
    """
    parser = _ArxivAbsParser()
    parser.feed(html_text)
    parser.close()

    if not parser.title:
        return SourceMetadata(), None, set(), False

    authors = [_normalize_arxiv_author(a) for a in parser.authors]
    authors = [a for a in authors if a]

    issued_date: str | None = None
    year: int | None = None
    all_years: set[int] = set()
    for raw_date in parser.dates:
        cand_date, cand_year = _normalize_date_str(raw_date)
        if cand_year is not None:
            all_years.add(cand_year)
            if year is None:
                year = cand_year
        if cand_date is not None and issued_date is None:
            issued_date = cand_date

    published_doi: str | None = None
    for raw_doi in parser.dois:
        doi_clean = re.sub(r"^https?://doi\.org/", "", raw_doi, flags=re.IGNORECASE).strip()
        if doi_clean and not doi_clean.lower().startswith("10.48550/arxiv."):
            published_doi = doi_clean
            break

    meta = SourceMetadata(
        title=parser.title,
        authors=authors,
        publisher="arXiv",
        year=year,
        url=parser.abs_url or default_url,
        abstract_available=bool(parser.abstract),
        abstract=parser.abstract,
        abstract_source="arxiv-abs" if parser.abstract else None,
        published_doi=published_doi,
    )
    return meta, issued_date, all_years, True


def _strip_jats_xml(raw: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = html.unescape(cleaned)
    return _clean_space(cleaned)


def _reconstruct_openalex_abstract(inverted_index: Any) -> str | None:
    """Reconstruct plaintext abstract from OpenAlex abstract_inverted_index."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return None
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted_index.items():
        if not isinstance(word, str) or not isinstance(idxs, list):
            continue
        for idx in idxs:
            if isinstance(idx, int):
                positions.append((idx, word))
    if not positions:
        return None
    positions.sort(key=lambda item: item[0])
    text = " ".join(word for _, word in positions)
    cleaned = _clean_space(text)
    return cleaned if cleaned else None


def _parse_date_parts(date_obj: Any) -> tuple[str | None, int | None]:
    if not isinstance(date_obj, dict):
        return None, None
    dps = date_obj.get("date-parts")
    if not isinstance(dps, list) or not dps or not isinstance(dps[0], list):
        return None, None
    parts = dps[0]
    year: int | None = None
    issued: str | None = None
    if len(parts) >= 1:
        try:
            year = int(parts[0])
        except (ValueError, TypeError):
            year = None
    if len(parts) >= 3 and year is not None:
        try:
            m = int(parts[1])
            d = int(parts[2])
            candidate = f"{year:04d}-{m:02d}-{d:02d}"
            date.fromisoformat(candidate)
            issued = candidate
        except (ValueError, TypeError):
            issued = None
    return issued, year


def _parse_openalex_work(
    payload: dict[str, Any], *, bare_id: str
) -> tuple[SourceMetadata, str | None, set[int], bool]:
    """Parse an OpenAlex work JSON object into (metadata, issued_date, all_years, found)."""
    if not isinstance(payload, dict):
        return SourceMetadata(), None, set(), False

    raw_title = payload.get("title") or payload.get("display_name")
    title = _clean_space(str(raw_title)) if raw_title else ""
    if not title:
        return SourceMetadata(), None, set(), False

    authors: list[str] = []
    authorships = payload.get("authorships")
    if isinstance(authorships, list):
        for auth in authorships:
            if not isinstance(auth, dict):
                continue
            author_obj = auth.get("author")
            if isinstance(author_obj, dict):
                name = author_obj.get("display_name")
                if name:
                    cleaned_name = _clean_space(str(name))
                    if cleaned_name:
                        authors.append(cleaned_name)

    issued_date: str | None = None
    year: int | None = None
    all_years: set[int] = set()
    pub_date = payload.get("publication_date")
    if isinstance(pub_date, str) and pub_date.strip():
        cand_date, cand_year = _normalize_date_str(pub_date.strip())
        if cand_date:
            issued_date = cand_date
        if cand_year is not None:
            year = cand_year
            all_years.add(cand_year)
    if year is None:
        pub_year = payload.get("publication_year")
        if isinstance(pub_year, int):
            year = pub_year
            all_years.add(pub_year)

    abstract = _reconstruct_openalex_abstract(payload.get("abstract_inverted_index"))

    published_doi: str | None = None
    raw_doi = payload.get("doi")
    if not raw_doi and isinstance(payload.get("ids"), dict):
        raw_doi = payload["ids"].get("doi")
    if isinstance(raw_doi, str) and raw_doi.strip():
        doi_clean = re.sub(
            r"^https?://doi\.org/", "", raw_doi.strip(), flags=re.IGNORECASE
        ).strip()
        if doi_clean and not doi_clean.lower().startswith("10.48550/arxiv."):
            published_doi = doi_clean

    work_url = payload.get("id")
    meta = SourceMetadata(
        title=title,
        authors=authors,
        publisher="arXiv",
        year=year,
        url=str(work_url) if work_url else f"https://arxiv.org/abs/{bare_id}",
        abstract_available=bool(abstract),
        abstract=abstract,
        abstract_source="openalex" if abstract else None,
        published_doi=published_doi,
    )
    return meta, issued_date, all_years, True


def parse_crossref_work(
    payload: dict[str, Any],
) -> tuple[SourceMetadata, str | None, set[int]]:
    """Parse a Crossref Works API JSON payload."""
    message = payload.get("message", payload)
    titles = message.get("title", [])
    title = _clean_space(titles[0]) if titles else ""

    authors: list[str] = []
    for a in message.get("author", []):
        given = a.get("given", "").strip()
        family = a.get("family", "").strip()
        name = a.get("name", "").strip()
        if given and family:
            authors.append(f"{given} {family}")
        elif family:
            authors.append(family)
        elif name:
            authors.append(name)

    publisher = message.get("publisher")
    ct = message.get("container-title", [])
    container_title = ct[0] if ct else None
    work_type = message.get("type")

    # Date resolution
    all_years: set[int] = set()
    issued_date: str | None = None
    primary_year: int | None = None

    for key in ("published-print", "published-online", "issued"):
        iss, y = _parse_date_parts(message.get(key))
        if y is not None:
            all_years.add(y)
            if primary_year is None:
                primary_year = y
        if iss is not None and issued_date is None:
            issued_date = iss

    # Abstract
    raw_abstract = message.get("abstract")
    abstract: str | None = None
    if raw_abstract:
        abstract = _strip_jats_xml(raw_abstract)

    # Retraction
    update_to = message.get("update-to", [])
    is_retracted = any(
        isinstance(u, dict) and u.get("type") == "retraction" for u in update_to
    )
    if title.lower().startswith("retraction:") or title.lower().startswith("retracted:"):
        is_retracted = True

    meta = SourceMetadata(
        title=title or None,
        authors=authors,
        publisher=publisher,
        year=primary_year,
        container_title=container_title,
        work_type=work_type,
        is_retracted=is_retracted,
        url=message.get("URL"),
        abstract_available=bool(abstract),
        abstract=abstract,
    )
    return meta, issued_date, all_years


def parse_jalc_work(
    payload: dict[str, Any],
) -> tuple[SourceMetadata, str | None, set[int]]:
    """Parse a JaLC REST API JSON payload."""
    data = payload.get("data", payload)
    title_list = data.get("title_list", [])
    titles: list[str] = []
    for t in title_list:
        if isinstance(t, dict) and t.get("title"):
            titles.append(t["title"].strip())

    primary_title = titles[0] if titles else ""
    alt_titles = titles[1:] if len(titles) > 1 else []

    authors: list[str] = []
    for c in data.get("creator_list", []):
        if isinstance(c, dict):
            name = c.get("creator") or c.get("name")
            if name:
                authors.append(name.strip())

    publishers: list[str] = []
    for p in data.get("publisher_list", []):
        if isinstance(p, dict):
            pname = p.get("publisher") or p.get("name")
            if pname:
                publishers.append(pname.strip())
    publisher = publishers[0] if publishers else None

    pub_date = data.get("publication_date", {})
    all_years: set[int] = set()
    issued_date: str | None = None
    year: int | None = None
    if isinstance(pub_date, dict):
        y = pub_date.get("year")
        m = pub_date.get("month")
        d = pub_date.get("day")
        if y:
            try:
                year = int(y)
                all_years.add(year)
            except (ValueError, TypeError):
                pass
        if y and m and d and year is not None:
            try:
                cand = f"{year:04d}-{int(m):02d}-{int(d):02d}"
                date.fromisoformat(cand)
                issued_date = cand
            except (ValueError, TypeError):
                pass

    meta = SourceMetadata(
        title=primary_title or None,
        alternate_titles=alt_titles,
        authors=authors,
        publisher=publisher,
        year=year,
        url=data.get("url"),
    )
    return meta, issued_date, all_years


def parse_csl_json(
    payload: dict[str, Any],
) -> tuple[SourceMetadata, str | None, set[int]]:
    """Parse a CSL-JSON work payload."""
    title = payload.get("title", "")
    if isinstance(title, list) and title:
        title = title[0]
    title = _clean_space(str(title)) if title else ""

    authors: list[str] = []
    for a in payload.get("author", []):
        if isinstance(a, dict):
            given = a.get("given", "").strip()
            family = a.get("family", "").strip()
            literal = a.get("literal", "").strip()
            if given and family:
                authors.append(f"{given} {family}")
            elif family:
                authors.append(family)
            elif literal:
                authors.append(literal)

    publisher = payload.get("publisher")
    ct = payload.get("container-title")
    container_title = str(ct) if ct else None

    issued_date, year = _parse_date_parts(payload.get("issued"))
    all_years: set[int] = {year} if year is not None else set()

    raw_abstract = payload.get("abstract")
    abstract = _strip_jats_xml(str(raw_abstract)) if raw_abstract else None

    meta = SourceMetadata(
        title=title or None,
        authors=authors,
        publisher=publisher,
        year=year,
        container_title=container_title,
        url=payload.get("URL"),
        abstract_available=bool(abstract),
        abstract=abstract,
    )
    return meta, issued_date, all_years


def parse_arxiv_atom(
    xml_text: str,
) -> tuple[SourceMetadata, str | None, set[int], bool]:
    """Parse an arXiv Atom API XML entry."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return SourceMetadata(), None, set(), False

    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "arxiv": "http://arxiv.org/schemas/atom",
    }
    entry = root.find("atom:entry", ns)
    if entry is None:
        return SourceMetadata(), None, set(), False

    id_elem = entry.find("atom:id", ns)
    id_text = _clean_space(id_elem.text) if id_elem is not None and id_elem.text else ""
    if "/api/errors" in id_text:
        return SourceMetadata(), None, set(), False

    title_elem = entry.find("atom:title", ns)
    title_text = _clean_space(title_elem.text) if title_elem is not None and title_elem.text else ""
    if not title_text or title_text.lower() == "error":
        return SourceMetadata(), None, set(), False

    authors: list[str] = []
    for author_elem in entry.findall("atom:author", ns):
        name_elem = author_elem.find("atom:name", ns)
        if name_elem is not None and name_elem.text:
            authors.append(_clean_space(name_elem.text))

    pub_elem = entry.find("atom:published", ns)
    pub_text = pub_elem.text.strip() if pub_elem is not None and pub_elem.text else ""
    issued_date: str | None = None
    year: int | None = None
    all_years: set[int] = set()
    if pub_text:
        cand = pub_text[:10]
        try:
            date.fromisoformat(cand)
            issued_date = cand
            year = int(cand[:4])
            all_years.add(year)
        except ValueError:
            pass

    sum_elem = entry.find("atom:summary", ns)
    abstract = _clean_space(sum_elem.text) if sum_elem is not None and sum_elem.text else None

    doi_elem = entry.find("arxiv:doi", ns)
    published_doi = doi_elem.text.strip() if doi_elem is not None and doi_elem.text else None

    meta = SourceMetadata(
        title=title_text or None,
        authors=authors,
        publisher="arXiv",
        year=year,
        url=id_text or None,
        abstract_available=bool(abstract),
        abstract=abstract,
        published_doi=published_doi,
    )
    return meta, issued_date, all_years, True


def _run_pdftotext(data: bytes) -> str | None:
    """Attempt extracting text via pdftotext CLI (poppler), returning cleaned text or None."""
    if not shutil.which("pdftotext"):
        return None
    try:
        proc = subprocess.run(
            ["pdftotext", "-", "-"],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0:
            text = proc.stdout.decode("utf-8", errors="replace")
            cleaned = _clean_space(text)
            return cleaned if cleaned else None
    except Exception:
        return None
    return None


def _extract_pdf_text(data: bytes) -> tuple[str, bool, str]:
    """Extract text from PDF using pypdf if available, falling back to pdftotext CLI and ascii."""
    try:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages:
            t = page.extract_text()
            if t:
                parts.append(t)
        pypdf_text = _clean_space(" ".join(parts))
        if pypdf_text:
            return pypdf_text, True, "pypdf"
        # pypdf yielded empty or near-empty text: try pdftotext fallback
        poppler_text = _run_pdftotext(data)
        if poppler_text:
            return poppler_text, True, "pdftotext"
        return "", True, "pypdf"
    except ImportError:
        # Fallback: extract ASCII-like strings from binary
        ascii_text = re.findall(rb"[A-Za-z0-9 .,:;!?/\-]{4,}", data)
        text_str = " ".join(b.decode("ascii", errors="ignore") for b in ascii_text)
        return _clean_space(text_str), False, "ascii_fallback"
    except Exception:
        poppler_text = _run_pdftotext(data)
        if poppler_text:
            return poppler_text, True, "pdftotext"
        return "", False, "pypdf_error"


def _extract_response_url(resp: Any, default_url: str) -> str:
    if hasattr(resp, "geturl") and callable(resp.geturl):
        try:
            u = resp.geturl()
            if u:
                return str(u)
        except Exception:
            pass
    u = getattr(resp, "url", None)
    if u:
        return str(u)
    return default_url


def _extract_markdown_title(text: str) -> str | None:
    stripped = text.lstrip("\ufeff")
    search_text = stripped
    if stripped.startswith("---\n") or stripped.startswith("---\r\n"):
        lines = stripped.splitlines(keepends=True)
        for i in range(1, len(lines)):
            if lines[i].strip() in ("---", "..."):
                search_text = "".join(lines[i + 1:])
                break
    m = re.search(r"^#\s+(.+?)\s*$", search_text, re.MULTILINE)
    return m.group(1).strip() if m else None
