#!/usr/bin/env python3
"""Attach exact seven-day Google Trends vectors to matching JSON week periods."""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_JSON = PACKAGE_DIR / "build_embedding_input.json"
DEFAULT_DATA_DIR = PACKAGE_DIR.parent / "data"


def normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ")
    return re.sub(r"[^a-z0-9]", "", text)


def parse_date(value: str) -> date | None:
    text = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def parse_raw_value(value: str) -> int | float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def read_daily_file(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "path": path,
        "aliases": {normalize_name(path.stem)},
        "brand_name": "",
        "brand_slug": "",
        "query": "",
        "daily_values": {},
        "duplicate_dates": 0,
        "bad_dates": 0,
        "bad_values": 0,
        "schema_error": "",
        "date_start": "",
        "date_end": "",
        "row_count": 0,
    }
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = set(reader.fieldnames or [])
        required = {"date", "raw_value", "brand_name", "brand_slug", "primary_query"}
        if not required.issubset(fields):
            info["schema_error"] = f"missing required columns: {sorted(required - fields)}"
            return info

        rows = list(reader)
    info["row_count"] = len(rows)
    for field, key in [
        ("brand_name", "brand_name"),
        ("brand_slug", "brand_slug"),
        ("primary_query", "query"),
    ]:
        values = sorted({(row.get(field) or "").strip() for row in rows if (row.get(field) or "").strip()})
        if values:
            info[key] = values[0]
            info["aliases"].update(normalize_name(value) for value in values)
        if len(values) > 1:
            info["schema_error"] = f"multiple {field} values in one file: {values}"

    parsed_dates: list[date] = []
    seen: set[date] = set()
    for row in rows:
        day = parse_date(row.get("date", ""))
        if day is None:
            info["bad_dates"] += 1
            continue
        parsed_dates.append(day)
        value = parse_raw_value(row.get("raw_value", ""))
        if day in seen:
            info["duplicate_dates"] += 1
            info["daily_values"].pop(day, None)
            continue
        seen.add(day)
        if value is None:
            info["bad_values"] += 1
            continue
        info["daily_values"][day] = value

    if parsed_dates:
        info["date_start"] = min(parsed_dates).isoformat()
        info["date_end"] = max(parsed_dates).isoformat()
    return info


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


INVENTORY_FIELDS = [
    "record_type",
    "brand_id",
    "brand_name",
    "trend_file",
    "source_brand_name",
    "source_brand_slug",
    "source_query",
    "source_date_start",
    "source_date_end",
    "json_periods",
    "filled_periods",
    "partial_periods",
    "missing_periods",
    "expected_daily_values",
    "available_daily_values",
    "attached_daily_values",
    "missing_daily_values",
    "unattached_available_daily_values",
    "status",
    "notes",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--inventory", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="Validate and report without modifying files.")
    args = parser.parse_args()
    json_path = args.json.resolve()
    data_dir = args.data_dir.resolve()
    inventory_path = (args.inventory or (data_dir / "google_trends_inventory.csv")).resolve()

    with json_path.open(encoding="utf-8") as stream:
        payload = json.load(stream)
    if not isinstance(payload.get("brands"), list):
        raise ValueError("Input JSON has no brands list.")

    json_brands = payload["brands"]
    brand_aliases: dict[str, set[str]] = {}
    brand_by_id: dict[str, dict[str, Any]] = {}
    for brand in json_brands:
        brand_id = str(brand.get("brand_id", ""))
        if not brand_id or brand_id in brand_by_id:
            raise ValueError(f"Missing or duplicate JSON brand_id: {brand_id!r}")
        metadata = brand.get("google_trends_query_metadata") or {}
        aliases = {
            normalize_name(brand.get("brand_id")),
            normalize_name(brand.get("brand_name")),
            normalize_name(metadata.get("query")),
        }
        for period in brand.get("periods", []):
            aliases.add(normalize_name((period.get("google_trends") or {}).get("query")))
        brand_aliases[brand_id] = {alias for alias in aliases if alias}
        brand_by_id[brand_id] = brand

    source_files = sorted(
        path for path in data_dir.glob("*.csv")
        if path.resolve() != inventory_path
        and "google_trends_inventory" not in path.stem.lower()
    )
    if not source_files:
        raise FileNotFoundError(f"No daily CSV files found in {data_dir}")
    file_info = [read_daily_file(path) for path in source_files]

    file_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    brand_candidates: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for info in file_info:
        for brand_id, aliases in brand_aliases.items():
            if aliases.intersection(info["aliases"]):
                file_candidates[str(info["path"])].append(brand_by_id[brand_id])
                brand_candidates[brand_id].append(info)

    mapped: dict[str, dict[str, Any]] = {}
    mapping_status: dict[str, tuple[str, str]] = {}
    for brand_id, brand in brand_by_id.items():
        candidates = brand_candidates.get(brand_id, [])
        if len(candidates) == 0:
            mapping_status[brand_id] = ("brand_file_not_found", "")
            continue
        if len(candidates) > 1:
            names = ", ".join(info["path"].name for info in candidates)
            mapping_status[brand_id] = ("ambiguous_brand_files", names)
            continue
        info = candidates[0]
        linked_brands = file_candidates[str(info["path"])]
        if len(linked_brands) != 1:
            mapping_status[brand_id] = ("ambiguous_brand_mapping", info["path"].name)
            continue
        query = (brand.get("google_trends_query_metadata") or {}).get("query")
        if query and info["query"] and normalize_name(query) != normalize_name(info["query"]):
            mapping_status[brand_id] = ("query_mismatch_on_hold", info["path"].name)
            continue
        mapped[brand_id] = info
        mapping_status[brand_id] = ("matched_file", info["path"].name)

    original_target_labels = {
        brand["brand_id"]: [
            period.get("target_label")
            for period in brand.get("periods", [])
        ]
        for brand in json_brands
    }

    inventory: list[dict[str, Any]] = []
    total_periods = 0
    total_filled = 0
    total_partial = 0
    total_expected_days = 0
    total_available_days = 0
    total_attached_days = 0

    for brand_id, brand in brand_by_id.items():
        periods = brand.get("periods", [])
        total_periods += len(periods)
        status, status_detail = mapping_status[brand_id]
        info = mapped.get(brand_id)
        filled = partial = expected_days = available_days = attached_days = missing_days = 0
        period_statuses: dict[str, int] = defaultdict(int)

        brand_query = (brand.get("google_trends_query_metadata") or {}).get("query")
        for period in periods:
            start_text = str(period.get("week_start", ""))
            end_text = str(period.get("week_end", ""))
            start = parse_date(start_text)
            end = parse_date(end_text)
            trends = period.setdefault("google_trends", {})
            if "status" in trends:
                trends.setdefault("query_status", trends["status"])
            for stale_key in [
                "value_dates", "status_note", "data_error",
                "source_file", "source_value_column", "data_file_candidates",
            ]:
                trends.pop(stale_key, None)
            trends["status"] = "unavailable"
            trends["period_start"] = start_text or None
            trends["period_end"] = end_text or None
            trends["value"] = None
            trends["value_available"] = False
            trends["available_daily_values"] = 0
            trends["missing_daily_values"] = 7

            if info is None:
                period_code = status
                trends["data_status"] = period_code
                if status_detail:
                    trends["data_file_candidates"] = status_detail
                missing_days += 7
                expected_days += 7
                period_statuses[period_code] += 1
                continue

            trends["source_file"] = info["path"].relative_to(data_dir.parent).as_posix()
            trends["source_value_column"] = "raw_value"
            file_error = info["schema_error"]
            if info["bad_dates"] or info["duplicate_dates"] or file_error:
                period_code = "source_file_validation_failed"
                notes = []
                if file_error:
                    notes.append(file_error)
                if info["bad_dates"]:
                    notes.append(f"{info['bad_dates']} invalid date rows")
                if info["duplicate_dates"]:
                    notes.append(f"{info['duplicate_dates']} duplicate date rows")
                trends["data_status"] = period_code
                trends["data_error"] = "; ".join(notes)
                expected_days += 7
                missing_days += 7
                period_statuses[period_code] += 1
                continue

            if start is None or end is None or start.weekday() != 0 or (end - start).days != 6:
                period_code = "invalid_week_bounds"
                trends["data_status"] = period_code
                expected_days += 7
                missing_days += 7
                period_statuses[period_code] += 1
                continue

            period_query = trends.get("query") or brand_query
            if period_query and info["query"] and normalize_name(period_query) != normalize_name(info["query"]):
                period_code = "query_mismatch_on_hold"
                trends["data_status"] = period_code
                trends["data_error"] = (
                    f"JSON query {period_query!r} does not match CSV query {info['query']!r}"
                )
                expected_days += 7
                missing_days += 7
                period_statuses[period_code] += 1
                continue

            expected = [start + timedelta(days=offset) for offset in range(7)]
            values = [info["daily_values"].get(day) for day in expected]
            available = sum(value is not None for value in values)
            missing = 7 - available
            expected_days += 7
            available_days += available
            missing_days += missing
            trends["available_daily_values"] = available
            trends["missing_daily_values"] = missing

            if available == 7:
                # Make the date order auditable and keep each vector exactly seven long.
                trends["value"] = values
                trends["value_available"] = True
                trends["status"] = "available"
                trends["data_status"] = "matched_daily_vector"
                trends["value_dates"] = [day.isoformat() for day in expected]
                trends["status_note"] = "Seven raw_value scores in ascending date order, Monday through Sunday."
                filled += 1
                attached_days += 7
                period_code = "matched_daily_vector"
            elif available:
                trends["data_status"] = "incomplete_daily_coverage"
                period_code = "incomplete_daily_coverage"
                partial += 1
            else:
                source_start = parse_date(info["date_start"])
                source_end = parse_date(info["date_end"])
                overlaps = (
                    source_start is not None and source_end is not None
                    and start <= source_end and end >= source_start
                )
                period_code = "no_valid_daily_values" if overlaps else "outside_source_date_coverage"
                trends["data_status"] = period_code
            period_statuses[period_code] += 1

        total_filled += filled
        total_partial += partial
        total_expected_days += expected_days
        total_available_days += available_days
        total_attached_days += attached_days

        if info is None:
            file_name = status_detail or ""
            source_brand_name = source_brand_slug = source_query = ""
            source_date_start = source_date_end = ""
            data_status = status
            notes = status_detail or "No exact brand-name/query match among daily files."
        else:
            file_name = info["path"].name
            source_brand_name = info["brand_name"]
            source_brand_slug = info["brand_slug"]
            source_query = info["query"]
            source_date_start = info["date_start"]
            source_date_end = info["date_end"]
            if info["schema_error"] or info["bad_dates"] or info["duplicate_dates"]:
                data_status = "source_file_validation_failed"
                notes = info["schema_error"] or "Invalid or duplicate dates found."
            elif len(periods) == 0:
                data_status = "matched_source_no_json_periods"
                notes = "File maps to JSON brand, but the brand has no JSON weeks."
            elif filled == len(periods):
                data_status = "complete_for_json_periods"
                notes = "Every JSON week has an exact seven-day vector."
            elif filled:
                data_status = "partial_week_coverage"
                notes = "Only fully covered Monday-Sunday weeks were attached; see period data_status."
            else:
                data_status = "no_matching_json_periods_in_source_range"
                notes = "Brand file matched, but no JSON week has seven covered daily values."

        metadata = brand.setdefault("google_trends_query_metadata", {})
        metadata["daily_data_status"] = data_status
        metadata["matched_data_file"] = file_name or None
        metadata["json_periods"] = len(periods)
        metadata["filled_periods"] = filled
        metadata["missing_periods"] = len(periods) - filled
        metadata["note"] = notes

        inventory.append({
            "record_type": "json_brand",
            "brand_id": brand_id,
            "brand_name": brand.get("brand_name", ""),
            "trend_file": file_name,
            "source_brand_name": source_brand_name,
            "source_brand_slug": source_brand_slug,
            "source_query": source_query,
            "source_date_start": source_date_start,
            "source_date_end": source_date_end,
            "json_periods": len(periods),
            "filled_periods": filled,
            "partial_periods": partial,
            "missing_periods": len(periods) - filled,
            "expected_daily_values": expected_days,
            "available_daily_values": available_days,
            "attached_daily_values": attached_days,
            "missing_daily_values": missing_days,
            "unattached_available_daily_values": available_days - attached_days,
            "status": data_status,
            "notes": notes,
        })

    mapped_file_paths = {str(info["path"]) for info in mapped.values()}
    held_file_count = 0
    for info in file_info:
        if str(info["path"]) in mapped_file_paths:
            continue
        held_file_count += 1
        if info["schema_error"]:
            status = "source_file_invalid_on_hold"
            notes = info["schema_error"]
        else:
            status = "on_hold_not_in_json"
            notes = "No exact JSON brand match; skipped without attaching values."
        inventory.append({
            "record_type": "data_file_on_hold",
            "brand_id": "",
            "brand_name": info["brand_name"],
            "trend_file": info["path"].name,
            "source_brand_name": info["brand_name"],
            "source_brand_slug": info["brand_slug"],
            "source_query": info["query"],
            "source_date_start": info["date_start"],
            "source_date_end": info["date_end"],
            "json_periods": 0,
            "filled_periods": 0,
            "partial_periods": 0,
            "missing_periods": 0,
            "expected_daily_values": 0,
            "available_daily_values": 0,
            "attached_daily_values": 0,
            "missing_daily_values": 0,
            "unattached_available_daily_values": 0,
            "status": status,
            "notes": notes,
        })

    missing_periods = total_periods - total_filled
    if total_periods and total_filled == total_periods:
        payload["dataset_status"] = "pre_embedding_aggregate_google_trends_daily_vectors_complete_target_labels_pending"
    elif total_filled:
        payload["dataset_status"] = "pre_embedding_aggregate_google_trends_daily_vectors_partially_attached_target_labels_pending"
    else:
        payload["dataset_status"] = "pre_embedding_aggregate_google_trends_daily_vectors_unavailable_target_labels_pending"
    payload["google_trends_period_rule"] = (
        "For each Monday-Sunday JSON period, google_trends.value is a seven-element "
        "list of raw_value scores ordered by date from week_start through week_end. "
        "value_available is true only when all seven exact dates have numeric values; "
        "otherwise value remains null."
    )
    payload["google_trends_source_files"] = [
        info["path"].relative_to(data_dir.parent).as_posix()
        for info in file_info if str(info["path"]) in mapped_file_paths
    ]
    payload["google_trends_ingestion"] = {
        "source_directory": data_dir.relative_to(json_path.parent.parent).as_posix()
        if data_dir.is_relative_to(json_path.parent.parent) else str(data_dir),
        "source_column": "raw_value",
        "daily_vector_order": "ascending date, Monday through Sunday",
        "matched_json_brands": len(mapped),
        "json_brands_without_matching_file": sum(brand_id not in mapped for brand_id in brand_by_id),
        "unmatched_data_files_on_hold": held_file_count,
        "json_periods": total_periods,
        "filled_periods": total_filled,
        "partial_periods": total_partial,
        "missing_periods": missing_periods,
        "expected_daily_values": total_expected_days,
        "available_daily_values_in_json_periods": total_available_days,
        "attached_daily_values": total_attached_days,
        "missing_daily_values": total_expected_days - total_available_days,
        "available_values_left_unattached_in_partial_periods": total_available_days - total_attached_days,
        "inventory_file": inventory_path.relative_to(json_path.parent.parent).as_posix()
        if inventory_path.is_relative_to(json_path.parent.parent) else str(inventory_path),
        "created_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }

    # Target labels are deliberately outside this update.
    for brand in json_brands:
        current = [period.get("target_label") for period in brand.get("periods", [])]
        if current != original_target_labels[brand["brand_id"]]:
            raise AssertionError(f"Target labels changed unexpectedly for {brand['brand_id']}")

    inventory.append({
        "record_type": "summary",
        "brand_id": "",
        "brand_name": "ALL_JSON_BRANDS",
        "trend_file": "",
        "source_brand_name": "",
        "source_brand_slug": "",
        "source_query": "",
        "source_date_start": "",
        "source_date_end": "",
        "json_periods": total_periods,
        "filled_periods": total_filled,
        "partial_periods": total_partial,
        "missing_periods": missing_periods,
        "expected_daily_values": total_expected_days,
        "available_daily_values": total_available_days,
        "attached_daily_values": total_attached_days,
        "missing_daily_values": total_expected_days - total_available_days,
        "unattached_available_daily_values": total_available_days - total_attached_days,
        "status": payload["dataset_status"],
        "notes": f"{len(mapped)} JSON brands matched; {held_file_count} data files are on hold.",
    })

    print(json.dumps(payload["google_trends_ingestion"], indent=2))
    if args.dry_run:
        print("Dry run: JSON and inventory were not written.")
        return

    inventory_path.parent.mkdir(parents=True, exist_ok=True)
    temp_inventory = inventory_path.with_name(f".{inventory_path.name}.tmp")
    with temp_inventory.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=INVENTORY_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(inventory)
    os.replace(temp_inventory, inventory_path)
    atomic_write_json(json_path, payload)
    print(f"Updated {json_path}")
    print(f"Wrote {inventory_path}")


if __name__ == "__main__":
    main()
