from __future__ import annotations

import copy
import sys
import unittest
from datetime import date
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE))

from densify_periods import densify, week_range  # noqa: E402


def period(week_start: str, week_end: str, videos=None) -> dict:
    return {
        "week_start": week_start,
        "week_end": week_end,
        "weekly_metrics": {"video_count": len(videos or [])},
        "videos": videos or [],
        "google_trends": {"value": [1.0] * 7, "value_available": True},
        "target_label": {"bmi": {"value": 99.0, "value_available": True}},
    }


def payload() -> dict:
    return {
        "brands": [
            {
                "brand_id": "a",
                "google_trends_query_metadata": {"query": "A"},
                "periods": [
                    period("2025-01-06", "2025-01-12", videos=[{"video_id": "v1"}]),
                    period("2025-01-27", "2025-02-02"),
                ],
            },
            {"brand_id": "b", "periods": [period("2025-01-13", "2025-01-19")]},
            {"brand_id": "empty", "periods": []},
        ]
    }


class DensifyTests(unittest.TestCase):
    def test_range_defaults_to_global_min_and_max_week(self):
        self.assertEqual(week_range(payload()), (date(2025, 1, 6), date(2025, 1, 27)))

    def test_every_brand_gets_every_monday_week_sorted_and_unique(self):
        dense, stats = densify(payload())
        for brand in dense["brands"]:
            starts = [p["week_start"] for p in brand["periods"]]
            self.assertEqual(starts, ["2025-01-06", "2025-01-13", "2025-01-20", "2025-01-27"])
            for p in brand["periods"]:
                start = date.fromisoformat(p["week_start"])
                end = date.fromisoformat(p["week_end"])
                self.assertEqual(start.weekday(), 0)
                self.assertEqual((end - start).days, 6)
        self.assertEqual(stats["periods_before"], 3)
        self.assertEqual(stats["periods_after"], 12)
        self.assertEqual(stats["periods_added"], 9)

    def test_existing_periods_and_source_are_not_modified(self):
        original = payload()
        snapshot = copy.deepcopy(original)
        dense, _ = densify(original)
        self.assertEqual(original, snapshot)
        by_week = {p["week_start"]: p for p in dense["brands"][0]["periods"]}
        self.assertEqual(by_week["2025-01-06"], snapshot["brands"][0]["periods"][0])
        self.assertEqual(by_week["2025-01-27"], snapshot["brands"][0]["periods"][1])

    def test_added_weeks_are_empty_not_fabricated(self):
        dense, _ = densify(payload())
        added = {p["week_start"]: p for p in dense["brands"][0]["periods"]}["2025-01-13"]
        self.assertEqual(added["videos"], [])
        self.assertEqual(added["weekly_metrics"]["video_count"], 0)
        self.assertIsNone(added["google_trends"]["value"])
        self.assertFalse(added["google_trends"]["value_available"])
        self.assertNotIn("bmi", added["target_label"])
        self.assertEqual(added["google_trends"]["query"], "A")

    def test_idempotent(self):
        once, _ = densify(payload())
        twice, stats = densify(once)
        self.assertEqual(stats["periods_added"], 0)
        self.assertEqual(
            [b["periods"] for b in once["brands"]], [b["periods"] for b in twice["brands"]]
        )

    def test_can_skip_brands_without_periods(self):
        dense, _ = densify(payload(), include_brands_without_periods=False)
        self.assertEqual(dense["brands"][2]["periods"], [])

    def test_explicit_range_must_be_mondays(self):
        with self.assertRaises(ValueError):
            densify(payload(), start=date(2025, 1, 7))
        with self.assertRaises(ValueError):
            densify(payload(), start=date(2025, 1, 13), end=date(2025, 1, 6))


if __name__ == "__main__":
    unittest.main()
