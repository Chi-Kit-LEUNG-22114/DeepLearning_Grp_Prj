from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from diagnose_dataset import diagnose_target, verdict  # noqa: E402


def frame(autocorrelated: bool) -> pd.DataFrame:
    rng = np.random.default_rng(0)
    weeks = pd.date_range("2025-01-06", periods=60, freq="W-MON")
    rows = []
    for brand in ("a", "b", "c"):
        level = 0.0
        for week in weeks:
            level = 0.9 * level + rng.normal() if autocorrelated else rng.normal()
            rows.append({"brand_id": brand, "week_start": week, "bmi": 100 + level, "google_trends": rng.normal(), "gt_slope_4": rng.normal()})
    return pd.DataFrame(rows)


class DiagnoseTests(unittest.TestCase):
    def test_persistent_series_is_flagged_predictable_and_noise_is_not(self):
        end, val_end = pd.Timestamp("2025-06-30"), pd.Timestamp("2025-08-25")
        noisy = diagnose_target(frame(False), "bmi", end, val_end)
        smooth = diagnose_target(frame(True), "bmi", end, val_end)
        self.assertLess(abs(noisy["lag1_label_autocorrelation"]), 0.3)
        self.assertGreater(smooth["lag1_label_autocorrelation"], 0.6)
        self.assertTrue(any("close to noise" in note for note in verdict(noisy)))
        self.assertFalse(any("close to noise" in note for note in verdict(smooth)))

    def test_reports_mae_to_beat_and_brand_variance(self):
        report = diagnose_target(frame(False), "bmi", pd.Timestamp("2025-06-30"), pd.Timestamp("2025-08-25"))
        for key in ("training_mean", "per_brand_training_mean", "persistence_previous_week_value"):
            self.assertGreater(report["test_mae_to_beat"][key], 0)
        self.assertLess(report["between_brand_variance_share"], 0.2)
        self.assertEqual(report["brands"], 3)

    def test_empty_target_does_not_crash(self):
        data = frame(False)
        data["bmi"] = np.nan
        report = diagnose_target(data, "bmi", pd.Timestamp("2025-06-30"), pd.Timestamp("2025-08-25"))
        self.assertEqual(report["rows"], 0)


if __name__ == "__main__":
    unittest.main()
