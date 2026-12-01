#!/usr/bin/env python3
"""Validate the weekly inputs and the joint [y, x] supervised dataset."""
import argparse
import json
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import numpy as np
import pandas as pd

from brand_encoder.common import load_yaml, write_json


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/pipeline.yaml")
    args = parser.parse_args()
    cfg = load_yaml(args.config)
    out = Path(cfg["project"]["output_root"])
    df = pd.read_parquet(out / "weekly/brand_week_features.parquet")
    dataset = pd.read_parquet(out / "dataset/brand_week_dataset.parquet")
    manifest = json.loads((out / "dataset/dataset_manifest.json").read_text(encoding="utf-8"))
    issues = []

    if df.duplicated(["brand_id", "week_start"]).any():
        issues.append("duplicate brand-week rows")
    if not df.sort_values(["brand_id", "week_start"]).index.equals(df.index):
        issues.append("weekly table is not sorted by brand and week")

    numeric = df.select_dtypes(include=[np.number])
    if np.isinf(numeric.to_numpy()).any():
        issues.append("infinite numerical values")
    feature_cols = [c for c in numeric.columns if not c.startswith("target_")]
    if not feature_cols:
        issues.append("no numeric input feature channels")
    legacy = [c for c in df.columns if c.startswith("target_")]
    if legacy:
        issues.append(f"legacy target columns present in the input table: {legacy}")

    # ----- joint [y, x] dataset checks -----
    y_cols, x_cols, meta = manifest["y_columns"], manifest["x_columns"], manifest["meta_columns"]
    expected_order = meta + y_cols + x_cols
    if list(dataset.columns) != expected_order:
        issues.append("dataset columns do not follow [meta | y | x] manifest order")
    if len(dataset) != len(df):
        issues.append("dataset and feature table have different row counts")
    else:
        same_keys = (
            dataset["brand_id"].astype(str).to_numpy() == df["brand_id"].astype(str).to_numpy()
        ).all() and (
            pd.to_datetime(dataset["week_start"]).to_numpy() == pd.to_datetime(df["week_start"]).to_numpy()
        ).all()
        if not same_keys:
            issues.append("dataset rows are not aligned with the feature table rows")
        else:
            # x must be byte-for-byte the feature table's values (no re-ordering/mismatch).
            for column in x_cols[:: max(1, len(x_cols) // 25)]:
                a, b = dataset[column].to_numpy(dtype=float), df[column].to_numpy(dtype=float)
                if not np.array_equal(a, b, equal_nan=True):
                    issues.append(f"x column differs between dataset and feature table: {column}")
                    break
    leaked = [c for c in x_cols if c in y_cols or c.startswith("target_") or "bmi" in c.lower()]
    if leaked:
        issues.append(f"label-like columns inside x: {leaked}")
    if dataset.duplicated(["brand_id", "week_start"]).any():
        issues.append("duplicate brand-week rows in dataset")
    for column in y_cols:
        values = dataset[column].to_numpy(dtype=float)
        if np.isinf(values).any():
            issues.append(f"infinite values in label {column}")
    if "target_period" in dataset:
        target = pd.to_datetime(dataset["target_period"], errors="coerce")
        week = pd.to_datetime(dataset["week_start"], errors="coerce")
        labelled = dataset[y_cols].notna().any(axis=1) & target.notna()
        bad = labelled & ((target - week).dt.days != 7)
        if bad.any():
            issues.append(f"{int(bad.sum())} labels are not exactly the following week")

    input_counts = {}
    post_vectors_path = out / "features/post_vectors.parquet"
    if post_vectors_path.exists():
        post_vectors = pd.read_parquet(post_vectors_path)
        input_counts["posts"] = len(post_vectors)
        late_metrics = post_vectors["metrics_snapshot_late"] if "metrics_snapshot_late" in post_vectors else pd.Series(0, index=post_vectors.index)
        input_counts["late_metric_snapshot_posts"] = int(
            pd.to_numeric(late_metrics, errors="coerce").fillna(0).sum()
        )
    image_path = out / "embeddings/images.parquet"
    if image_path.exists():
        images = pd.read_parquet(image_path)
        input_counts["image_files_encoded"] = len(images)
        image_available = images["available"] if "available" in images else pd.Series(0, index=images.index)
        input_counts["image_files_available"] = int(
            pd.to_numeric(image_available, errors="coerce").fillna(0).sum()
        )
    text_path = out / "embeddings/post_text.parquet"
    if text_path.exists():
        text = pd.read_parquet(text_path)
        input_counts["post_text_rows"] = len(text)
        input_counts["titles_encoded"] = int(text.get("title_available", pd.Series(dtype=int)).sum())
        input_counts["captions_encoded"] = int(text.get("caption_available", pd.Series(dtype=int)).sum())
    comment_path = out / "embeddings/comments_by_post.parquet"
    if comment_path.exists():
        comments = pd.read_parquet(comment_path)
        input_counts["posts_with_comments_encoded"] = len(comments)
        comment_count = comments["comment_count_encoded"] if "comment_count_encoded" in comments else pd.Series(0, index=comments.index)
        input_counts["comments_encoded"] = int(
            pd.to_numeric(comment_count, errors="coerce")
            .fillna(0).sum()
        )

    trends_present = bool("google_trends" in df and df.google_trends.notna().any())
    report = {
        "rows": len(df),
        "brands": int(df.brand_id.nunique()),
        "weeks": int(df.week_start.nunique()),
        "numeric_features": len(numeric.columns),
        "feature_channels": len(feature_cols),
        "dataset_x_columns": len(x_cols),
        "dataset_y_columns": y_cols,
        "labelled_rows_per_target": manifest["rows_with_finite_label"],
        "rows_with_any_label": manifest["rows_with_any_finite_label"],
        "label_rows_without_feature_row": manifest["label_rows_without_feature_row"],
        "input_counts": input_counts,
        "trends_values_present": trends_present,
        "trends_row_coverage": float(df.google_trends.notna().mean()) if "google_trends" in df else 0.0,
        "target_labels_present": manifest["rows_with_any_finite_label"] > 0,
        "issues": issues,
        "missing_rate_top": df.isna().mean().sort_values(ascending=False).head(20).to_dict(),
    }
    if report["trends_row_coverage"] < 0.5:
        report["warnings"] = [
            "Google Trends covers under half of the brand-weeks. The aggregate JSON only holds "
            "video weeks; run embedding_json_package/densify_periods.py and re-run the encoder "
            "with --input-json to attach Trends and BMI labels to every week."
        ]
        print("WARNING:", report["warnings"][0])
    write_json(out / "feature_validation_report.json", report)
    pipeline = Path(args.config).resolve()
    input_json = cfg["project"].get("input_json")
    input_path = Path(input_json) if input_json else None
    if input_path is not None and not input_path.is_absolute():
        input_path = (pipeline.parent / input_path).resolve()
    packages = {}
    for package in ["numpy", "pandas", "scikit-learn", "torch", "transformers", "sentence-transformers"]:
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = None
    write_json(out / "run_manifest.json", {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "pipeline_config": str(pipeline),
        "input_json": str(input_path) if input_path else None,
        "input_json_exists": bool(input_path and input_path.exists()),
        "timezone": cfg["project"]["timezone"],
        "week_frequency": "Monday-start; weekly observations",
        "models": cfg.get("models", {}),
        "pooling": cfg.get("pooling", {}),
        "splits": cfg.get("splits", {}),
        "reducer_manifest": json.loads(
            (out / "artifacts/reducer_manifest.json").read_text(encoding="utf-8")
        ) if (out / "artifacts/reducer_manifest.json").exists() else {},
        "dataset_manifest": manifest,
        "feature_columns": feature_cols,
        "packages": packages,
        "validation": report,
    })
    print(json.dumps(report, indent=2, default=str))
    if issues:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
