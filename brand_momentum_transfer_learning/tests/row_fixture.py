"""Synthetic joint [y, x] dataset + fake encoder artifacts for fast offline tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

X_COLUMNS = [
    "google_trends", "gt_lag_1",
    "title_bge__mean__pca_001", "title_bge__mean__pca_002",
    "image_embedding__mean__pca_001",
    "post_count_log1p", "social_data_available",
    "trends_available", "title_posts_available", "image_posts_available",
]
Y_COLUMNS = ["bmi", "bmi_raw"]


def make_dataset(n_weeks: int = 40, brands=("a", "b", "c"), seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    weeks = pd.date_range("2025-01-06", periods=n_weeks, freq="W-MON")
    rows = []
    for brand_index, brand in enumerate(brands):
        for week_index, week in enumerate(weeks):
            x = rng.normal(size=len(X_COLUMNS))
            x[X_COLUMNS.index("post_count_log1p")] = week_index + 100 * brand_index  # sentinel
            # raw availability flags: titles every 2nd week, images every 3rd, trends always
            x[X_COLUMNS.index("trends_available")] = 1.0
            x[X_COLUMNS.index("title_posts_available")] = float(week_index % 2 == 0)
            x[X_COLUMNS.index("image_posts_available")] = float(week_index % 3 == 0)
            x[X_COLUMNS.index("social_data_available")] = float(week_index % 2 == 0)
            rows.append({
                "brand_id": brand,
                "week_start": week,
                "target_period": week + pd.Timedelta(days=7),
                # label is a known function of the row's own inputs
                "bmi": 100.0 + x[0] * 3 + brand_index,
                "bmi_raw": 100.0 + x[1] * 2 if brand == brands[-1] else np.nan,
                **dict(zip(X_COLUMNS, x)),
            })
    return pd.DataFrame(rows)[["brand_id", "week_start", "target_period", *Y_COLUMNS, *X_COLUMNS]]


def write_encoder_output(root: Path, frame: pd.DataFrame, train_end: str | None = None) -> Path:
    """Write <root>/enc/output/dataset/... and (optionally) matching artifact manifests."""
    output = root / "enc" / "output"
    (output / "dataset").mkdir(parents=True, exist_ok=True)
    frame.to_parquet(output / "dataset" / "brand_week_dataset.parquet", index=False)
    (output / "dataset" / "dataset_manifest.json").write_text(json.dumps({
        "meta_columns": ["brand_id", "week_start", "target_period"],
        "y_columns": Y_COLUMNS,
        "x_columns": X_COLUMNS,
        "n_rows": len(frame),
    }), encoding="utf-8")
    if train_end is not None:
        (output / "artifacts").mkdir(parents=True, exist_ok=True)
        (output / "artifacts" / "reducer_manifest.json").write_text("{}", encoding="utf-8")
        (output / "artifacts" / "preprocessing_manifest.json").write_text(json.dumps({
            "fit_scope": "training_dates", "fit_through": train_end,
        }), encoding="utf-8")
    return output


def make_config(target: str = "bmi") -> dict:
    return {
        "paths": {"dataset": "enc/output/dataset/brand_week_dataset.parquet", "output": "out"},
        "columns": {
            "brand_id": "brand_id", "week_start": "week_start", "target": target,
            "split_targets": ["bmi", "bmi_raw"], "target_period": "target_period",
        },
        "data": {
            "feature_set": "multimodal", "feature_clip_z": 10.0,
            "train_fraction": 0.7, "validation_fraction": 0.1, "test_fraction": 0.2,
            "exclude_feature_patterns": [],
            "max_missing_feature_fraction": 0.5, "require_finite_columns": ["google_trends"],
        },
    }


def prepare(root: Path, frame: pd.DataFrame, target: str = "bmi"):
    """Run the real split plan + prepare_splits against the synthetic encoder output."""
    from brand_momentum_transfer.data import get_shared_split_plan, prepare_splits

    config = make_config(target)
    write_encoder_output(root, frame)
    _, summary, _ = get_shared_split_plan(config, root)
    write_encoder_output(root, frame, train_end=summary["train_end"])
    return config, prepare_splits(config, root)
