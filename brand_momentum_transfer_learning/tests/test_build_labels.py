from __future__ import annotations

import sys
import unittest
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT))

from build_labels import build_label_frame, find_unlabelled_periods
from brand_momentum_transfer.data import _load_labels


def target(value, available=True):
    return {"value": value, "value_available": available}


class BuildLabelTests(unittest.TestCase):
    def test_loader_honors_target_availability_flags(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pd.DataFrame([
                {
                    "brand_id": "brand_a",
                    "input_week_start": "2025-01-06",
                    "target_period": "2025-01-13",
                    "bmi": 99.0,
                    "bmi_available": 0,
                    "bmi_raw": 5.0,
                    "bmi_raw_available": 1,
                },
                {
                    "brand_id": "brand_b",
                    "input_week_start": "2025-01-13",
                    "target_period": "2025-01-20",
                    "bmi": 10.0,
                    "bmi_available": 1,
                    "bmi_raw": None,
                    "bmi_raw_available": 0,
                },
            ]).to_csv(root / "labels.csv", index=False)
            config = {
                "columns": {
                    "label_brand_id": "brand_id",
                    "input_week_start": "input_week_start",
                    "target": "bmi",
                    "target_period": "target_period",
                    "split_targets": ["bmi", "bmi_raw"],
                },
                "paths": {"labels": "labels.csv"},
            }

            labels, *_ = _load_labels(config, root)

        self.assertTrue(pd.isna(labels.loc[labels.brand_id == "brand_a", "bmi"].iloc[0]))
        self.assertEqual(labels.loc[labels.brand_id == "brand_a", "bmi_raw"].iloc[0], 5.0)
        self.assertEqual(labels.loc[labels.brand_id == "brand_b", "bmi"].iloc[0], 10.0)

    def test_drops_periods_without_either_finite_target(self):
        payload = {
            "brands": [
                {
                    "brand_id": "brand_a",
                    "periods": [
                        {
                            "week_start": "2025-01-06",
                            "week_end": "2025-01-12",
                            "google_trends": {
                                "value": [None, 20],
                                "value_available": True,
                            },
                            "target_label": {
                                "bmi": target(None, False),
                                "bmi_raw": target(None, False),
                            },
                        },
                        {
                            "week_start": "2025-01-13",
                            "week_end": "2025-01-19",
                            "target_label": {
                                "bmi": target(12.5),
                                "bmi_raw": target(None, False),
                            },
                        },
                        {
                            "week_start": "2025-01-20",
                            "week_end": "2025-01-26",
                            "target_label": {
                                "bmi": target(99, "false"),
                                "bmi_raw": target(7.25),
                            },
                        },
                    ],
                },
                # Empty-period brands are naturally absent from the label table.
                {"brand_id": "brand_without_periods", "periods": []},
            ]
        }

        labels = build_label_frame(payload)
        skipped = find_unlabelled_periods(payload)

        self.assertEqual(len(labels), 2)
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["input_week_start"], "2025-01-06")
        self.assertEqual(skipped[0]["google_trends_available"], 1)
        self.assertEqual(labels["input_week_start"].tolist(), ["2025-01-13", "2025-01-20"])
        self.assertEqual(labels["bmi_available"].tolist(), [1, 0])
        self.assertEqual(labels["bmi_raw_available"].tolist(), [0, 1])
        self.assertTrue(pd.isna(labels.loc[1, "bmi"]))
        self.assertEqual(labels.loc[1, "bmi_raw"], 7.25)
        self.assertNotIn("brand_without_periods", set(labels.brand_id))


if __name__ == "__main__":
    unittest.main()
