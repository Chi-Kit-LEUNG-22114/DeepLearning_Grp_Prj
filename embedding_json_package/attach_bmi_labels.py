#!/usr/bin/env python3
"""Calculate next-week BMI and raw-BMI labels for each JSON brand-week."""
from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import os
import re
import tempfile
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from openpyxl import load_workbook


PACKAGE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = PACKAGE_DIR.parent
DEFAULT_JSON = PACKAGE_DIR / "build_embedding_input.json"
DEFAULT_BMI = PROJECT_DIR / "trend" / "brand_momentum_index_daily_wide.csv"
DEFAULT_BMI_RAW = PROJECT_DIR / "trend" / "brand_momentum_index_raw_daily_wide.csv"
DEFAULT_INVENTORY = PROJECT_DIR / "trend" / "bmi_label_coverage_inventory.csv"
DEFAULT_CONVERSION = PACKAGE_DIR / "brand_embedding_conversion.xlsx"
MIN_OBSERVED_DAYS = 5
WINDOW_DAYS = 7


def normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().casefold()
    text = text.replace("&", " and ")
    return re.sub(r"[^a-z0-9]", "", text)


def read_daily_wide(path: Path) -> tuple[pd.DataFrame, date, date]:
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if "date" not in frame.columns:
        raise ValueError(f"{path.name} has no date column.")
    dates = pd.to_datetime(frame["date"], format="mixed", errors="coerce")
    if dates.isna().any():
        raise ValueError(f"{path.name} contains {int(dates.isna().sum())} invalid dates.")
    frame = frame.copy()
    frame["date"] = dates.dt.normalize()
    if frame["date"].duplicated().any():
        raise ValueError(f"{path.name} has duplicate daily dates.")
    frame = frame.sort_values("date").reset_index(drop=True)
    gaps = frame["date"].diff().dropna().dt.days
    if not gaps.eq(1).all():
        raise ValueError(f"{path.name} is not a continuous daily series.")

    columns = [column for column in frame.columns if column != "date"]
    for column in columns:
        numeric = pd.to_numeric(frame[column], errors="coerce")
        invalid = frame[column].notna() & numeric.isna()
        if invalid.any():
            raise ValueError(f"{path.name}:{column} contains non-numeric nonblank values.")
        finite = numeric.dropna().to_numpy(dtype=float)
        if finite.size and not np.isfinite(finite).all():
            raise ValueError(f"{path.name}:{column} contains non-finite values.")
        frame[column] = numeric
    return frame, frame["date"].min().date(), frame["date"].max().date()


def map_brand_columns(
    brands: list[dict[str, Any]],
    columns: list[str],
) -> dict[str, str]:
    normalized: dict[str, list[str]] = {}
    for column in columns:
        normalized.setdefault(normalize_name(column), []).append(column)

    mapping: dict[str, str] = {}
    used: dict[str, str] = {}
    for brand in brands:
        metadata = brand.get("google_trends_query_metadata") or {}
        aliases = [brand.get("brand_id"), brand.get("brand_name"), metadata.get("query")]
        candidates = {
            column
            for alias in aliases
            if alias and normalize_name(alias) in normalized
            for column in normalized[normalize_name(alias)]
        }
        if len(candidates) > 1:
            raise ValueError(f"Ambiguous source columns for {brand['brand_id']}: {sorted(candidates)}")
        if not candidates:
            continue
        column = next(iter(candidates))
        if column in used and used[column] != brand["brand_id"]:
            raise ValueError(
                f"Source column {column!r} maps to both {used[column]} and {brand['brand_id']}."
            )
        mapping[brand["brand_id"]] = column
        used[column] = brand["brand_id"]

    unmatched = sorted(set(columns) - set(used))
    if unmatched:
        raise ValueError(f"BMI source columns have no JSON brand match: {unmatched}")
    return mapping


def empty_label(
    key: str,
    target_start: str,
    target_end: str,
    source_file: str,
    source_column: str | None,
    observed_dates: list[str],
    available_days: int,
    status: str,
) -> dict[str, Any]:
    available = available_days >= MIN_OBSERVED_DAYS
    value = None
    if available:
        raise ValueError("empty_label cannot create a value without the observed numeric values.")
    return {
        "name": key,
        "value": value,
        "value_available": False,
        "target_period_start": target_start,
        "target_period_end": target_end,
        "aggregation": "arithmetic_mean_of_available_daily_values",
        "daily_values_requested": WINDOW_DAYS,
        "daily_values_observed": available_days,
        "minimum_daily_values_required": MIN_OBSERVED_DAYS,
        "value_dates": observed_dates,
        "source_file": source_file,
        "source_column": source_column,
        "status": status,
    }


def label_for_window(
    key: str,
    target_start: date,
    target_end: date,
    source_column: str | None,
    source_frame: pd.DataFrame,
    source_dates: dict[date, dict[str, Any]],
    source_start: date,
    source_end: date,
    source_path: Path,
) -> dict[str, Any]:
    days = [target_start + timedelta(days=i) for i in range(WINDOW_DAYS)]
    expected_end = target_end
    if days[-1] != expected_end:
        raise ValueError(f"Non-seven-day target window {target_start}..{target_end}.")
    source_name = source_path.relative_to(PROJECT_DIR).as_posix()
    if source_column is None:
        return empty_label(
            key, target_start.isoformat(), target_end.isoformat(), source_name,
            None, [], 0, "brand_column_not_found",
        )

    values: list[float] = []
    available_dates: list[str] = []
    for day in days:
        row = source_dates.get(day)
        raw = None if row is None else row.get(source_column)
        if raw is None or pd.isna(raw):
            continue
        number = float(raw)
        if not math.isfinite(number):
            raise ValueError(f"Non-finite {key} source value for {source_column} on {day}.")
        values.append(number)
        available_dates.append(day.isoformat())

    observed = len(values)
    if observed >= MIN_OBSERVED_DAYS:
        return {
            "name": key,
            "value": float(np.mean(values)),
            "value_available": True,
            "target_period_start": target_start.isoformat(),
            "target_period_end": target_end.isoformat(),
            "aggregation": "arithmetic_mean_of_available_daily_values",
            "daily_values_requested": WINDOW_DAYS,
            "daily_values_observed": observed,
            "minimum_daily_values_required": MIN_OBSERVED_DAYS,
            "value_dates": available_dates,
            "source_file": source_name,
            "source_column": source_column,
            "status": "available",
        }

    if observed:
        status = "insufficient_daily_coverage"
    elif target_end < source_start or target_start > source_end:
        status = "outside_source_date_coverage"
    else:
        status = "no_valid_daily_values"
    return empty_label(
        key,
        target_start.isoformat(),
        target_end.isoformat(),
        source_name,
        source_column,
        available_dates,
        observed,
        status,
    )


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def label_summary(brands: list[dict[str, Any]]) -> dict[str, Any]:
    periods = [period for brand in brands for period in brand.get("periods", [])]
    bmi_available = sum(bool(period.get("target_label", {}).get("bmi", {}).get("value_available")) for period in periods)
    raw_available = sum(bool(period.get("target_label", {}).get("bmi_raw", {}).get("value_available")) for period in periods)
    return {
        "periods": len(periods),
        "bmi_available": bmi_available,
        "bmi_missing": len(periods) - bmi_available,
        "bmi_raw_available": raw_available,
        "bmi_raw_missing": len(periods) - raw_available,
    }


def write_coverage_csv(path: Path, rows: list[dict[str, Any]], total: dict[str, Any]) -> None:
    records = rows + [{
        "brand_id": "TOTAL",
        "brand_name": "ALL BRANDS",
        "bmi_source_column": "",
        "bmi_periods_available": total["bmi_labels_available"],
        "bmi_periods_missing": total["bmi_labels_missing"],
        "bmi_brand_column_missing_periods": "",
        "bmi_insufficient_1_to_4_days": "",
        "bmi_raw_source_column": "",
        "bmi_raw_periods_available": total["bmi_raw_labels_available"],
        "bmi_raw_periods_missing": total["bmi_raw_labels_missing"],
        "bmi_raw_brand_column_missing_periods": "",
        "bmi_raw_insufficient_1_to_4_days": "",
        "json_periods": total["periods"],
    }]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    pd.DataFrame(records).to_csv(tmp_path, index=False, encoding="utf-8-sig")
    os.replace(tmp_path, path)


def update_conversion_workbook(path: Path, payload: dict[str, Any], summary: dict[str, Any]) -> None:
    workbook = load_workbook(path)
    summary_sheet = workbook["Summary"]
    updates = {
        "Dataset status": payload["dataset_status"],
        "BMI labels available": summary["bmi_labels_available"],
        "BMI labels missing": summary["bmi_labels_missing"],
        "BMI raw labels available": summary["bmi_raw_labels_available"],
        "BMI raw labels missing": summary["bmi_raw_labels_missing"],
        "Labels": (
            "BMI and BMI raw are separate next-week mean targets; the prior Google Trends "
            "target placeholder is retained under its own key."
        ),
        "Label policy": (
            "For each input week ending t, average available daily values in t+1..t+7; "
            "require at least 5 of 7 days. BMI and BMI raw are computed independently."
        ),
        "Current conclusion": (
            f"BMI labels are available for {summary['bmi_labels_available']} periods and BMI raw "
            f"for {summary['bmi_raw_labels_available']} periods. Existing Google Trends inputs "
            "are unchanged; target windows with fewer than five daily points remain null."
        ),
    }
    for row in range(1, summary_sheet.max_row + 1):
        label = summary_sheet.cell(row, 1).value
        if label in updates:
            summary_sheet.cell(row, 2).value = updates.pop(label)
    for label, value in updates.items():
        row = summary_sheet.max_row + 1
        summary_sheet.cell(row, 1).value = label
        summary_sheet.cell(row, 2).value = value

    project = workbook["Project Context"]
    project_updates = {
        "Label": (
            "Dual labels: BMI and BMI raw, each the mean of available daily values from "
            "the week after the input period; minimum 5/7 days."
        ),
    }
    for row in range(1, project.max_row + 1):
        if project.cell(row, 1).value in project_updates:
            project.cell(row, 2).value = project_updates[project.cell(row, 1).value]

    risks = workbook["Risks and Next Actions"]
    for row in range(1, risks.max_row + 1):
        issue = str(risks.cell(row, 2).value or "")
        if "BMI label" in issue or "target label" in issue.lower():
            risks.cell(row, 2).value = (
                f"BMI labels are available for {summary['bmi_labels_available']} periods and BMI raw "
                f"for {summary['bmi_raw_labels_available']} periods; remaining targets stay null."
            )
            risks.cell(row, 3).value = (
                "For each target independently, require at least five valid daily observations "
                "in the next Monday-Sunday week."
            )

    qa = workbook["Aggregate QA"]
    headers = {
        qa.cell(2, col).value: col
        for col in range(1, qa.max_column + 1)
        if qa.cell(2, col).value
    }
    next_col = qa.max_column + 1
    for column_name in ["bmi_label_available", "bmi_raw_label_available"]:
        if column_name not in headers:
            qa.cell(2, next_col).value = column_name
            headers[column_name] = next_col
            next_col += 1
    available_by_brand = {
        brand["brand_id"]: {
            "bmi_label_available": sum(
                bool(period.get("target_label", {}).get("bmi", {}).get("value_available"))
                for period in brand.get("periods", [])
            ),
            "bmi_raw_label_available": sum(
                bool(period.get("target_label", {}).get("bmi_raw", {}).get("value_available"))
                for period in brand.get("periods", [])
            ),
        }
        for brand in payload["brands"]
    }
    for row in range(3, qa.max_row + 1):
        brand_id = qa.cell(row, 1).value
        if brand_id == "TOTAL":
            qa.cell(row, headers["bmi_label_available"]).value = summary["bmi_labels_available"]
            qa.cell(row, headers["bmi_raw_label_available"]).value = summary["bmi_raw_labels_available"]
        elif brand_id in available_by_brand:
            qa.cell(row, headers["bmi_label_available"]).value = available_by_brand[brand_id]["bmi_label_available"]
            qa.cell(row, headers["bmi_raw_label_available"]).value = available_by_brand[brand_id]["bmi_raw_label_available"]
    qa.auto_filter.ref = f"A2:{qa.cell(2, max(headers.values())).column_letter}{qa.max_row}"

    structure = workbook["JSON Structure"]
    for row in range(1, structure.max_row + 1):
        if structure.cell(row, 1).value == "periods[].google_trends.value":
            structure.cell(row, 2).value = "Input daily trend vector"
            structure.cell(row, 3).value = (
                "Seven daily scores, Monday-Sunday; input only, not the BMI target."
            )
    structure_rows = [
        (
            "periods[].target_label.bmi.value",
            "Supervised target",
            "Mean finite values from week_end+1 through week_end+7; require at least 5 daily values.",
        ),
        (
            "periods[].target_label.bmi_raw.value",
            "Supervised target",
            "Mean finite values from week_end+1 through week_end+7; require at least 5 daily values.",
        ),
        (
            "periods[].target_label.google_trends_t_plus_1",
            "Legacy placeholder",
            "Preserved unchanged; BMI labels use separate keys.",
        ),
    ]
    existing_paths = {
        structure.cell(row, 1).value for row in range(1, structure.max_row + 1)
    }
    for values in structure_rows:
        if values[0] in existing_paths:
            continue
        new_row = structure.max_row + 1
        for col, value in enumerate(values, start=1):
            cell = structure.cell(new_row, col)
            cell.value = value
            if new_row > 1:
                cell._style = copy.copy(structure.cell(new_row - 1, col)._style)
                cell.alignment = copy.copy(structure.cell(new_row - 1, col).alignment)

    conversion = workbook["Conversion Map"]
    source_rows = [
        (
            "trend/brand_momentum_index_daily_wide.csv",
            "Daily BMI values, one brand column per date",
            "periods[].target_label.bmi.value",
            "Mean values from week_end+1..week_end+7 when at least five days are available.",
        ),
        (
            "trend/brand_momentum_index_raw_daily_wide.csv",
            "Daily raw BMI values, one brand column per date",
            "periods[].target_label.bmi_raw.value",
            "Mean values from week_end+1..week_end+7 when at least five days are available.",
        ),
    ]
    existing_sources = {
        conversion.cell(row, 1).value for row in range(1, conversion.max_row + 1)
    }
    for values in source_rows:
        if values[0] in existing_sources:
            continue
        new_row = conversion.max_row + 1
        for col, value in enumerate(values, start=1):
            cell = conversion.cell(new_row, col)
            cell.value = value
            if new_row > 1:
                cell._style = copy.copy(conversion.cell(new_row - 1, col)._style)
                cell.alignment = copy.copy(conversion.cell(new_row - 1, col).alignment)

    tmp = path.with_name(f".{path.stem}.bmi-labels.tmp.xlsx")
    workbook.save(tmp)
    os.replace(tmp, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-path", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--bmi-path", type=Path, default=DEFAULT_BMI)
    parser.add_argument("--bmi-raw-path", type=Path, default=DEFAULT_BMI_RAW)
    parser.add_argument("--inventory-path", type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument("--conversion-book", type=Path, default=DEFAULT_CONVERSION)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    json_path = args.json_path.resolve()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    brands = payload.get("brands")
    if not isinstance(brands, list):
        raise ValueError("JSON does not contain a brands list.")

    bmi_frame, bmi_start, bmi_end = read_daily_wide(args.bmi_path.resolve())
    raw_frame, raw_start, raw_end = read_daily_wide(args.bmi_raw_path.resolve())
    bmi_columns = [c for c in bmi_frame.columns if c != "date"]
    raw_columns = [c for c in raw_frame.columns if c != "date"]
    bmi_map = map_brand_columns(brands, bmi_columns)
    raw_map = map_brand_columns(brands, raw_columns)
    bmi_dates = {row["date"].date(): row for row in bmi_frame.to_dict(orient="records")}
    raw_dates = {row["date"].date(): row for row in raw_frame.to_dict(orient="records")}

    old_google_trends = {
        (brand["brand_id"], period["week_start"]): copy.deepcopy(period.get("google_trends"))
        for brand in brands
        for period in brand.get("periods", [])
    }
    old_google_meta = {
        brand["brand_id"]: copy.deepcopy(brand.get("google_trends_query_metadata"))
        for brand in brands
    }
    inventory_rows = []
    total_targets = Counter()
    for brand in brands:
        bid = brand["brand_id"]
        bmi_column = bmi_map.get(bid)
        raw_column = raw_map.get(bid)
        bmi_counts = Counter()
        raw_counts = Counter()
        previous_end: date | None = None
        for period in brand.get("periods", []):
            start = date.fromisoformat(period["week_start"])
            end = date.fromisoformat(period["week_end"])
            if start.weekday() != 0 or (end - start).days != 6:
                raise ValueError(
                    f"Input period is not exactly Monday-Sunday: {bid} {start}..{end}"
                )
            if previous_end is not None and start <= previous_end:
                raise ValueError(f"Overlapping input periods for {bid}: {previous_end} and {start}")
            previous_end = end
            future_start = end + timedelta(days=1)
            future_end = end + timedelta(days=7)
            expected_future_dates = [
                future_start + timedelta(days=i) for i in range(7)
            ]

            old_target = period.get("target_label")
            if isinstance(old_target, dict) and "google_trends_t_plus_1" in old_target:
                google_target = copy.deepcopy(old_target["google_trends_t_plus_1"])
            elif isinstance(old_target, dict) and ("bmi" in old_target or "bmi_raw" in old_target):
                google_target = copy.deepcopy(old_target.get("google_trends_t_plus_1"))
            else:
                google_target = copy.deepcopy(old_target)

            bmi_label = label_for_window(
                "bmi",
                future_start,
                future_end,
                bmi_column,
                bmi_frame,
                bmi_dates,
                bmi_start,
                bmi_end,
                args.bmi_path.resolve(),
            )
            bmi_raw_label = label_for_window(
                "bmi_raw",
                future_start,
                future_end,
                raw_column,
                raw_frame,
                raw_dates,
                raw_start,
                raw_end,
                args.bmi_raw_path.resolve(),
            )
            period["target_label"] = {
                "google_trends_t_plus_1": google_target,
                "bmi": bmi_label,
                "bmi_raw": bmi_raw_label,
            }
            bmi_counts[bmi_label["status"]] += 1
            raw_counts[bmi_raw_label["status"]] += 1
            total_targets["bmi_available"] += bool(bmi_label["value_available"])
            total_targets["bmi_raw_available"] += bool(bmi_raw_label["value_available"])

            if period.get("google_trends") != old_google_trends[(bid, period["week_start"])]:
                raise AssertionError(f"Google Trends input changed for {bid}/{period['week_start']}")
        meta = brand.get("google_trends_query_metadata")
        if meta != old_google_meta[bid]:
            raise AssertionError(f"Google Trends query metadata changed for {bid}")
        inventory_rows.append({
            "brand_id": bid,
            "brand_name": brand.get("brand_name"),
            "bmi_source_column": bmi_column or "",
            "bmi_periods_available": int(bmi_counts["available"]),
            "bmi_periods_missing": len(brand.get("periods", [])) - int(bmi_counts["available"]),
            "bmi_brand_column_missing_periods": int(bmi_counts["brand_column_not_found"]),
            "bmi_insufficient_1_to_4_days": int(bmi_counts["insufficient_daily_coverage"]),
            "bmi_other_missing": int(sum(v for k, v in bmi_counts.items() if k not in {"available", "insufficient_daily_coverage"})),
            "bmi_raw_source_column": raw_column or "",
            "bmi_raw_periods_available": int(raw_counts["available"]),
            "bmi_raw_periods_missing": len(brand.get("periods", [])) - int(raw_counts["available"]),
            "bmi_raw_brand_column_missing_periods": int(raw_counts["brand_column_not_found"]),
            "bmi_raw_insufficient_1_to_4_days": int(raw_counts["insufficient_daily_coverage"]),
            "bmi_raw_other_missing": int(sum(v for k, v in raw_counts.items() if k not in {"available", "insufficient_daily_coverage"})),
            "json_periods": len(brand.get("periods", [])),
        })

    # Keep the original Google-Trends target placeholder as its own explicit key.
    old_task = copy.deepcopy(payload.get("supervised_learning", {}))
    prior_gt_label_field = (
        old_task.pop("label_field", None)
        or old_task.get("previous_google_trends_label_field")
        or "brands[].periods[].target_label.google_trends_t_plus_1.value"
    )
    prior_gt_label_definition = (
        old_task.get("previous_google_trends_label_definition")
        or old_task.get("label_definition")
    )
    payload["supervised_learning"] = {
        **old_task,
        "task": "one-step-ahead dual-target BMI regression",
        "previous_google_trends_label_field": prior_gt_label_field
        or "brands[].periods[].target_label.google_trends_t_plus_1.value",
        "previous_google_trends_label_definition": prior_gt_label_definition,
        "preserved_google_trends_placeholder_field": (
            "brands[].periods[].target_label.google_trends_t_plus_1.value"
        ),
        "label_fields": [
            "brands[].periods[].target_label.bmi.value",
            "brands[].periods[].target_label.bmi_raw.value",
        ],
        "label_definition": (
            "For an input period with week_end t, bmi and bmi_raw are separate "
            "arithmetic means of their daily source values from t+1 through t+7 inclusive."
        ),
        "label_aggregation": "Arithmetic mean of observed daily values in the next Monday-Sunday week.",
        "minimum_daily_values_required": MIN_OBSERVED_DAYS,
        "missing_label_policy": (
            "Evaluate bmi and bmi_raw independently. If fewer than five of the seven "
            "future daily values are finite, leave that label null and value_available=false."
        ),
        "input_period_definition": "week_start through week_end inclusive, Monday-Sunday, Asia/Hong_Kong.",
        "target_period_definition": "week_end + 1 day through week_end + 7 days inclusive.",
    }

    bmi_periods = total_targets["bmi_available"]
    bmi_raw_periods = total_targets["bmi_raw_available"]
    total_periods = sum(len(brand.get("periods", [])) for brand in brands)
    payload["dataset_status"] = (
        "pre_embedding_aggregate_bmi_and_bmi_raw_labels_partially_available_google_trends_preserved"
    )
    payload["bmi_label_source_files"] = [
        args.bmi_path.resolve().relative_to(PROJECT_DIR).as_posix(),
        args.bmi_raw_path.resolve().relative_to(PROJECT_DIR).as_posix(),
    ]
    payload["bmi_label_ingestion"] = {
        "source_files": payload["bmi_label_source_files"],
        "source_date_start": min(bmi_start, raw_start).isoformat(),
        "source_date_end": max(bmi_end, raw_end).isoformat(),
        "json_brand_count": len(brands),
        "json_period_count": total_periods,
        "bmi_periods_available": bmi_periods,
        "bmi_periods_missing": total_periods - bmi_periods,
        "bmi_raw_periods_available": bmi_raw_periods,
        "bmi_raw_periods_missing": total_periods - bmi_raw_periods,
        "minimum_daily_values_required": MIN_OBSERVED_DAYS,
        "future_window_days": WINDOW_DAYS,
        "aggregation": "mean of finite available daily values",
        "target_labels_changed_from_source": True,
        "google_trends_input_fields_changed": False,
        "created_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    payload["bmi_labels_updated_at_utc"] = payload["bmi_label_ingestion"]["created_at_utc"]

    # Existing Google Trends query metadata and period input vectors are kept untouched.
    for brand in brands:
        if brand.get("google_trends_query_metadata") != old_google_meta[brand["brand_id"]]:
            raise AssertionError(f"Google Trends metadata changed for {brand['brand_id']}")
        for period in brand.get("periods", []):
            if period.get("google_trends") != old_google_trends[(brand["brand_id"], period["week_start"])]:
                raise AssertionError(f"Google Trends input changed for {brand['brand_id']} {period['week_start']}")

    summary = {
        "periods": total_periods,
        "bmi_labels_available": bmi_periods,
        "bmi_labels_missing": total_periods - bmi_periods,
        "bmi_raw_labels_available": bmi_raw_periods,
        "bmi_raw_labels_missing": total_periods - bmi_raw_periods,
        "google_trends_fields_changed": False,
        "target_label_google_trends_placeholder_preserved": True,
    }
    print(json.dumps(summary, indent=2))
    if args.dry_run:
        print("Dry run: JSON, inventory CSV, and conversion workbook were not changed.")
        return

    write_coverage_csv(args.inventory_path, inventory_rows, summary)
    update_conversion_workbook(args.conversion_book, payload, summary)
    atomic_write_json(json_path, payload)
    print(f"Updated {json_path}")
    print(f"Wrote {args.inventory_path}")
    print(f"Updated {args.conversion_book}")


if __name__ == "__main__":
    main()
