"""Unit tests for precision-preserving time-axis parsing and comparison (U1)."""
from __future__ import annotations

import unittest
from datetime import date, datetime, timezone

from okf_kb_agent.wiki.time_axis import (
    compare_event_time,
    extract_recorded_at,
    match_event_as_of,
    match_event_range,
    normalize_recorded_at,
    parse_event_time,
)


class TimeAxisParsingTests(unittest.TestCase):
    def test_four_precisions_without_padding(self) -> None:
        y = parse_event_time("2022")
        self.assertIsNotNone(y)
        self.assertEqual(y.raw, "2022")
        self.assertEqual(y.precision, "year")
        self.assertEqual((y.year, y.month, y.day, y.dt_utc), (2022, None, None, None))

        m = parse_event_time("2022-05")
        self.assertEqual(m.raw, "2022-05")
        self.assertEqual(m.precision, "month")
        self.assertEqual((m.year, m.month, m.day), (2022, 5, None))

        d = parse_event_time("2022-05-14")
        self.assertEqual(d.raw, "2022-05-14")
        self.assertEqual(d.precision, "day")
        self.assertEqual((d.year, d.month, d.day), (2022, 5, 14))

        dt = parse_event_time("2022-05-14T09:30:00+09:00")
        self.assertEqual(dt.raw, "2022-05-14T09:30:00+09:00")
        self.assertEqual(dt.precision, "datetime")
        self.assertEqual(
            dt.dt_utc, datetime(2022, 5, 14, 0, 30, 0, tzinfo=timezone.utc)
        )

    def test_none_and_unquoted_int_year(self) -> None:
        self.assertIsNone(parse_event_time(None))
        y = parse_event_time(2025)
        self.assertIsNotNone(y)
        self.assertEqual(y.raw, "2025")
        self.assertEqual(y.precision, "year")

    def test_comparison_matrix_coarse_and_exact(self) -> None:
        cases = [
            ("2025", "2025-06-15", "coarse_overlap"),
            ("2025", "2025", "exact_match"),
            ("2025-06-15", "2025", "exact_match"),
            ("2024", "2025-06-15", "before"),
            ("2026", "2025-06-15", "after"),
            ("2025-06", "2025-06-15", "coarse_overlap"),
            ("2025-05", "2025-06-15", "before"),
            ("2025-07", "2025-06-15", "after"),
            ("2025-06-15", "2025-06-15T12:00:00Z", "coarse_overlap"),
            ("2025-06-15T10:00:00Z", "2025-06-15T12:00:00Z", "before"),
            ("2025-06-15T14:00:00Z", "2025-06-15T12:00:00Z", "after"),
            (None, "2025-06-15", "unknown"),
            ("2025", None, "unknown"),
        ]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertEqual(compare_event_time(a, b), expected)

    def test_match_event_as_of_defaults_and_flags(self) -> None:
        self.assertEqual(
            match_event_as_of("2025", "2025-06-15"), (True, "coarse_overlap")
        )
        self.assertEqual(
            match_event_as_of("2025", "2025-06-15", strict_precision=True),
            (False, "coarse_overlap"),
        )
        self.assertEqual(
            match_event_as_of(None, "2025-06-15"), (True, "unknown")
        )
        self.assertEqual(
            match_event_as_of(None, "2025-06-15", exclude_unknown=True),
            (False, "unknown"),
        )
        self.assertEqual(
            match_event_as_of("2024", "2025-06-15"), (True, "before")
        )
        self.assertEqual(
            match_event_as_of("2026", "2025-06-15"), (False, "after")
        )

    def test_match_event_range(self) -> None:
        self.assertEqual(
            match_event_range("2024-05", event_from="2024-01-01", event_to="2024-12-31"),
            (True, "exact_match"),
        )
        self.assertEqual(
            match_event_range("2024", event_from="2024-06-01", event_to="2025-01-01"),
            (True, "coarse_overlap"),
        )
        self.assertEqual(
            match_event_range(
                "2024",
                event_from="2024-06-01",
                event_to="2025-01-01",
                strict_precision=True,
            ),
            (False, "coarse_overlap"),
        )
        self.assertEqual(
            match_event_range("2022", event_from="2024-01-01", event_to="2025-01-01"),
            (False, "before"),
        )
        self.assertEqual(
            match_event_range("2026", event_from="2024-01-01", event_to="2025-01-01"),
            (False, "after"),
        )

    def test_recorded_at_normalization_and_priority(self) -> None:
        self.assertEqual(
            normalize_recorded_at("2025-06-01", end_of_day=True),
            "2025-06-01T23:59:59.999999Z",
        )
        self.assertEqual(
            normalize_recorded_at("2025-06-01", end_of_day=False),
            "2025-06-01T00:00:00.000000Z",
        )
        self.assertEqual(
            normalize_recorded_at(date(2025, 6, 1), end_of_day=True),
            "2025-06-01T23:59:59.999999Z",
        )
        # Priority: verified[-1].at > generated.at > timestamp > verified_at > x-okfkb-verified-at > mtime
        meta = {
            "verified": [
                {"by": "a", "at": "2026-01-01"},
                {"by": "b", "at": "2026-02-02T10:00:00+09:00"},
            ],
            "generated": {"by": "g", "at": "2025-01-01"},
            "timestamp": "2024-01-01",
            "verified_at": "2023-01-01",
            "x-okfkb-verified-at": "2022-01-01",
        }
        self.assertEqual(
            extract_recorded_at(meta), "2026-02-02T01:00:00.000000Z"
        )
        self.assertEqual(
            extract_recorded_at({"generated": {"by": "g", "at": "2025-03-10"}}),
            "2025-03-10T00:00:00.000000Z",
        )
        self.assertEqual(
            extract_recorded_at({"x-okfkb-verified-at": "2022-04-05"}),
            "2022-04-05T00:00:00.000000Z",
        )


if __name__ == "__main__":
    unittest.main()
