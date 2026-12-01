#!/usr/bin/env python3
"""Attach seven daily Google Trends values from the all-brands wide CSV.

For each existing brand-week, a vector is attached only when all seven exact
Monday-through-Sunday dates have finite source values. Incomplete weeks stay
null. Existing target_label objects are preserved.
"""
from __future__ import annotations

import argparse
import csv
import copy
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
DEFAULT_CSV = PROJECT_DIR / "trend" / "all_brands_raw_wide.csv"
DEFAULT_INVENTORY = PROJECT_DIR / "trend" / "all_brands_raw_wide_inventory.csv"
DEFAULT_CONVERSION = PACKAGE_DIR / "brand_embedding_conversion.xlsx"


def normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().casefold()
    text = text.replace("&", " and ")
    return re.sub(r"[^a-z0-9]", "", text)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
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


def build_source_frame(path: Path) -> tuple[pd.DataFrame, list[str], list[str]]:
    frame = pd.read_csv(path, encoding="utf-8-sig")
    if "date" not in frame.columns:
        raise ValueError("Wide Trends CSV must have a 'date' column.")
    dates = pd.to_datetime(frame["date"], format="mixed", errors="coerce")
    if dates.isna().any():
        raise ValueError(f"Wide Trends CSV has {int(dates.isna().sum())} invalid dates.")
    frame = frame.copy()
    frame["date"] = dates.dt.normalize()
    if frame["date"].duplicated().any():
        duplicates = frame.loc[frame.date.duplicated(keep=False), "date"].astype(str).tolist()
        raise ValueError(f"Wide Trends CSV has duplicate dates: {duplicates[:10]}")
    frame = frame.sort_values("date").reset_index(drop=True)
    gaps = frame["date"].diff().dropna().dt.days
    if not gaps.eq(1).all():
        bad_indices = gaps[gaps.ne(1)].index.tolist()[:10]
        raise ValueError(f"Wide Trends CSV date series is not daily/continuous at rows {bad_indices}")
    bad_columns = []
    for column in frame.columns:
        if column == "date":
            continue
        numeric = pd.to_numeric(frame[column], errors="coerce")
        invalid_nonblank = frame[column].notna() & numeric.isna()
        if invalid_nonblank.any():
            bad_columns.append(column)
            continue
        finite = numeric.dropna().to_numpy(dtype=float)
        if finite.size and not np.isfinite(finite).all():
            bad_columns.append(column)
            continue
        frame[column] = numeric
    if bad_columns:
        raise ValueError(f"Non-numeric or non-finite Google Trends values in columns: {bad_columns}")
    return frame, frame["date"].dt.date.map(date.isoformat).tolist(), list(frame.columns[1:])


def match_columns(brands: list[dict[str, Any]], columns: list[str]) -> dict[str, str]:
    source_by_key: dict[str, list[str]] = {}
    for column in columns:
        source_by_key.setdefault(normalize_name(column), []).append(column)
    result: dict[str, str] = {}
    used: dict[str, str] = {}
    unmatched = []
    for brand in brands:
        meta = brand.get("google_trends_query_metadata") or {}
        aliases = [
            brand.get("brand_id"),
            brand.get("brand_name"),
            meta.get("query"),
        ]
        matches = {
            column
            for alias in aliases
            if alias and normalize_name(alias) in source_by_key
            for column in source_by_key[normalize_name(alias)]
        }
        if len(matches) != 1:
            unmatched.append((brand.get("brand_id"), sorted(matches)))
            continue
        column = next(iter(matches))
        if column in used:
            raise ValueError(
                f"Ambiguous Trends column {column!r} maps to both {used[column]!r} "
                f"and {brand.get('brand_id')!r}"
            )
        result[brand["brand_id"]] = column
        used[column] = brand["brand_id"]
    if unmatched:
        raise ValueError(f"Could not uniquely map all JSON brands to CSV columns: {unmatched[:12]}")
    unused = sorted(set(columns) - set(result.values()))
    if unused:
        raise ValueError(f"Wide CSV contains brand columns with no JSON brand: {unused}")
    return result


def load_target_snapshot(brands: list[dict[str, Any]]) -> dict[str, list[Any]]:
    return {
        brand["brand_id"]: [
            period.get("target_label")
            for period in brand.get("periods", [])
        ]
        for brand in brands
    }


def attach_vectors(
    payload: dict[str, Any],
    source: pd.DataFrame,
    column_map: dict[str, str],
    csv_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    target_snapshot = load_target_snapshot(payload["brands"])
    date_to_row = {
        row["date"].date(): row
        for _, row in source.iterrows()
    }
    source_start = source["date"].min().date()
    source_end = source["date"].max().date()
    inventory: list[dict[str, Any]] = []
    counts = Counter()
    total_expected_days = 0
    total_available_days = 0
    total_attached_days = 0

    for brand in payload["brands"]:
        brand_id = brand["brand_id"]
        column = column_map[brand_id]
        periods = sorted(brand.get("periods", []), key=lambda item: item["week_start"])
        available_periods = partial_periods = missing_periods = 0
        expected_days = available_days = attached_days = missing_days = 0
        period_statuses = Counter()
        previous_end: date | None = None

        for period in periods:
            start = date.fromisoformat(period["week_start"])
            end = date.fromisoformat(period["week_end"])
            if start.weekday() != 0 or (end - start).days != 6:
                raise ValueError(
                    f"Non-Monday-Sunday period found in {brand_id}: "
                    f"{period['week_start']}..{period['week_end']}"
                )
            if previous_end is not None and start <= previous_end:
                raise ValueError(
                    f"Overlapping periods found in {brand_id}: {previous_end} and {start}"
                )
            previous_end = end

            expected_dates = [start + timedelta(days=offset) for offset in range(7)]
            expected_days += 7
            trends = period.setdefault("google_trends", {})
            old_status = trends.get("status")
            if old_status is not None:
                trends.setdefault("query_status", old_status)
            for key in [
                "value_dates", "status_note", "data_error",
                "source_file", "source_value_column",
            ]:
                trends.pop(key, None)

            values: list[float | None] = []
            for day in expected_dates:
                row = date_to_row.get(day)
                value = None if row is None else row[column]
                if value is None or pd.isna(value):
                    values.append(None)
                else:
                    number = float(value)
                    if not math.isfinite(number):
                        raise ValueError(f"Non-finite source value at {column} / {day}")
                    values.append(number)

            matched_days = sum(value is not None for value in values)
            missing_for_period = 7 - matched_days
            available_days += matched_days
            missing_days += missing_for_period
            trends["query"] = trends.get("query") or (
                (brand.get("google_trends_query_metadata") or {}).get("query")
            ) or column
            trends["period_start"] = start.isoformat()
            trends["period_end"] = end.isoformat()
            trends["source_file"] = csv_path.relative_to(PROJECT_DIR).as_posix()
            trends["source_value_column"] = column
            trends["available_daily_values"] = matched_days
            trends["missing_daily_values"] = missing_for_period

            if matched_days == 7:
                trends["value"] = values
                trends["value_available"] = True
                trends["status"] = "available"
                trends["data_status"] = "matched_daily_vector"
                trends["value_dates"] = [day.isoformat() for day in expected_dates]
                trends["status_note"] = "Seven raw daily values, Monday through Sunday."
                available_periods += 1
                attached_days += 7
                period_statuses["matched_daily_vector"] += 1
            else:
                trends["value"] = None
                trends["value_available"] = False
                trends["status"] = "unavailable"
                if end < source_start or start > source_end:
                    status = "outside_source_date_coverage"
                elif matched_days == 0:
                    status = "no_valid_daily_values"
                else:
                    status = "incomplete_daily_coverage"
                    partial_periods += 1
                trends["data_status"] = status
                missing_periods += 1
                period_statuses[status] += 1

        meta = brand.setdefault("google_trends_query_metadata", {})
        if not periods:
            status = "no_json_periods"
            note = "Brand has no weekly video periods in the current JSON."
        elif available_periods == len(periods):
            status = "complete_for_json_periods"
            note = "Every JSON week has an exact seven-day vector."
        elif available_periods:
            status = "partial_week_coverage"
            note = "Only exact seven-day source matches are populated; remaining weeks stay null."
        else:
            status = "no_complete_vectors_for_json_periods"
            note = "No JSON week has seven complete daily values; values remain null."
        meta["daily_data_status"] = status
        meta["matched_data_file"] = csv_path.relative_to(PROJECT_DIR).as_posix()
        meta["source_column"] = column
        meta["json_periods"] = len(periods)
        meta["filled_periods"] = available_periods
        meta["partial_periods"] = partial_periods
        meta["missing_periods"] = missing_periods
        meta["note"] = note

        total_expected_days += expected_days
        total_available_days += available_days
        total_attached_days += attached_days
        counts.update(period_statuses)
        inventory.append({
            "brand_id": brand_id,
            "brand_name": brand.get("brand_name"),
            "source_column": column,
            "source_start_date": source_start.isoformat(),
            "source_end_date": source_end.isoformat(),
            "json_periods": len(periods),
            "filled_periods": available_periods,
            "partial_periods": partial_periods,
            "missing_periods": missing_periods,
            "expected_daily_values": expected_days,
            "available_daily_values_in_json_periods": available_days,
            "attached_daily_values": attached_days,
            "missing_daily_values": missing_days,
            "status": status,
            "notes": note,
        })

    if load_target_snapshot(payload["brands"]) != target_snapshot:
        raise AssertionError("Target labels changed during Google Trends update.")

    summary = {
        "source_file": csv_path.relative_to(PROJECT_DIR).as_posix(),
        "source_column_count": source.shape[1] - 1,
        "source_start_date": source_start.isoformat(),
        "source_end_date": source_end.isoformat(),
        "source_daily_rows": len(source),
        "matched_json_brands": len(column_map),
        "json_periods": sum(len(brand.get("periods", [])) for brand in payload["brands"]),
        "filled_periods": sum(row["filled_periods"] for row in inventory),
        "partial_periods": sum(row["partial_periods"] for row in inventory),
        "missing_periods": sum(row["missing_periods"] for row in inventory),
        "period_status_counts": dict(counts),
        "expected_daily_values": total_expected_days,
        "available_daily_values": total_available_days,
        "attached_daily_values": total_attached_days,
        "missing_daily_values": total_expected_days - total_available_days,
        "available_values_left_unattached": total_available_days - total_attached_days,
        "target_labels_changed": False,
    }
    return inventory, summary


def atomic_write_csv(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp")
    pd.DataFrame(records).to_csv(tmp_path, index=False, encoding="utf-8-sig")
    os.replace(tmp_path, path)


def update_conversion_workbook(path: Path, payload: dict[str, Any], summary: dict[str, Any]) -> None:
    workbook = load_workbook(path)
    summary_sheet = workbook["Summary"]
    summary_fields = {
        "Dataset status": payload["dataset_status"],
        "Brands": len(payload["brands"]),
        "7-day periods": summary["json_periods"],
        "Google Trends values loaded": summary["filled_periods"],
        "Google Trends periods missing": summary["missing_periods"],
        "Week definition": payload["week_definition"],
        "Labels": "No target-label values were added or changed by this Trends update.",
        "Current conclusion": (
            f"Google Trends vectors loaded for {summary['filled_periods']} of "
            f"{summary['json_periods']} brand-weeks; {summary['missing_periods']} weeks "
            "remain null. Target labels remain pending."
        ),
    }
    for row in range(1, summary_sheet.max_row + 1):
        key = summary_sheet.cell(row, 1).value
        if key in summary_fields:
            summary_sheet.cell(row, 2).value = summary_fields.pop(key)
    for key, value in summary_fields.items():
        row = summary_sheet.max_row + 1
        summary_sheet.cell(row, 1).value = key
        summary_sheet.cell(row, 2).value = value

    project = workbook["Project Context"]
    project_fields = {
        "Google Trends status": (
            f"{summary['filled_periods']} of {summary['json_periods']} periods now have "
            "seven daily values; remaining periods are null. Y labels remain pending."
        ),
    }
    for row in range(1, project.max_row + 1):
        key = project.cell(row, 1).value
        if key in project_fields:
            project.cell(row, 2).value = project_fields[key]

    conversion = workbook["Conversion Map"]
    for row in range(1, conversion.max_row + 1):
        if conversion.cell(row, 1).value == "Future Trends file":
            conversion.cell(row, 1).value = "trend/all_brands_raw_wide.csv"
            conversion.cell(row, 2).value = "Daily wide-form values: one brand column and one date row"
            conversion.cell(row, 3).value = "brands[].periods[].google_trends.value"
            conversion.cell(row, 4).value = (
                "Exact brand-column match; seven finite dates, Monday-Sunday; incomplete weeks remain null."
            )

    # Add coverage columns to the per-brand workbook checklist without changing
    # its existing brand/date/video/comment columns.
    qa = workbook["Aggregate QA"]
    header_row = 2
    qa_headers = {
        qa.cell(header_row, col).value: col
        for col in range(1, qa.max_column + 1)
        if qa.cell(header_row, col).value
    }
    next_col = qa.max_column + 1
    for name in ["trend_vectors_available", "trend_vectors_missing"]:
        if name not in qa_headers:
            template_header = qa.cell(header_row, qa.max_column)
            target = qa.cell(header_row, next_col)
            target.value = name
            target._style = copy.copy(template_header._style)
            target.alignment = copy.copy(template_header.alignment)
            target.font = copy.copy(template_header.font)
            target.fill = copy.copy(template_header.fill)
            qa_headers[name] = next_col
            next_col += 1
    trend_counts = {
        brand["brand_id"]: sum(
            bool(period.get("google_trends", {}).get("value_available"))
            for period in brand.get("periods", [])
        )
        for brand in payload["brands"]
    }
    for row in range(3, qa.max_row + 1):
        brand_id = qa.cell(row, 1).value
        if not brand_id:
            continue
        total_periods = int(qa.cell(row, qa_headers["period_count"]).value or 0)
        available = (
            summary["filled_periods"]
            if brand_id == "TOTAL"
            else trend_counts.get(brand_id, 0)
        )
        qa.cell(row, qa_headers["trend_vectors_available"]).value = available
        qa.cell(row, qa_headers["trend_vectors_missing"]).value = max(0, total_periods - available)
    qa.auto_filter.ref = f"A2:{qa.cell(header_row, max(qa_headers.values())).column_letter}{qa.max_row}"

    risks = workbook["Risks and Next Actions"]
    for row in range(1, risks.max_row + 1):
        issue = str(risks.cell(row, 2).value or "")
        if "Google Trends is partial:" in issue:
            risks.cell(row, 2).value = (
                f"Google Trends vectors are attached for {summary['filled_periods']} of "
                f"{summary['json_periods']} JSON periods; {summary['missing_periods']} remain null."
            )
            risks.cell(row, 3).value = (
                "Use exact seven-day daily_raw vectors only; target labels are still unavailable."
            )
        elif "Add missing Google Trends values" in issue:
            risks.cell(row, 2).value = (
                f"Add Google Trends data for the remaining {summary['missing_periods']} periods."
            )

    temp_path = path.with_name(f".{path.stem}.trends.tmp.xlsx")
    workbook.save(temp_path)
    os.replace(temp_path, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-path", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--csv-path", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--inventory-path", type=Path, default=DEFAULT_INVENTORY)
    parser.add_argument("--conversion-book", type=Path, default=DEFAULT_CONVERSION)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    json_path = args.json_path.resolve()
    csv_path = args.csv_path.resolve()
    with json_path.open(encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload.get("brands"), list):
        raise ValueError("JSON input has no brands list.")

    source, date_strings, columns = build_source_frame(csv_path)
    column_map = match_columns(payload["brands"], columns)
    inventory, summary = attach_vectors(payload, source, column_map, csv_path)
    complete = summary["filled_periods"] == summary["json_periods"]
    if summary["filled_periods"]:
        payload["dataset_status"] = (
            "pre_embedding_aggregate_google_trends_daily_vectors_complete_target_labels_pending"
            if complete
            else "pre_embedding_aggregate_google_trends_daily_vectors_partially_loaded_target_labels_pending"
        )
    else:
        payload["dataset_status"] = (
            "pre_embedding_aggregate_google_trends_daily_vectors_unavailable_target_labels_pending"
        )
    payload["google_trends_period_rule"] = (
        "For each Monday-Sunday JSON period, google_trends.value is a seven-element list "
        "of daily values from the matching source brand column, ordered by date. A vector "
        "is available only when all seven exact dates have finite values; otherwise value is null."
    )
    payload["google_trends_source_files"] = [csv_path.relative_to(PROJECT_DIR).as_posix()]
    payload["google_trends_ingestion"] = summary
    payload["google_trends_updated_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    inventory.append({
        "brand_id": "TOTAL",
        "brand_name": "ALL BRANDS",
        "source_column": "",
        "source_start_date": summary["source_start_date"],
        "source_end_date": summary["source_end_date"],
        "json_periods": summary["json_periods"],
        "filled_periods": summary["filled_periods"],
        "partial_periods": summary["partial_periods"],
        "missing_periods": summary["missing_periods"],
        "expected_daily_values": summary["expected_daily_values"],
        "available_daily_values_in_json_periods": summary["available_daily_values"],
        "attached_daily_values": summary["attached_daily_values"],
        "missing_daily_values": summary["missing_daily_values"],
        "status": payload["dataset_status"],
        "notes": (
            f"All {summary['matched_json_brands']} brand columns matched. "
            "Only exact seven-day vectors are attached."
        ),
    })

    print(json.dumps(summary, indent=2))
    if args.dry_run:
        print("Dry run: JSON, inventory CSV, and conversion workbook were not changed.")
        return

    atomic_write_json(json_path, payload)
    atomic_write_csv(args.inventory_path, inventory)
    update_conversion_workbook(args.conversion_book, payload, summary)
    print(f"Updated {json_path}")
    print(f"Wrote {args.inventory_path}")
    print(f"Updated {args.conversion_book}")


if __name__ == "__main__":
    main()
