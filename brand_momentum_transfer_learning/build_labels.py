#!/usr/bin/env python3
"""LEGACY: export BMI / BMI-raw labels from the aggregated embedding JSON to a separate CSV.

No longer part of the pipeline. Labels now travel inside the encoder's joint [y, x] dataset
(brand_momentum_encoder/output/dataset/brand_week_dataset.parquet, written by
09_build_supervised_dataset.py), so training never joins two files. This script is kept only as
an audit utility for inspecting which JSON periods have labels.

Reads brands[].periods[].target_label.{bmi,bmi_raw} and writes the label table
consumed by prepare_data.py (config paths.labels). Each row pairs one input
week with the mean of the next Monday-Sunday week's daily BMI values, exactly
as computed by embedding_json_package/attach_bmi_labels.py. Unavailable labels
are written as empty cells; the training pipeline drops them per target.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from brand_momentum_transfer.config import load_config, resolve_path  # noqa: E402

TARGETS = ("bmi", "bmi_raw")


def _truthy_available(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    try:
        return bool(value)
    except (TypeError, ValueError):
        return False


def _finite_target(entry: dict) -> float | None:
    if not isinstance(entry, dict) or not _truthy_available(entry.get("value_available")):
        return None
    value = pd.to_numeric(entry.get("value"), errors="coerce")
    if not np.isscalar(value):
        return None
    if pd.isna(value) or not math.isfinite(float(value)):
        return None
    return float(value)


def _has_finite_observation(entry: dict) -> bool:
    if not isinstance(entry, dict) or not _truthy_available(entry.get("value_available")):
        return False
    value = entry.get("value")
    values = value if isinstance(value, list) else [value]
    numeric = pd.to_numeric(pd.Series(values), errors="coerce").to_numpy(dtype=float)
    return bool(np.isfinite(numeric).any())


def find_unlabelled_periods(payload: dict) -> list[dict]:
    """Return periods with no finite BMI target, without altering the source JSON."""
    skipped = []
    for brand in payload.get("brands") or []:
        brand_id = str(brand.get("brand_id") or "").strip()
        for period in brand.get("periods") or []:
            labels = period.get("target_label") or {}
            bmi = _finite_target(labels.get("bmi") or {})
            bmi_raw = _finite_target(labels.get("bmi_raw") or {})
            if bmi is None and bmi_raw is None:
                trends = period.get("google_trends") or {}
                skipped.append({
                    "brand_id": brand_id,
                    "brand_name": brand.get("brand_name"),
                    "input_week_start": period.get("week_start"),
                    "week_end": period.get("week_end"),
                    "google_trends_available": int(_has_finite_observation(trends)),
                    "bmi_available": 0,
                    "bmi_raw_available": 0,
                    "skip_reason": "no_finite_bmi_target",
                })
    return skipped


def build_label_frame(payload: dict) -> pd.DataFrame:
    if not isinstance(payload.get("brands"), list):
        raise ValueError("Embedding JSON must contain a 'brands' list.")
    rows = []
    for brand in payload["brands"]:
        brand_id = str(brand.get("brand_id") or "").strip()
        if not brand_id:
            continue
        for period in brand.get("periods") or []:
            week_start = period.get("week_start")
            week_end = period.get("week_end")
            if not week_start:
                continue
            labels = period.get("target_label") or {}
            row = {
                "brand_id": brand_id,
                "input_week_start": week_start,
                "target_period": (
                    (pd.Timestamp(week_end) + pd.Timedelta(days=1)).date().isoformat()
                    if week_end else ""
                ),
            }
            for target in TARGETS:
                entry = labels.get(target) or {}
                finite_value = _finite_target(entry)
                row[target] = finite_value
                row[f"{target}_available"] = int(finite_value is not None)
                period_start = entry.get("target_period_start")
                if period_start and not row["target_period"]:
                    row["target_period"] = period_start
            # A period with no finite target cannot train either target model.
            # Keep partially-labelled periods so each target can use its own
            # available rows without manufacturing a label.
            if row["bmi_available"] or row["bmi_raw_available"]:
                rows.append(row)
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise ValueError(
            "No periods with a finite BMI or BMI-raw label were found in the embedding JSON."
        )
    if frame.duplicated(["brand_id", "input_week_start"]).any():
        raise ValueError("Duplicate (brand_id, input_week_start) periods in the embedding JSON.")
    return frame.sort_values(["brand_id", "input_week_start"]).reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument(
        "--input-json",
        default=str(PROJECT_ROOT.parent / "embedding_json_package" / "build_embedding_input.json"),
        help="Aggregated embedding JSON with target_label.bmi / target_label.bmi_raw.",
    )
    parser.add_argument("--output", help="Override the configured label table destination.")
    parser.add_argument(
        "--skipped-output",
        help="Optional CSV path for periods with neither finite BMI target.",
    )
    args = parser.parse_args()
    config, project_root = load_config(PROJECT_ROOT / args.config)
    input_path = Path(args.input_json).expanduser().resolve()
    output_path = (
        Path(args.output).expanduser().resolve()
        if args.output else resolve_path(project_root, config["paths"]["labels"])
    )
    payload = json.loads(input_path.read_text(encoding="utf-8"))
    frame = build_label_frame(payload)
    skipped = find_unlabelled_periods(payload)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(output_path, index=False)
    if args.skipped_output:
        skipped_path = Path(args.skipped_output).expanduser().resolve()
        skipped_path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(skipped, columns=[
            "brand_id", "brand_name", "input_week_start", "week_end",
            "google_trends_available", "bmi_available", "bmi_raw_available",
            "skip_reason",
        ]).to_csv(skipped_path, index=False)
        print(f"Wrote skipped-period audit ({len(skipped)} rows) to {skipped_path}")
    counts = {target: int(frame[target].notna().sum()) for target in TARGETS}
    labeled_brand_ids = set(frame["brand_id"].astype(str))
    input_brand_ids = {
        str(brand.get("brand_id") or "").strip()
        for brand in payload["brands"]
        if str(brand.get("brand_id") or "").strip()
    }
    print(
        f"Wrote {len(frame)} labelable brand-week rows "
        f"(skipped {len(skipped)} periods with no finite BMI target) "
        f"to {output_path}"
    )
    print(
        f"Brands with labels: {len(labeled_brand_ids)}/{len(input_brand_ids)}; "
        f"brands omitted (no labeled periods): {sorted(input_brand_ids - labeled_brand_ids)}"
    )
    print(f"Finite labels: {counts}")
    if not any(counts.values()):
        raise SystemExit("No finite BMI labels were exported; check attach_bmi_labels.py ran on the JSON.")


if __name__ == "__main__":
    main()
