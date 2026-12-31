"""Deterministic time-axis parsing, precision-preserving comparison, and recorded-at extraction.

Separates event time (when a fact occurred, stored without padding/inference)
from recorded time (when the KB observed or verified the note, normalized to
fixed-width UTC ISO 8601 for exact lexicographical comparison).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from .model import parse_event_at

__all__ = [
    "PRECISION_ORDER",
    "EventTime",
    "compare_event_time",
    "extract_recorded_at",
    "match_event_as_of",
    "match_event_range",
    "normalize_recorded_at",
    "parse_event_time",
]

PRECISION_ORDER: dict[str, int] = {
    "year": 1,
    "month": 2,
    "day": 3,
    "datetime": 4,
}

_DAY_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_ONLY_RE = re.compile(r"^\d{4}-\d{2}$")
_YEAR_ONLY_RE = re.compile(r"^\d{4}$")


@dataclass(frozen=True)
class EventTime:
    """Parsed event timestamp preserving original string and precision."""

    raw: str
    precision: str
    year: int
    month: int | None = None
    day: int | None = None
    dt_utc: datetime | None = None

    @property
    def rank(self) -> int:
        return PRECISION_ORDER[self.precision]


def parse_event_time(val: Any) -> EventTime | None:
    """Parse an ``event_at`` value into :class:`EventTime` without padding.

    Returns ``None`` when ``val`` is ``None``. Raises ``ValueError`` for
    invalid strings or unsupported types.
    """
    if val is None:
        return None
    if isinstance(val, EventTime):
        return val
    norm, precision = parse_event_at(val)
    if precision == "year":
        return EventTime(raw=norm, precision="year", year=int(norm))
    if precision == "month":
        parts = norm.split("-")
        return EventTime(
            raw=norm,
            precision="month",
            year=int(parts[0]),
            month=int(parts[1]),
        )
    if precision == "day":
        parts = norm.split("-")
        return EventTime(
            raw=norm,
            precision="day",
            year=int(parts[0]),
            month=int(parts[1]),
            day=int(parts[2]),
        )
    # datetime (already validated to include timezone)
    dt = datetime.fromisoformat(norm.replace("Z", "+00:00")).astimezone(
        timezone.utc
    )
    return EventTime(
        raw=norm,
        precision="datetime",
        year=dt.year,
        month=dt.month,
        day=dt.day,
        dt_utc=dt,
    )


def _as_event_time(val: EventTime | str | None) -> EventTime | None:
    if val is None:
        return None
    if isinstance(val, EventTime):
        return val
    return parse_event_time(val)


def _trunc_key(et: EventTime, precision: str) -> tuple[Any, ...]:
    if precision == "year":
        return (et.year,)
    if precision == "month":
        return (et.year, et.month or 0)
    if precision == "day":
        return (et.year, et.month or 0, et.day or 0)
    # precision == "datetime"
    assert et.dt_utc is not None
    return (et.dt_utc,)


def compare_event_time(
    a: EventTime | str | None,
    b: EventTime | str | None,
) -> str:
    """Compare event time ``a`` against reference ``b`` without precision loss.

    Truncates both sides to the coarser precision ``min(prec(a), prec(b))``.
    Returns one of: ``'before'``, ``'after'``, ``'exact_match'``,
    ``'coarse_overlap'``, ``'unknown'``.
    """
    ea = _as_event_time(a)
    eb = _as_event_time(b)
    if ea is None or eb is None:
        return "unknown"
    common_rank = min(ea.rank, eb.rank)
    common_prec = (
        ea.precision if ea.rank == common_rank else eb.precision
    )
    ka = _trunc_key(ea, common_prec)
    kb = _trunc_key(eb, common_prec)
    if ka < kb:
        return "before"
    if ka > kb:
        return "after"
    if ea.rank >= eb.rank:
        return "exact_match"
    return "coarse_overlap"


def match_event_as_of(
    event_at: EventTime | str | None,
    as_of: EventTime | str,
    *,
    strict_precision: bool = False,
    exclude_unknown: bool = False,
) -> tuple[bool, str]:
    """Evaluate whether ``event_at`` matches ``--event-as-of as_of``.

    By default (I-3), ``coarse_overlap`` is included and ``unknown`` (NULL)
    event times are retained alongside results so missing times stay visible.
    Returns ``(matched, status)``.
    """
    status = compare_event_time(event_at, as_of)
    if status == "unknown":
        return (not exclude_unknown, "unknown")
    if status in ("before", "exact_match"):
        return (True, status)
    if status == "coarse_overlap":
        return (not strict_precision, "coarse_overlap")
    return (False, "after")


def match_event_range(
    event_at: EventTime | str | None,
    event_from: EventTime | str | None = None,
    event_to: EventTime | str | None = None,
    *,
    strict_precision: bool = False,
    exclude_unknown: bool = False,
) -> tuple[bool, str]:
    """Evaluate whether ``event_at`` falls within ``[event_from, event_to]``."""
    ea = _as_event_time(event_at)
    if ea is None:
        return (not exclude_unknown, "unknown")
    if event_from is None and event_to is None:
        return (True, "exact_match")
    any_coarse = False
    if event_from is not None:
        cmp_from = compare_event_time(ea, event_from)
        if cmp_from == "before":
            return (False, "before")
        if cmp_from == "coarse_overlap":
            if strict_precision:
                return (False, "coarse_overlap")
            any_coarse = True
    if event_to is not None:
        cmp_to = compare_event_time(ea, event_to)
        if cmp_to == "after":
            return (False, "after")
        if cmp_to == "coarse_overlap":
            if strict_precision:
                return (False, "coarse_overlap")
            any_coarse = True
    return (True, "coarse_overlap" if any_coarse else "exact_match")


def _format_utc(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_recorded_at(
    value: Any,
    *,
    end_of_day: bool = False,
) -> str | None:
    """Normalize a recorded-time timestamp to fixed-width UTC ISO 8601.

    When ``end_of_day=True`` and ``value`` is a date-only string (``YYYY-MM-DD``)
    or :class:`datetime.date`, returns ``YYYY-MM-DDT23:59:59.999999Z`` so
    same-day records are included by ``--as-of YYYY-MM-DD``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return _format_utc(dt)
    if isinstance(value, date):
        if end_of_day:
            dt = datetime(
                value.year, value.month, value.day, 23, 59, 59, 999999,
                tzinfo=timezone.utc,
            )
        else:
            dt = datetime(
                value.year, value.month, value.day, 0, 0, 0, 0,
                tzinfo=timezone.utc,
            )
        return _format_utc(dt)
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if _DAY_ONLY_RE.match(cleaned):
        try:
            d = date.fromisoformat(cleaned)
        except ValueError:
            return None
        return normalize_recorded_at(d, end_of_day=end_of_day)
    if _MONTH_ONLY_RE.match(cleaned):
        parts = cleaned.split("-")
        year_num, month_num = int(parts[0]), int(parts[1])
        if not (1 <= month_num <= 12):
            return None
        if end_of_day:
            if month_num == 12:
                last_day = 31
            else:
                from datetime import timedelta

                last_day = (
                    date(year_num, month_num + 1, 1) - timedelta(days=1)
                ).day
            dt = datetime(
                year_num, month_num, last_day, 23, 59, 59, 999999,
                tzinfo=timezone.utc,
            )
        else:
            dt = datetime(year_num, month_num, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
        return _format_utc(dt)
    if _YEAR_ONLY_RE.match(cleaned):
        year_num = int(cleaned)
        if year_num == 0:
            return None
        if end_of_day:
            dt = datetime(
                year_num, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc
            )
        else:
            dt = datetime(year_num, 1, 1, 0, 0, 0, 0, tzinfo=timezone.utc)
        return _format_utc(dt)
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _format_utc(dt)


def extract_recorded_at(
    meta: Mapping[str, Any],
    mtime_ns: int | None = None,
) -> str:
    """Deterministically extract ``recorded_at`` from note metadata.

    Priority: ``verified[-1].at`` -> ``generated.at`` -> ``timestamp`` ->
    ``verified_at`` -> ``x-okfkb-verified-at`` -> file ``mtime_ns``.
    """
    verified = meta.get("verified")
    if isinstance(verified, list) and verified:
        for entry in reversed(verified):
            if isinstance(entry, Mapping):
                ts = normalize_recorded_at(entry.get("at"))
                if ts:
                    return ts
            elif isinstance(entry, str):
                ts = normalize_recorded_at(entry)
                if ts:
                    return ts
    elif isinstance(verified, Mapping):
        ts = normalize_recorded_at(verified.get("at"))
        if ts:
            return ts

    generated = meta.get("generated")
    if isinstance(generated, Mapping):
        ts = normalize_recorded_at(generated.get("at"))
        if ts:
            return ts
    elif isinstance(generated, str):
        ts = normalize_recorded_at(generated)
        if ts:
            return ts

    for key in ("timestamp", "verified_at", "x-okfkb-verified-at"):
        ts = normalize_recorded_at(meta.get(key))
        if ts:
            return ts

    if mtime_ns is not None:
        dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=timezone.utc)
        return _format_utc(dt)

    return "1970-01-01T00:00:00.000000Z"
