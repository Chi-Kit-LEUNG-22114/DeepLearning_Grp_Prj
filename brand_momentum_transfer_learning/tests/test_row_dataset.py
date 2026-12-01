from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd

from row_fixture import X_COLUMNS, make_config, make_dataset, prepare, write_encoder_output

from brand_momentum_transfer.data import (  # noqa: E402
    clean_rows, get_shared_split_plan, load_dataset, transform_feature_table,
)


class RowDatasetTests(unittest.TestCase):
    def test_every_labelled_row_is_a_sample_with_no_history_requirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)  # only 40 weeks: a 52-week window would give ZERO samples
            _, prepared = prepare(Path(tmp), frame)
            counts = prepared.split_manifest["sample_counts"]
            self.assertEqual(sum(counts.values()), 3 * 40)
            self.assertEqual(prepared.split_manifest["input_mode"], "row")
            for split in ("train", "validation", "test"):
                x = prepared.arrays[split]["X"]
                self.assertEqual(x.ndim, 2)  # [samples, features]; no time axis
                self.assertEqual(x.shape[1], len(X_COLUMNS))

    def test_label_and_inputs_come_from_the_same_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset()
            _, prepared = prepare(Path(tmp), frame)
            scaler = prepared.preprocessor
            sentinel = X_COLUMNS.index("post_count_log1p")
            for split, arrays in prepared.arrays.items():
                raw = arrays["X"] * np.asarray(scaler["scale"]) + np.asarray(scaler["mean"])
                for i in range(len(arrays["y_raw"])):
                    brand, week = arrays["brand_id"][i], arrays["input_week_start"][i]
                    row = frame[(frame.brand_id == brand) & (frame.week_start == pd.Timestamp(str(week)))].iloc[0]
                    self.assertAlmostEqual(float(arrays["y_raw"][i]), float(row.bmi), places=3)
                    self.assertAlmostEqual(float(raw[i, sentinel]), float(row.post_count_log1p), places=2)

    def test_split_is_chronological_70_10_20_by_week(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, prepared = prepare(Path(tmp), make_dataset(n_weeks=40))
            a = prepared.arrays
            dates = {k: [str(d) for d in a[k]["input_week_start"]] for k in a}  # ISO strings sort chronologically
            self.assertLess(max(dates["train"]), min(dates["validation"]))
            self.assertLess(max(dates["validation"]), min(dates["test"]))
            weeks = prepared.split_manifest["date_counts"]
            self.assertEqual((weeks["train"], weeks["validation"], weeks["test"]), (28, 4, 8))

    def test_labels_are_never_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, prepared = prepare(Path(tmp), make_dataset())
            self.assertFalse({"bmi", "bmi_raw", "target_period"} & set(prepared.feature_names))
            self.assertEqual(prepared.feature_names, X_COLUMNS)

    def test_joint_cleaning_drops_rows_together_and_reports_why(self):
        frame = make_dataset(n_weeks=30)
        frame.loc[0, "bmi"] = np.nan                     # label gone, bmi_raw also NaN for brand a
        frame.loc[1, "google_trends"] = np.nan           # required input missing
        sparse = frame.index[2]
        for column in X_COLUMNS[:6]:                     # 6 of 10 inputs missing -> over the 50% limit
            frame.loc[sparse, column] = np.nan
        config = make_config()
        cleaned, report = clean_rows(frame, X_COLUMNS, ["bmi", "bmi_raw"], config["data"])
        self.assertEqual(report["dropped_no_finite_label"], 1)
        self.assertEqual(report["dropped_too_many_missing_features"], 1)
        self.assertEqual(report["dropped_missing_required_feature"], 1)
        self.assertEqual(report["kept_rows"], len(frame) - 3)
        self.assertEqual(len(cleaned), report["kept_rows"])
        self.assertFalse(cleaned.index.isin([0, 1, sparse]).any())

    def test_required_input_rule_ignores_columns_not_in_the_selected_features(self):
        frame = make_dataset(n_weeks=30)
        frame.loc[1, "google_trends"] = np.nan
        features = [c for c in X_COLUMNS if c != "google_trends"]  # e.g. social_only ablation
        _, report = clean_rows(frame, features, ["bmi"], make_config()["data"])
        self.assertEqual(report["dropped_missing_required_feature"], 0)

    def test_targets_share_the_split_dates_but_not_the_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)  # bmi_raw only exists for brand c
            _, bmi = prepare(Path(tmp) / "x", frame, "bmi")
            _, raw = prepare(Path(tmp) / "y", frame, "bmi_raw")
            self.assertEqual(bmi.split_manifest["train_end"], raw.split_manifest["train_end"])
            self.assertEqual(sum(bmi.split_manifest["sample_counts"].values()), 120)
            self.assertEqual(sum(raw.split_manifest["sample_counts"].values()), 40)
            self.assertEqual(set(raw.arrays["train"]["brand_id"]), {"c"})

    def test_scaler_is_fit_on_training_rows_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)
            _, baseline = prepare(Path(tmp) / "a", frame)
            last_week = frame.week_start.max()
            poisoned = frame.copy()
            poisoned.loc[poisoned.week_start == last_week, "gt_lag_1"] = 1e6  # a test-split week
            _, shifted = prepare(Path(tmp) / "b", poisoned)
            index = X_COLUMNS.index("gt_lag_1")
            self.assertEqual(baseline.preprocessor["mean"][index], shifted.preprocessor["mean"][index])
            self.assertEqual(baseline.target_scaler, shifted.target_scaler)

    def test_standardized_inputs_are_clipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)
            frame.loc[frame.week_start == frame.week_start.max(), "gt_lag_1"] = 1e6
            _, prepared = prepare(Path(tmp), frame)
            self.assertLessEqual(float(np.abs(prepared.arrays["test"]["X"]).max()), 10.0 + 1e-6)

    def test_dataset_errors_are_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(FileNotFoundError, "run_all.py"):
                load_dataset(make_config(), root)
            write_encoder_output(root, make_dataset())
            config = make_config("not_a_target")
            with self.assertRaisesRegex(ValueError, "not a y column"):
                load_dataset(config, root)
            frame = make_dataset()
            path = write_encoder_output(root, pd.concat([frame, frame.iloc[:1]]))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                load_dataset(make_config(), root)

    def test_plan_uses_split_targets_union(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)
            frame.loc[frame.week_start >= frame.week_start.unique()[30], ["bmi", "bmi_raw"]] = np.nan
            write_encoder_output(Path(tmp), frame)
            _, summary, _ = get_shared_split_plan(make_config(), Path(tmp))
            self.assertEqual(sum(summary["date_counts"].values()), 30)  # unlabelled tail weeks excluded

    def test_prediction_transform_is_row_wise(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=10)
            _, prepared = prepare(Path(tmp), frame)
            unlabeled = frame.drop(columns=["bmi", "bmi_raw", "target_period"])
            x, brands, dates = transform_feature_table(unlabeled, prepared.preprocessor, "brand_id", "week_start")
            self.assertEqual(x.shape, (len(frame), len(X_COLUMNS)))
            self.assertEqual(len(brands), len(dates))
            with self.assertRaises(ValueError):
                transform_feature_table(unlabeled.drop(columns=["gt_lag_1"]), prepared.preprocessor, "brand_id", "week_start")

    def test_modality_masks_come_from_raw_flags_on_the_same_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=40)
            _, prepared = prepare(Path(tmp), frame)
            manifest = prepared.split_manifest
            groups = manifest["mask_groups"]
            self.assertEqual(groups, list(prepared.feature_groups))
            self.assertEqual(manifest["mask_columns"]["titles_bge"], "title_posts_available")
            self.assertEqual(manifest["mask_columns"]["images_clip"], "image_posts_available")
            self.assertIsNone(manifest["mask_columns"]["availability_quality"])  # always present
            for split, arrays in prepared.arrays.items():
                self.assertEqual(arrays["M"].shape, (len(arrays["y_raw"]), len(groups)))
                self.assertTrue(set(np.unique(arrays["M"])) <= {0.0, 1.0})
                for i in range(len(arrays["y_raw"])):
                    brand, week = arrays["brand_id"][i], arrays["input_week_start"][i]
                    row = frame[(frame.brand_id == brand) & (frame.week_start == pd.Timestamp(str(week)))].iloc[0]
                    self.assertEqual(arrays["M"][i, groups.index("titles_bge")], row.title_posts_available)
                    self.assertEqual(arrays["M"][i, groups.index("images_clip")], row.image_posts_available)
                    self.assertEqual(arrays["M"][i, groups.index("availability_quality")], 1.0)
            presence = manifest["mask_presence_rate"]
            self.assertAlmostEqual(presence["titles_bge"], 0.5, delta=0.05)
            self.assertAlmostEqual(presence["images_clip"], 1 / 3, delta=0.05)

    def test_missing_flag_columns_mean_always_present_and_bad_config_is_explicit(self):
        from brand_momentum_transfer.data import _resolve_mask_columns, modality_masks

        resolved = _resolve_mask_columns(["titles_bge", "comments_bge"], {}, {"title_posts_available"})
        self.assertEqual(resolved, {"titles_bge": "title_posts_available", "comments_bge": None})
        frame = pd.DataFrame({"title_posts_available": [1.0, 0.0, np.nan]})
        np.testing.assert_array_equal(modality_masks(frame, ["titles_bge"], resolved), [[1.0], [0.0], [0.0]])
        with self.assertRaisesRegex(ValueError, "not in the table"):
            modality_masks(frame, ["titles_bge"], {"titles_bge": "nope"})

    def test_masks_can_be_rebuilt_for_prediction_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            frame = make_dataset(n_weeks=10)
            _, prepared = prepare(Path(tmp), frame)
            unlabeled = frame.drop(columns=["bmi", "bmi_raw", "target_period"])
            x, brands, dates, masks = transform_feature_table(
                unlabeled, prepared.preprocessor, "brand_id", "week_start", return_masks=True
            )
            groups = prepared.split_manifest["mask_groups"]
            self.assertEqual(masks.shape, (len(frame), len(groups)))
            expected = unlabeled.sort_values(["brand_id", "week_start"]).title_posts_available.to_numpy()
            np.testing.assert_array_equal(masks[:, groups.index("titles_bge")], expected)
            with self.assertRaisesRegex(ValueError, "no modality-mask spec"):
                transform_feature_table(unlabeled, {k: v for k, v in prepared.preprocessor.items() if k != "modality_masks"},
                                        "brand_id", "week_start", return_masks=True)


if __name__ == "__main__":
    unittest.main()
