import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

_spec = importlib.util.spec_from_file_location(
    "build_supervised_dataset", Path(__file__).resolve().parents[1] / "09_build_supervised_dataset.py"
)
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)
build_dataset = module.build_dataset


def features() -> pd.DataFrame:
    weeks = pd.date_range("2025-01-06", periods=3, freq="W-MON")
    return pd.DataFrame({
        "brand_id": ["a"] * 3 + ["b"] * 3,
        "week_start": list(weeks) * 2,
        "google_trends": [1.0, 2.0, 3.0, 4.0, 5.0, np.nan],
        "post_count_log1p": [0, 1, 0, 2, 0, 0],
        "target_gt_t_plus_1": [9.0] * 6,  # legacy label must never become an input
    })


def labels() -> pd.DataFrame:
    return pd.DataFrame({
        "brand_id": ["a", "a", "b", "zzz"],
        "input_week_start": ["2025-01-06", "2025-01-13", "2025-01-20", "2025-01-06"],
        "target_period": ["2025-01-13", "2025-01-20", "2025-01-27", "2025-01-13"],
        "bmi": [100.0, np.inf, 98.0, 1.0],
        "bmi_raw": [90.0, 91.0, np.nan, 2.0],
    })


def test_dataset_is_y_then_x_in_one_aligned_table():
    dataset, fields = build_dataset(features(), labels(), ["bmi", "bmi_raw"])

    assert list(dataset.columns) == [
        "brand_id", "week_start", "target_period", "bmi", "bmi_raw", "google_trends", "post_count_log1p",
    ]
    assert fields["x_columns"] == ["google_trends", "post_count_log1p"]
    assert len(dataset) == 6  # every feature row is kept, labelled or not
    row = dataset[(dataset.brand_id == "a") & (dataset.week_start == "2025-01-06")].iloc[0]
    assert row.bmi == 100.0 and row.bmi_raw == 90.0 and row.google_trends == 1.0
    # the label sits on the same row as ITS inputs, not shifted: brand b / 2025-01-20
    # is its third week, whose Trends input is NaN and whose post_count_log1p is 0.
    row = dataset[(dataset.brand_id == "b") & (dataset.week_start == "2025-01-20")].iloc[0]
    assert row.bmi == 98.0
    assert np.isnan(row.google_trends) and row.post_count_log1p == 0
    # an unlabelled week keeps its inputs with missing y
    row = dataset[(dataset.brand_id == "b") & (dataset.week_start == "2025-01-06")].iloc[0]
    assert np.isnan(row.bmi) and row.google_trends == 4.0 and row.post_count_log1p == 2


def test_non_finite_labels_become_missing_and_counts_are_reported():
    dataset, fields = build_dataset(features(), labels(), ["bmi", "bmi_raw"])

    assert fields["rows_with_finite_label"] == {"bmi": 2, "bmi_raw": 2}
    assert fields["rows_with_any_finite_label"] == 3
    assert fields["label_rows_without_feature_row"] == 1  # brand 'zzz' is not in the grid
    assert np.isfinite(dataset["bmi"].dropna()).all()


def test_legacy_target_columns_never_enter_x():
    _, fields = build_dataset(features(), labels(), ["bmi", "bmi_raw"])
    assert not any(c.startswith("target_") for c in fields["x_columns"])


def test_duplicate_keys_are_rejected():
    dup = pd.concat([labels(), labels().iloc[:1]], ignore_index=True)
    with pytest.raises(ValueError, match="duplicate"):
        build_dataset(features(), dup, ["bmi", "bmi_raw"])
    with pytest.raises(ValueError, match="duplicate"):
        build_dataset(pd.concat([features(), features().iloc[:1]]), labels(), ["bmi", "bmi_raw"])


def test_missing_target_column_is_rejected():
    with pytest.raises(ValueError, match="missing target"):
        build_dataset(features(), labels().drop(columns=["bmi_raw"]), ["bmi", "bmi_raw"])
