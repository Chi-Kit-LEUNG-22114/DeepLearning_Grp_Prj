#!/usr/bin/env python3
"""Add empty (no-video) brand-weeks so Trends and BMI labels cover every week.

The aggregate JSON is sparse: ``brands[].periods[]`` only contains Monday-Sunday
weeks in which the brand published a video (1,699 of ~9,300 brand-weeks). The
daily Google Trends and BMI source CSVs, however, cover almost every brand-week.
Because ``attach_wide_google_trends.py`` and ``attach_bmi_labels.py`` only fill
periods that already exist, ~80% of the available Trends inputs and BMI labels
never reach the encoder, and Trends lag/rolling features are mostly missing.

This script is NON-DESTRUCTIVE: it reads ``--json-path`` and writes a separate
``--output`` file. Existing periods are copied unchanged; only missing weeks are
added with ``videos: []`` and zero video counts (true for a week with no video),
then the two attach scripts fill Trends and BMI labels from the daily CSVs. The
attach scripts' workbook/inventory side effects are redirected to temporary
copies so the original workbook and ``trend/*_inventory.csv`` stay untouched.

    python densify_periods.py --dry-run
    python densify_periods.py          # writes build_embedding_input_dense.json
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_INPUT = PACKAGE_DIR / "build_embedding_input.json"
DEFAULT_OUTPUT = PACKAGE_DIR / "build_embedding_input_dense.json"
DEFAULT_WORKBOOK = PACKAGE_DIR / "brand_embedding_conversion.xlsx"


def _monday(value: str) -> date:
    parsed = date.fromisoformat(value)
    if parsed.weekday() != 0:
        raise ValueError(f"week_start must be a Monday: {value}")
    return parsed


def _empty_period(brand: dict[str, Any], monday: date) -> dict[str, Any]:
    sunday = monday + timedelta(days=6)
    next_monday = monday + timedelta(days=7)
    next_sunday = monday + timedelta(days=13)
    query = (brand.get("google_trends_query_metadata") or {}).get("query")
    return {
        "week_start": monday.isoformat(),
        "week_end": sunday.isoformat(),
        "weekly_metrics": {
            "video_count": 0,
            "view_count_total": 0,
            "like_count_total": 0,
            "comment_count_reported_total": 0,
            "comments_in_file_total": 0,
        },
        "videos": [],
        "google_trends": {
            "query": query,
            "status": "unavailable",
            "value": None,
            "value_available": False,
        },
        "target_label": {
            "google_trends_t_plus_1": {
                "name": "google_trends_t_plus_1",
                "value": None,
                "value_available": False,
                "target_period_start": next_monday.isoformat(),
                "target_period_end": next_sunday.isoformat(),
                "source_path": (
                    f"brands[{brand.get('brand_id')}].periods[{next_monday.isoformat()}]"
                    ".google_trends.value"
                ),
                "status": "waiting_for_google_trends_value",
            },
        },
    }


def week_range(payload: dict[str, Any]) -> tuple[date, date]:
    starts = [
        _monday(period["week_start"])
        for brand in payload["brands"]
        for period in brand.get("periods") or []
    ]
    if not starts:
        raise ValueError("The JSON has no periods to define a week range.")
    return min(starts), max(starts)


def densify(
    payload: dict[str, Any],
    start: date | None = None,
    end: date | None = None,
    include_brands_without_periods: bool = True,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a copy of ``payload`` with every Monday week present per brand."""
    result = copy.deepcopy(payload)
    default_start, default_end = week_range(result)
    start, end = start or default_start, end or default_end
    if start.weekday() != 0 or end.weekday() != 0:
        raise ValueError("--start and --end must be Mondays.")
    if end < start:
        raise ValueError("--end must not precede --start.")

    mondays: list[date] = []
    cursor = start
    while cursor <= end:
        mondays.append(cursor)
        cursor += timedelta(days=7)

    added = 0
    brands_touched = 0
    for brand in result["brands"]:
        periods = brand.get("periods") or []
        if not periods and not include_brands_without_periods:
            continue
        existing = {period["week_start"] for period in periods}
        new_periods = [
            _empty_period(brand, monday)
            for monday in mondays
            if monday.isoformat() not in existing
        ]
        if not new_periods:
            continue
        brand["periods"] = sorted(periods + new_periods, key=lambda item: item["week_start"])
        added += len(new_periods)
        brands_touched += 1
    stats = {
        "weeks_in_range": len(mondays),
        "brands": len(result["brands"]),
        "brands_extended": brands_touched,
        "periods_before": sum(len(b.get("periods") or []) for b in payload["brands"]),
        "periods_added": added,
        "periods_after": sum(len(b.get("periods") or []) for b in result["brands"]),
    }
    result["densified_periods"] = {
        **stats,
        "range_start": start.isoformat(),
        "range_end": end.isoformat(),
        "note": (
            "Added no-video weeks (videos=[]) so Google Trends vectors and BMI labels "
            "can be attached for every brand-week. Existing periods are unchanged."
        ),
    }
    return result, stats


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _refresh_with_attach_scripts(json_path: Path, workbook: Path) -> None:
    """Fill Trends and BMI labels, redirecting workbook/inventory side effects."""
    with tempfile.TemporaryDirectory(prefix="densify_") as scratch:
        scratch_dir = Path(scratch)
        scratch_book = scratch_dir / workbook.name
        shutil.copy2(workbook, scratch_book)
        common = ["--json-path", str(json_path), "--conversion-book", str(scratch_book)]
        steps = [
            ("attach_wide_google_trends.py", ["--inventory-path", str(scratch_dir / "trends_inventory.csv")]),
            ("attach_bmi_labels.py", ["--inventory-path", str(scratch_dir / "bmi_inventory.csv")]),
        ]
        for script, extra in steps:
            print(f"[densify] running {script} on {json_path.name} ...", flush=True)
            subprocess.run(
                [sys.executable, str(PACKAGE_DIR / script), *common, *extra],
                check=True,
                cwd=PACKAGE_DIR,
            )


def _summarize(path: Path) -> dict[str, int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    periods = [p for b in payload["brands"] for p in b.get("periods") or []]

    def available(period: dict, key: str) -> bool:
        return bool(((period.get("target_label") or {}).get(key) or {}).get("value_available"))

    return {
        "periods": len(periods),
        "periods_with_videos": sum(bool(p.get("videos")) for p in periods),
        "google_trends_vectors": sum(
            bool((p.get("google_trends") or {}).get("value_available")) for p in periods
        ),
        "bmi_labels": sum(available(p, "bmi") for p in periods),
        "bmi_raw_labels": sum(available(p, "bmi_raw") for p in periods),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json-path", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--conversion-book", type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument("--start", help="First Monday (default: earliest week in the JSON).")
    parser.add_argument("--end", help="Last Monday (default: latest week in the JSON).")
    parser.add_argument(
        "--skip-brands-without-periods",
        action="store_true",
        help="Do not add weeks for inventory-only brands that have no video periods.",
    )
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        help="Only add empty weeks; do not run the Trends/BMI attach scripts.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report counts; write nothing.")
    args = parser.parse_args()

    source = args.json_path.resolve()
    output = args.output.resolve()
    if output == source:
        raise SystemExit("--output must differ from --json-path; this script never overwrites the source.")
    payload = json.loads(source.read_text(encoding="utf-8"))
    dense, stats = densify(
        payload,
        start=_monday(args.start) if args.start else None,
        end=_monday(args.end) if args.end else None,
        include_brands_without_periods=not args.skip_brands_without_periods,
    )
    print(json.dumps(stats, indent=2))
    before = _summarize(source)
    print("source JSON  :", before)
    if args.dry_run:
        print("Dry run: nothing was written. Run without --dry-run to build the dense JSON.")
        return

    output.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(output, dense)
    if not args.no_refresh:
        _refresh_with_attach_scripts(output, args.conversion_book.resolve())
    print("dense JSON   :", _summarize(output))
    print(f"Wrote {output}")
    print(
        "Use it with the encoder:  python run_all.py --input-json "
        f"../embedding_json_package/{output.name}"
    )


if __name__ == "__main__":
    main()
