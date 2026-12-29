"""Unauthenticated EPO European Publication Server (EPS) REST client and parsers."""
from __future__ import annotations

import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from . import __version__
from ._common import RateLimiter, _atomic_write, _safe_name
from ._epo_parsers import EpoApiError, EpoOfflineError, _clean_space, _local_name

EPS_ROOT = "https://data.epo.org/publication-server/rest/v1.2"
DEFAULT_EPS_SLEEP_S = 0.5
DEFAULT_EPS_CACHE = Path.cwd() / "data" / "external" / "eps_raw"
DEFAULT_USER_AGENT = (
    f"okf-kb-agent/{__version__} (research; non-commercial; "
    "EPO OPS free plan; cache-first)"
)


def _default_transport(request: urllib.request.Request, timeout: float):
    """urllib transport with an explicit keyword timeout argument."""
    return urllib.request.urlopen(request, timeout=timeout)


__all__ = [
    "DEFAULT_EPS_CACHE",
    "DEFAULT_EPS_SLEEP_S",
    "EPS_ROOT",
    "EpsClient",
    "normalize_docdb",
    "parse_eps_claims",
    "parse_eps_document",
]


_PUBLICATION_RE = re.compile(
    r"^\s*([A-Za-z]{2})[\s.\-/]*([0-9][0-9A-Za-z]*?)[\s.\-/]*([A-Za-z][0-9]?)?\s*$"
)


def normalize_docdb(publication: str, kind: str | None = None) -> str:
    """Normalise ``EP9999999B1`` / ``EP.9999999.B1`` to ``EP.9999999.B1``.

    A kind supplied explicitly overrides any kind embedded in ``publication``.
    """
    raw = str(publication).strip()
    explicit_kind = kind
    match = _PUBLICATION_RE.match(raw)
    if match:
        country, number, embedded = match.groups()
    else:
        m2 = re.match(r"^\s*([A-Za-z]{2})[\s.\-/]*(.+?)\s*$", raw)
        if not m2:
            raise ValueError(f"cannot parse publication number: {publication!r}")
        country = m2.group(1)
        rest = m2.group(2)
        m3 = re.match(r"^(.*?)[\s.\-/]*([A-Za-z][0-9]?)$", rest)
        if m3 and re.search(r"\d", m3.group(1)):
            number, embedded = m3.group(1), m3.group(2)
        else:
            number, embedded = rest, None
    kind = explicit_kind or embedded
    if explicit_kind and match:
        # Remove a trailing kind from the number when the caller passed both.
        if embedded and number.upper().endswith(embedded.upper()):
            number = number[: -len(embedded)]
    country = country.upper()
    number = re.sub(r"[\s.\-/]+", "", number)
    if not number:
        raise ValueError(f"cannot parse publication number: {publication!r}")
    return f"{country}.{number}.{kind.upper()}" if kind else f"{country}.{number}"


def parse_eps_claims(xml_text: str) -> list[str]:
    """Extract claim texts from an EP publication-server XML document."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise EpoApiError(f"EPS returned invalid XML: {exc}") from exc
    claims: list[str] = []
    for element in root.iter():
        if _local_name(element.tag) == "claim":
            text = _clean_space("".join(element.itertext()))
            if text:
                claims.append(text)
    if not claims:
        for element in root.iter():
            if _local_name(element.tag) == "claim-text":
                text = _clean_space("".join(element.itertext()))
                if text:
                    claims.append(text)
    return list(dict.fromkeys(claims))


def parse_eps_document(xml_text: str) -> dict[str, Any]:
    """Return document attributes and claims from an EPS XML document."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise EpoApiError(f"EPS returned invalid XML: {exc}") from exc
    attrib = {_local_name(k): v for k, v in root.attrib.items()}
    return {
        "publication_number": "".join(
            x for x in (attrib.get("country"), attrib.get("doc-number"),
                        attrib.get("kind")) if x),
        "date_publ": attrib.get("date-publ"),
        "status": attrib.get("status"),
        "lang": attrib.get("lang"),
        "claims": parse_eps_claims(xml_text),
    }


class EpsClient:
    """Unauthenticated client for the EPO European Publication Server."""

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        timeout: float = 90.0,
        sleep_s: float = DEFAULT_EPS_SLEEP_S,
        offline: bool = False,
        transports: Callable[[urllib.request.Request, float], Any] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        user_agent: str | None = None,
    ):
        if user_agent is None:
            user_agent = os.environ.get("EPO_OPS_USER_AGENT") or DEFAULT_USER_AGENT
        self.cache_dir = Path(cache_dir or DEFAULT_EPS_CACHE)
        self.timeout = float(timeout)
        self.offline = bool(offline)
        self._transport = transports or _default_transport
        self._limiter = RateLimiter(sleep_s, clock=time.monotonic, sleeper=sleeper)
        self.user_agent = user_agent

    @staticmethod
    def document_url(publication: str, kind: str | None = None,
                     doc_format: str = "document.xml") -> str:
        docdb = normalize_docdb(publication, kind=kind)
        parts = docdb.split(".")
        country, number = parts[0], parts[1]
        kind = parts[2] if len(parts) > 2 else None
        if not kind:
            raise ValueError("EPS requires a kind code, e.g. EP9999999B1")
        return f"{EPS_ROOT}/patents/{country}{number}NW{kind}/{doc_format}"

    def document(self, publication: str, *, kind: str | None = None,
                 doc_format: str = "document.xml", refresh: bool = False,
                 cache: bool = True) -> str:
        """Fetch an official EP document (default: XML)."""
        url = self.document_url(publication, kind=kind, doc_format=doc_format)
        docdb = normalize_docdb(publication, kind=kind)
        suffix = "xml" if doc_format.endswith(".xml") else _safe_name(doc_format)
        path = self.cache_dir / f"{docdb.replace('.', '_')}.{suffix}"
        if cache and not refresh and path.exists():
            return path.read_text(encoding="utf-8", errors="replace")
        if self.offline:
            raise EpoOfflineError(f"no cached EPS document for {docdb}")
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent,
                                                   "Accept": "application/xml"})
        self._limiter.wait()
        try:
            with self._transport(req, self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            with closing(exc):
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                raise EpoApiError(
                    f"EPS HTTP {exc.code} for {docdb}", status=exc.code,
                    url=url, body=detail) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EpoApiError(f"EPS request failed for {docdb}: {exc}", url=url) from exc
        if cache:
            _atomic_write(path, body)
        return body

    def exists(self, publication: str, *, kind: str | None = None) -> bool:
        try:
            self.document(publication, kind=kind)
        except EpoApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def claims(self, publication: str, *, kind: str | None = None,
               refresh: bool = False) -> list[str]:
        return parse_eps_claims(self.document(publication, kind=kind,
                                              refresh=refresh))

    def info(self, publication: str, *, kind: str | None = None,
             refresh: bool = False) -> dict[str, Any]:
        return parse_eps_document(self.document(publication, kind=kind,
                                                refresh=refresh))


