#!/usr/bin/env python3
"""Join weekly inputs (x) and BMI labels (y) into ONE supervised table.

One row = one brand x Monday-start week. Column order is

    [brand_id, week_start, target_period | y columns | x columns]

so the label and its input vector always travel together; the transfer-learning
project cleans rows jointly and only then splits the table back into X and y.
No 52-week windows are built: a sample is a single row.

``dataset_manifest.json`` records the exact y/x column lists, so downstream code
never has to guess which columns are inputs (labels cannot leak into x).
"""
import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from brand_encoder.common import ensure_dir, load_yaml, write_json

KEYS = ["brand_id", "week_start"]
META = ["brand_id", "week_start", "target_period"]


def build_dataset(features: pd.DataFrame, labels: pd.DataFrame, y_columns: list[str]):
    """Return (dataset, manifest_fields). Pure function so it can be unit tested."""
    features = features.copy()
    features["brand_id"] = features["brand_id"].astype(str)
    features["week_start"] = pd.to_datetime(features["week_start"]).dt.tz_localize(None)
    if features.duplicated(KEYS).any():
        raise ValueError("Feature table has duplicate (brand_id, week_start) rows.")

    labels = labels.copy()
    labels["brand_id"] = labels["brand_id"].astype(str)
    labels["week_start"] = pd.to_datetime(labels["input_week_start"], errors="coerce")
    if labels["week_start"].isna().any():
        raise ValueError("Label table contains invalid input_week_start values.")
    if labels.duplicated(KEYS).any():
        raise ValueError("Label table has duplicate (brand_id, input_week_start) rows.")
    missing_y = [c for c in y_columns if c not in labels.columns]
    if missing_y:
        raise ValueError(f"Label table is missing target columns: {missing_y}")
    for column in y_columns:
        labels[column] = pd.to_numeric(labels[column], errors="coerce")
        labels.loc[~np.isfinite(labels[column]), column] = np.nan
    if "target_period" not in labels:
        labels["target_period"] = pd.NaT
    labels["target_period"] = pd.to_datetime(labels["target_period"], errors="coerce")

    label_keys = labels[KEYS].merge(features[KEYS], on=KEYS, how="left", indicator=True)
    orphan_labels = int((label_keys["_merge"] == "left_only").sum())

    joined = features[KEYS].merge(
        labels[KEYS + ["target_period"] + y_columns], on=KEYS, how="left", validate="one_to_one"
    )
    if len(joined) != len(features) or not (
        joined["brand_id"].to_numpy() == features["brand_id"].to_numpy()
    ).all() or not (joined["week_start"].to_numpy() == features["week_start"].to_numpy()).all():
        raise AssertionError("Label join changed the feature row order or count.")

    reserved = set(META) | set(y_columns) | {"date", "target_date"}
    x_columns = [
        c for c in features.select_dtypes(include=[np.number]).columns
        if c not in reserved and not c.startswith("target_")
    ]
    if not x_columns:
        raise ValueError("No numeric input features were found.")
    overlap = set(x_columns) & set(y_columns)
    if overlap:
        raise AssertionError(f"Label columns leaked into x: {sorted(overlap)}")

    dataset = pd.concat(
        [joined[META + y_columns].reset_index(drop=True), features[x_columns].reset_index(drop=True)],
        axis=1,
    )
    finite = {c: int(dataset[c].notna().sum()) for c in y_columns}
    fields = {
        "layout": "[brand_id, week_start, target_period | y_columns | x_columns]",
        "meta_columns": META,
        "y_columns": y_columns,
        "x_columns": x_columns,
        "n_rows": int(len(dataset)),
        "n_brands": int(dataset["brand_id"].nunique()),
        "n_weeks": int(dataset["week_start"].nunique()),
        "week_start_min": dataset["week_start"].min().date().isoformat(),
        "week_start_max": dataset["week_start"].max().date().isoformat(),
        "rows_with_finite_label": finite,
        "rows_with_any_finite_label": int(dataset[y_columns].notna().any(axis=1).sum()),
        "label_rows_without_feature_row": orphan_labels,
        "label_rows_total": int(len(labels)),
    }
    return dataset, fields


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/pipeline.yaml")
    args = parser.parse_args()
    cfg = load_yaml(args.config)
    out = Path(cfg["project"]["output_root"])
    y_columns = list((cfg.get("dataset") or {}).get("y_columns", ["bmi", "bmi_raw"]))

    features_path = out / "weekly/brand_week_features.parquet"
    labels_path = out / "canonical/labels.parquet"
    if not labels_path.is_file():
        raise FileNotFoundError(
            f"{labels_path} is missing. Re-run 01_validate_raw_data.py on a JSON with target_label values."
        )
    labels = pd.read_parquet(labels_path)
    if labels.empty:
        raise ValueError("canonical/labels.parquet is empty; the input JSON has no periods.")
    dataset, fields = build_dataset(pd.read_parquet(features_path), labels, y_columns)
    if fields["rows_with_any_finite_label"] == 0:
        raise ValueError("No finite BMI labels reached the dataset; check target_label in the JSON.")
    if fields["label_rows_without_feature_row"]:
        print(
            f"WARNING: {fields['label_rows_without_feature_row']} label rows have no matching "
            "feature row (brand/week outside the encoder calendar) and were not used."
        )

    folder = ensure_dir(out / "dataset")
    dest = folder / "brand_week_dataset.parquet"
    dataset.to_parquet(dest, index=False)
    write_json(
        folder / "dataset_manifest.json",
        {
            "unit": "brand_id x Monday-start week (timezone " + str(cfg["project"]["timezone"]) + ")",
            "features_source": str(features_path),
            "labels_source": str(labels_path),
            **fields,
        },
    )
    print(dest, dataset.shape)
    print(
        f"rows={fields['n_rows']}  x_features={len(fields['x_columns'])}  "
        f"labelled rows per target={fields['rows_with_finite_label']}"
    )


if __name__ == "__main__":
    main()
