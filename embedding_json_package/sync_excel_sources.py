#!/usr/bin/env python3
"""Refresh the pre-embedding JSON from the merged Excel workbooks.

Brand identity is resolved by channel_id first. Existing Google Trends and
target-label objects are preserved byte-for-byte at the JSON-value level;
newly-created weeks receive null placeholders only.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.table import TableStyleInfo


ROOT = Path(__file__).resolve().parent
DEFAULT_JSON = ROOT / "build_embedding_input.json"
DEFAULT_CHANNELS = ROOT / "channels.xlsx"
DEFAULT_VIDEOS = ROOT / "merged_videos.xlsx"
DEFAULT_COMMENTS = ROOT / "merged_comments.xlsx"
DEFAULT_BRAND_INVENTORY = ROOT / "brands_inventory.csv"
DEFAULT_CONVERSION_BOOK = ROOT / "brand_embedding_conversion.xlsx"
DEFAULT_QA_CSV = ROOT / "brand_aggregate_inventory.csv"
TIMEZONE = "Asia/Hong_Kong"

EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),
    (0x2600, 0x27BF),
    (0x2300, 0x23FF),
    (0x2B00, 0x2BFF),
    (0xFE00, 0xFE0F),
    (0x1F1E6, 0x1F1FF),
    (0xE0020, 0xE007F),
)


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = unicodedata.normalize("NFC", str(value))
    text = "".join(
        char for char in text
        if not (
            any(low <= ord(char) <= high for low, high in EMOJI_RANGES)
            or unicodedata.category(char) in {"Cc", "Cf", "Cs", "Co", "Cn"}
        )
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def as_python(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    return clean_text(value)


def nullable_int(value: Any) -> int | None:
    value = as_python(value)
    if value is None:
        return None
    return int(value)


def nullable_bool(value: Any) -> bool | None:
    value = as_python(value)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"true", "1", "yes", "y"}


def iso_utc(value: Any) -> str | None:
    value = as_python(value)
    if value is None:
        return None
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def published_fields(value: Any) -> tuple[str, str, date]:
    parsed = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(parsed):
        raise ValueError(f"Invalid video published_at timestamp: {value!r}")
    local = parsed.tz_convert(TIMEZONE)
    local_day = local.date()
    start = local_day - timedelta(days=local_day.weekday())
    end = start + timedelta(days=6)
    return (
        parsed.isoformat().replace("+00:00", "Z"),
        local.isoformat(),
        start,
    )


def brand_code(name: Any) -> str:
    display = clean_text(name) or ""
    ascii_name = unicodedata.normalize("NFKD", display).encode("ascii", "ignore").decode().lower()
    code = re.sub(r"[^a-z0-9]+", "_", ascii_name).strip("_")
    if not code:
        raise ValueError(f"Cannot derive a stable brand code from {name!r}")
    return code


def brand_key(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", text)


def inventory_dict(row: pd.Series) -> dict[str, Any]:
    values = {}
    for key, value in row.items():
        converted = as_python(value)
        values[str(key)] = clean_text(converted) if isinstance(converted, str) else converted
    return values


def dataframe_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return [inventory_dict(row) for _, row in frame.iterrows()]


def aggregate_inventory_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    records = []
    all_periods = []
    total_videos = total_comments = total_comments_with_text = 0
    total_like_present = total_views_present = total_reported_comments_present = 0
    total_trends_available = 0
    total_bmi_available = total_bmi_raw_available = 0
    for brand in sorted(payload["brands"], key=lambda item: item["brand_id"]):
        periods = sorted(brand.get("periods", []), key=lambda item: item["week_start"])
        videos = [video for period in periods for video in period.get("videos", [])]
        comments = [comment for video in videos for comment in video.get("comments", [])]
        inventory = brand.get("brand_inventory") or {}
        channel = brand.get("youtube_channel") or {}
        like_present = sum(video["metrics"].get("like_count") is not None for video in videos)
        view_present = sum(video["metrics"].get("view_count") is not None for video in videos)
        reported_comment_present = sum(
            video["metrics"].get("comment_count_reported") is not None for video in videos
        )
        comments_text = sum(bool(comment.get("text_available")) for comment in comments)
        trends_available = sum(
            bool(period.get("google_trends", {}).get("value_available"))
            for period in periods
        )
        bmi_available = sum(
            bool(period.get("target_label", {}).get("bmi", {}).get("value_available"))
            for period in periods
        )
        bmi_raw_available = sum(
            bool(period.get("target_label", {}).get("bmi_raw", {}).get("value_available"))
            for period in periods
        )
        record = {
            "brand_id": brand["brand_id"],
            "brand_name": brand["brand_name"],
            "source_status": inventory.get("youtube_status")
            or channel.get("official_status")
            or channel.get("collection_status")
            or "existing_brand",
            "channel_id": channel.get("channel_id"),
            "period_count": len(periods),
            "first_week_start": periods[0]["week_start"] if periods else None,
            "last_week_end": periods[-1]["week_end"] if periods else None,
            "video_count": len(videos),
            "comment_count": len(comments),
            "comments_with_text": comments_text,
            "videos_with_like_count": like_present,
            "videos_with_view_count": view_present,
            "videos_with_reported_comment_count": reported_comment_present,
            "trend_vectors_available": trends_available,
            "trend_vectors_missing": len(periods) - trends_available,
            "bmi_label_available": bmi_available,
            "bmi_raw_label_available": bmi_raw_available,
        }
        records.append(record)
        all_periods.extend(periods)
        total_videos += len(videos)
        total_comments += len(comments)
        total_comments_with_text += comments_text
        total_like_present += like_present
        total_views_present += view_present
        total_reported_comments_present += reported_comment_present
        total_trends_available += trends_available
        total_bmi_available += bmi_available
        total_bmi_raw_available += bmi_raw_available

    start_dates = [period["week_start"] for period in all_periods]
    end_dates = [period["week_end"] for period in all_periods]
    records.append({
        "brand_id": "TOTAL",
        "brand_name": "ALL BRANDS",
        "source_status": "",
        "channel_id": "",
        "period_count": len(all_periods),
        "first_week_start": min(start_dates) if start_dates else None,
        "last_week_end": max(end_dates) if end_dates else None,
        "video_count": total_videos,
        "comment_count": total_comments,
        "comments_with_text": total_comments_with_text,
        "videos_with_like_count": total_like_present,
        "videos_with_view_count": total_views_present,
        "videos_with_reported_comment_count": total_reported_comments_present,
        "trend_vectors_available": total_trends_available,
        "trend_vectors_missing": len(all_periods) - total_trends_available,
        "bmi_label_available": total_bmi_available,
        "bmi_raw_label_available": total_bmi_raw_available,
    })
    return records


def aggregate_weekly(videos: list[dict[str, Any]]) -> dict[str, Any]:
    def total(metric: str) -> int:
        values = [
            video["metrics"].get(metric)
            for video in videos
            if video["metrics"].get(metric) is not None
        ]
        return int(sum(values))

    return {
        "video_count": len(videos),
        "view_count_total": total("view_count"),
        "like_count_total": total("like_count"),
        "comment_count_reported_total": total("comment_count_reported"),
        "comments_in_file_total": sum(len(video["comments"]) for video in videos),
    }


def make_empty_trends(start: str, end: str, query: str | None = None) -> dict[str, Any]:
    return {
        "query": query,
        "status": "unavailable",
        "value": None,
        "value_available": False,
        "geo": None,
        "search_type": None,
        "period_start": start,
        "period_end": end,
        "data_status": "not_provided_for_new_period",
    }


def make_empty_target(brand_id: str, start: str, end: str) -> dict[str, Any]:
    next_start = date.fromisoformat(start) + timedelta(days=7)
    next_end = date.fromisoformat(end) + timedelta(days=7)
    gt_target = {
        "name": "google_trends_t_plus_1",
        "value": None,
        "value_available": False,
        "target_period_start": next_start.isoformat(),
        "target_period_end": next_end.isoformat(),
        "source_path": f"brands[{brand_id}].periods[{next_start.isoformat()}].google_trends.value",
        "status": "waiting_for_google_trends_value",
    }

    def bmi_target(name: str, source_file: str) -> dict[str, Any]:
        return {
            "name": name,
            "value": None,
            "value_available": False,
            "target_period_start": next_start.isoformat(),
            "target_period_end": next_end.isoformat(),
            "aggregation": "arithmetic_mean_of_available_daily_values",
            "daily_values_requested": 7,
            "daily_values_observed": 0,
            "minimum_daily_values_required": 5,
            "value_dates": [],
            "source_file": source_file,
            "source_column": None,
            "status": "brand_column_not_found",
        }

    return {
        "google_trends_t_plus_1": gt_target,
        "bmi": bmi_target("bmi", "trend/brand_momentum_index_daily_wide.csv"),
        "bmi_raw": bmi_target("bmi_raw", "trend/brand_momentum_index_raw_daily_wide.csv"),
    }


def channel_record(
    row: pd.Series,
    old_channel: dict[str, Any] | None = None,
) -> dict[str, Any]:
    old_channel = old_channel or {}
    published = iso_utc(row.get("published_at"))
    record = {
        "channel_id": clean_text(row.get("channel_id")),
        "source_brand": clean_text(row.get("brand")),
        "handle": clean_text(row.get("handle")),
        "url": clean_text(row.get("channel_url")),
        "channel_url": clean_text(row.get("channel_url")),
        "channel_title": clean_text(row.get("channel_title")),
        "custom_url": clean_text(row.get("custom_url")),
        "channel_role": clean_text(row.get("channel_role")),
        "official_status": clean_text(row.get("official_status")),
        "country": clean_text(row.get("country")),
        "published_at_utc": published,
        "subscriber_count": nullable_int(row.get("subscriber_count")),
        "hidden_subscriber_count": nullable_bool(row.get("hidden_subscriber_count")),
        "video_count": nullable_int(row.get("video_count")),
        "channel_view_count": nullable_int(row.get("channel_view_count")),
        "uploads_playlist_id": clean_text(row.get("uploads_playlist_id")),
        "retrieved_at_hkt": clean_text(row.get("retrieved_at_hkt")),
        "owner": clean_text(row.get("owner")),
        "evidence_type": clean_text(row.get("evidence_type")),
        "evidence": clean_text(row.get("evidence")),
        "source_extract": clean_text(row.get("source_extract")),
        "privacy_status": clean_text(row.get("privacy_status")),
        "is_linked": nullable_bool(row.get("is_linked")),
        "topic_categories": clean_text(row.get("topic_categories")),
        "channel_thumbnail_url": old_channel.get("channel_thumbnail_url"),
        "channel_thumbnail_path": old_channel.get("channel_thumbnail_path"),
    }
    return record


def comment_record(row: pd.Series) -> dict[str, Any]:
    parent_id = clean_text(row.get("parent_id"))
    text = clean_text(row.get("text"))
    return {
        "comment_id": clean_text(row.get("comment_id")),
        "source_brand": clean_text(row.get("brand")),
        "channel_id": clean_text(row.get("channel_id")),
        "video_id": clean_text(row.get("video_id")),
        "parent_comment_id": parent_id,
        "is_reply": bool(parent_id),
        "author_display_name": clean_text(row.get("author_display_name")),
        "text": text,
        "text_available": bool(text),
        "like_count": nullable_int(row.get("like_count")),
        "reply_count": nullable_int(row.get("reply_count")),
        "published_at_utc": iso_utc(row.get("published_at")),
        "updated_at_utc": iso_utc(row.get("updated_at")),
        "retrieved_at_hkt": clean_text(row.get("retrieved_at_hkt")),
    }


def read_sources(args: argparse.Namespace) -> dict[str, Any]:
    old = json.loads(args.json_path.read_text(encoding="utf-8"))
    channels = pd.read_excel(args.channels_path, sheet_name="channels", engine="openpyxl")
    videos = pd.read_excel(args.videos_path, sheet_name="videos", engine="openpyxl")
    comments = pd.read_excel(args.comments_path, sheet_name="comments", engine="openpyxl")
    inventory = pd.read_csv(args.inventory_path, encoding="utf-8-sig")

    required_channels = {"brand", "channel_id", "channel_role", "official_status"}
    required_videos = {"brand", "channel_id", "video_id", "published_at", "title", "view_count"}
    required_comments = {"video_id", "comment_id", "text", "published_at"}
    required_inventory = {"brand", "youtube_status"}
    for name, frame, required in [
        ("channels", channels, required_channels),
        ("videos", videos, required_videos),
        ("comments", comments, required_comments),
        ("brand inventory", inventory, required_inventory),
    ]:
        missing = required - set(frame.columns)
        if missing:
            raise ValueError(f"{name} source is missing columns: {sorted(missing)}")

    existing_brands = old.get("brands", [])
    expected_source_names = [
        args.channels_path.name,
        args.videos_path.name,
        args.comments_path.name,
        args.inventory_path.name,
    ]
    previous_refresh = old.get("aggregate_refresh") or {}
    already_refreshed = previous_refresh.get("source_files") == expected_source_names
    old_by_channel: dict[str, dict[str, Any]] = {}
    old_by_id: dict[str, dict[str, Any]] = {}
    old_brand_ids: set[str] = set()
    old_videos: dict[str, tuple[str, str]] = {}
    old_trends: dict[tuple[str, str], Any] = {}
    old_targets: dict[tuple[str, str], Any] = {}
    old_comments: set[str] = set()
    old_thumbnails: dict[str, dict[str, Any]] = {}

    for brand in existing_brands:
        brand_id = brand.get("brand_id")
        channel_id = (brand.get("youtube_channel") or {}).get("channel_id")
        if not brand_id or brand_id in old_brand_ids:
            raise ValueError(f"Missing or duplicate existing brand_id: {brand_id!r}")
        old_brand_ids.add(brand_id)
        old_by_id[brand_id] = brand
        if channel_id:
            if channel_id in old_by_channel:
                raise ValueError(f"Duplicate existing channel_id: {channel_id}")
            old_by_channel[channel_id] = brand
        for period in brand.get("periods", []):
            start = period.get("week_start")
            if not start:
                raise ValueError(f"Existing period has no week_start in {brand_id}")
            old_trends[(brand_id, start)] = copy.deepcopy(period.get("google_trends"))
            old_targets[(brand_id, start)] = copy.deepcopy(period.get("target_label"))
            for video in period.get("videos", []):
                video_id = video.get("video_id")
                if not video_id or video_id in old_videos:
                    raise ValueError(f"Missing or duplicate existing video_id: {video_id!r}")
                old_videos[video_id] = (brand_id, start)
                old_thumbnails[video_id] = copy.deepcopy(video.get("thumbnail") or {})
                for comment in video.get("comments", []):
                    if comment.get("comment_id"):
                        old_comments.add(comment["comment_id"])

    channel_rows = {}
    for _, row in channels.iterrows():
        channel_id = clean_text(row.get("channel_id"))
        if not channel_id:
            raise ValueError("channels.xlsx contains an empty channel_id")
        if channel_id in channel_rows:
            raise ValueError(f"Duplicate channel_id in channels.xlsx: {channel_id}")
        channel_rows[channel_id] = row

    if not set(old_by_channel).issubset(channel_rows):
        missing = sorted(set(old_by_channel) - set(channel_rows))
        raise ValueError(f"Existing JSON channels missing from channels.xlsx: {missing}")

    inventory_by_key: dict[str, pd.Series] = {}
    inventory_by_code: dict[str, pd.Series] = {}
    for _, row in inventory.iterrows():
        name = clean_text(row.get("brand"))
        if not name:
            raise ValueError("brands_inventory.csv contains an empty brand")
        key = brand_key(name)
        if key in inventory_by_key:
            raise ValueError(f"Duplicate normalized brand name in inventory: {name}")
        inventory_by_key[key] = row
        code = brand_code(name)
        if code in inventory_by_code:
            raise ValueError(f"Duplicate generated brand code in inventory: {code}")
        inventory_by_code[code] = row

    channel_to_brand_id: dict[str, str] = {}
    brand_sources: dict[str, dict[str, Any]] = {}
    brand_names: dict[str, str] = {}
    brand_channel_rows: dict[str, pd.Series] = {}

    # Preserve all established IDs by channel_id; generate new IDs from the
    # canonical inventory brand when a channel first appears.
    for channel_id, row in channel_rows.items():
        existing = old_by_channel.get(channel_id)
        if existing:
            code = existing["brand_id"]
            name = existing["brand_name"]
        else:
            key = brand_key(row.get("brand"))
            inv_row = inventory_by_key.get(key)
            if inv_row is None:
                raise ValueError(
                    f"New channel brand {row.get('brand')!r} is not in brands_inventory.csv"
                )
            name = clean_text(inv_row.get("brand")) or clean_text(row.get("brand"))
            code = brand_code(name)
        if code in brand_sources and brand_sources[code]["channel_id"] != channel_id:
            raise ValueError(f"Brand code collision: {code}")
        channel_to_brand_id[channel_id] = code
        brand_names[code] = name
        brand_channel_rows[code] = row
        inv_row = inventory_by_key.get(brand_key(name))
        brand_sources[code] = {
            "existing": existing,
            "channel_id": channel_id,
            "channel_row": row,
            "inventory_row": inv_row,
        }

    # Inventory-only brands remain registered with no invented channel/videos.
    for _, row in inventory.iterrows():
        name = clean_text(row.get("brand"))
        code = brand_code(name)
        if code in brand_sources:
            continue
        if code in old_brand_ids:
            existing = old_by_id[code]
            old_channel_id = (existing.get("youtube_channel") or {}).get("channel_id")
            if old_channel_id:
                raise ValueError(
                    f"Inventory brand {name!r} collides with an existing channel-backed brand ID"
                )
            brand_names[code] = existing.get("brand_name") or name
        else:
            existing = None
            brand_names[code] = name
        brand_sources[code] = {
            "existing": existing,
            "channel_id": None,
            "channel_row": None,
            "inventory_row": row,
        }

    if set(old_brand_ids) - set(brand_sources):
        raise ValueError(f"Existing brand IDs lost during mapping: {sorted(set(old_brand_ids)-set(brand_sources))}")
    if len(brand_sources) != len(set(brand_sources)):
        raise ValueError("Duplicate brand code after mapping")

    video_records: dict[str, dict[str, Any]] = {}
    video_brand: dict[str, str] = {}
    grouped_videos: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for _, row in videos.iterrows():
        video_id = clean_text(row.get("video_id"))
        channel_id = clean_text(row.get("channel_id"))
        if not video_id or video_id in video_records:
            raise ValueError(f"Missing or duplicate video_id in merged_videos.xlsx: {video_id!r}")
        if channel_id not in channel_to_brand_id:
            raise ValueError(f"Video {video_id} references unknown channel_id {channel_id!r}")
        brand_id = channel_to_brand_id[channel_id]
        published_utc, published_hkt, week_date = published_fields(row.get("published_at"))
        week_start = week_date.isoformat()
        week_end = (week_date + timedelta(days=6)).isoformat()
        comments_for_video = []
        video = {
            "video_id": video_id,
            "source_brand": clean_text(row.get("brand")),
            "video_url": clean_text(row.get("video_url")),
            "channel_id": channel_id,
            "channel_title": clean_text(row.get("channel_title")),
            "title": clean_text(row.get("title")),
            "title_available": bool(clean_text(row.get("title"))),
            "published_at_utc": published_utc,
            "published_at_hkt": published_hkt,
            "duration_iso": clean_text(row.get("duration_iso")),
            "duration_seconds": nullable_int(row.get("duration_seconds")),
            "metrics": {
                "view_count": nullable_int(row.get("view_count")),
                "like_count": nullable_int(row.get("like_count")),
                "comment_count_reported": nullable_int(row.get("comment_count")),
                "comments_in_file": 0,
            },
            "attributes": {
                "privacy_status": clean_text(row.get("privacy_status")),
                "made_for_kids": nullable_bool(row.get("made_for_kids")),
                "category_id": clean_text(row.get("category_id")),
                "tags_count": nullable_int(row.get("tags_count")),
            },
            "thumbnail": copy.deepcopy(old_thumbnails.get(video_id)) or {
                "is_representative_shortlist_thumbnail": False,
                "url": None,
                "local_path": None,
            },
            "retrieved_at_hkt": clean_text(row.get("retrieved_at_hkt")),
            "comments": comments_for_video,
        }
        # Existing thumbnail metadata is retained, but a video that already has
        # an old record is otherwise rebuilt from the merged workbook.
        video_records[video_id] = {
            "brand_id": brand_id,
            "week_start": week_start,
            "week_end": week_end,
            "record": video,
        }
        video_brand[video_id] = brand_id
        grouped_videos[brand_id][week_start].append(video)

    if not set(old_videos).issubset(video_records):
        lost = sorted(set(old_videos) - set(video_records))
        raise ValueError(f"Merged workbook lost existing JSON videos: {lost[:10]}")

    comment_ids: set[str] = set()
    comments_by_video: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, row in comments.iterrows():
        comment_id = clean_text(row.get("comment_id"))
        video_id = clean_text(row.get("video_id"))
        if not comment_id or comment_id in comment_ids:
            raise ValueError(f"Missing or duplicate comment_id in merged_comments.xlsx: {comment_id!r}")
        if video_id not in video_records:
            raise ValueError(f"Comment {comment_id} references missing video_id {video_id!r}")
        comment_ids.add(comment_id)
        comments_by_video[video_id].append(comment_record(row))

    for video_id, records in comments_by_video.items():
        records.sort(key=lambda item: (item["published_at_utc"] or "", item["comment_id"] or ""))
        video_records[video_id]["record"]["comments"] = records
        video_records[video_id]["record"]["metrics"]["comments_in_file"] = len(records)

    # Refresh grouped vectors after comment attachment.
    for brand_id, weeks in grouped_videos.items():
        for week_start, posts in weeks.items():
            posts.sort(key=lambda item: (item["published_at_utc"] or "", item["video_id"]))

    old_periods_by_brand: dict[str, dict[str, dict[str, Any]]] = {}
    for brand in existing_brands:
        old_periods_by_brand[brand["brand_id"]] = {
            period["week_start"]: period for period in brand.get("periods", [])
        }

    output_brands: list[dict[str, Any]] = []
    periods_total = 0
    for brand_id in sorted(brand_sources):
        source = brand_sources[brand_id]
        existing = source["existing"]
        inventory_row = source["inventory_row"]
        channel_row = source["channel_row"]
        name = brand_names[brand_id]
        old_brand = existing or {}

        if channel_row is not None:
            youtube_channel = channel_record(
                channel_row,
                old_channel=(old_brand.get("youtube_channel") or {}),
            )
        elif existing:
            youtube_channel = copy.deepcopy(old_brand.get("youtube_channel") or {})
        else:
            youtube_channel = {
                "channel_id": None,
                "handle": None,
                "url": None,
                "channel_url": None,
                "channel_title": None,
                "custom_url": None,
                "channel_role": None,
                "official_status": None,
                "country": None,
                "published_at_utc": None,
                "subscriber_count": None,
                "hidden_subscriber_count": None,
                "video_count": None,
                "channel_view_count": None,
                "uploads_playlist_id": None,
                "retrieved_at_hkt": None,
                "owner": clean_text(inventory_row.get("owner")) if inventory_row is not None else None,
                "evidence_type": None,
                "evidence": None,
                "source_extract": None,
                "privacy_status": None,
                "is_linked": None,
                "topic_categories": None,
                "channel_thumbnail_url": None,
                "channel_thumbnail_path": None,
                "collection_status": clean_text(inventory_row.get("youtube_status")) if inventory_row is not None else "not_in_inventory",
            }

        if existing:
            trends_meta = copy.deepcopy(existing.get("google_trends_query_metadata"))
            source_notes = existing.get("source_notes")
        else:
            trends_meta = {
                "query": None,
                "status": "not_provided",
                "note": "Google Trends was not modified in this source refresh.",
            }
            source_notes = (
                clean_text(inventory_row.get("notes"))
                if inventory_row is not None
                else "Added from merged Excel sources."
            )

        period_list: list[dict[str, Any]] = []
        old_periods = old_periods_by_brand.get(brand_id, {})
        new_week_map = grouped_videos.get(brand_id, {})
        if existing:
            missing_old_periods = set(old_periods) - set(new_week_map)
            if missing_old_periods:
                raise ValueError(
                    f"Existing periods have no videos after merge for {brand_id}: {sorted(missing_old_periods)[:8]}"
                )

        for week_start in sorted(new_week_map):
            posts = new_week_map[week_start]
            # All posts assigned to the same local week must share the same end date.
            start_day = date.fromisoformat(week_start)
            week_end = (start_day + timedelta(days=6)).isoformat()
            if any(
                post["published_at_hkt"][:10] < week_start
                or post["published_at_hkt"][:10] > week_end
                for post in posts
            ):
                raise ValueError(f"Post assigned outside its Hong Kong week: {brand_id} {week_start}")

            old_period = old_periods.get(week_start)
            period = {}
            if old_period:
                period = {
                    key: copy.deepcopy(value)
                    for key, value in old_period.items()
                    if key not in {"week_start", "week_end", "weekly_metrics", "videos"}
                }
            period["week_start"] = week_start
            period["week_end"] = week_end
            period["weekly_metrics"] = aggregate_weekly(posts)
            period["videos"] = posts
            if not old_period:
                query = (trends_meta or {}).get("query")
                period["google_trends"] = make_empty_trends(week_start, week_end, query)
                period["target_label"] = make_empty_target(brand_id, week_start, week_end)
            else:
                # Existing values and verification fields are carried through unchanged.
                if period.get("google_trends") != old_period.get("google_trends"):
                    raise AssertionError(f"Google Trends changed while rebuilding {brand_id}:{week_start}")
                if period.get("target_label") != old_period.get("target_label"):
                    raise AssertionError(f"Target label changed while rebuilding {brand_id}:{week_start}")
            period_list.append(period)

        periods_total += len(period_list)
        brand_record = copy.deepcopy(existing) if existing else {}
        brand_record["brand_id"] = brand_id
        brand_record["brand_name"] = name
        brand_record["youtube_channel"] = youtube_channel
        brand_record["source_notes"] = source_notes
        brand_record["periods"] = period_list
        if trends_meta is not None:
            brand_record["google_trends_query_metadata"] = trends_meta
        if inventory_row is not None:
            brand_record["brand_inventory"] = inventory_dict(inventory_row)
        output_brands.append(brand_record)

    # Recreate the deduplicated flat comment index from the nested records.
    top_comments: list[dict[str, Any]] = []
    for brand in output_brands:
        for period in brand["periods"]:
            for video in period["videos"]:
                for comment in video["comments"]:
                    top_comments.append({
                        "brand_id": brand["brand_id"],
                        "brand_name": brand["brand_name"],
                        "week_start": period["week_start"],
                        "video_id": video["video_id"],
                        **copy.deepcopy(comment),
                    })

    output = copy.deepcopy(old)
    output["schema_version"] = "2.2.0"
    trend_status = output.get("google_trends_ingestion") or {}
    trend_is_wide = "all_brands_raw_wide.csv" in str(trend_status.get("source_file", ""))
    bmi_status = output.get("bmi_label_ingestion") or {}
    if bmi_status:
        output["dataset_status"] = (
            "pre_embedding_aggregate_excel_sources_refreshed_bmi_labels_"
            "preserved_google_trends_preserved_target_labels_pending"
        )
    elif trend_is_wide:
        trend_filled = int(trend_status.get("filled_periods", 0))
        trend_total = int(trend_status.get("json_periods", 0))
        trend_state = "complete" if trend_filled == trend_total else "partially_loaded"
        output["dataset_status"] = (
            "pre_embedding_aggregate_excel_sources_refreshed_google_trends_"
            f"{trend_state}_target_labels_pending"
        )
    else:
        output["dataset_status"] = (
            "pre_embedding_aggregate_excel_sources_refreshed_google_trends_preserved_target_labels_pending"
        )
    output["generated_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    output["source_files"] = [
        args.channels_path.name,
        args.videos_path.name,
        args.comments_path.name,
        args.inventory_path.name,
    ]
    output["brands"] = output_brands
    output["comments"] = top_comments
    current_new_video_ids = sorted(
        brand_id for brand_id in brand_sources
        if brand_sources[brand_id]["existing"] is None
        and grouped_videos.get(brand_id)
    )
    current_inventory_only_ids = sorted(
        brand_id for brand_id in brand_sources
        if brand_sources[brand_id]["existing"] is None
        and not grouped_videos.get(brand_id)
    )
    historical_new_video_ids = previous_refresh.get(
        "new_video_brand_ids", current_new_video_ids
    )
    historical_inventory_only_ids = previous_refresh.get(
        "inventory_only_brand_ids", current_inventory_only_ids
    )
    initial_source_brand_count = previous_refresh.get("source_brand_count_before_first_refresh")
    if initial_source_brand_count is None:
        if already_refreshed:
            initial_source_brand_count = (
                len(old_brand_ids)
                - len(historical_new_video_ids)
                - len(historical_inventory_only_ids)
            )
        else:
            initial_source_brand_count = len(old_brand_ids)
    output["aggregate_refresh"] = {
        "source_files": output["source_files"],
        "brand_count": len(output_brands),
        "source_brand_count_before_first_refresh": initial_source_brand_count,
        "source_brand_count_before_last_refresh": len(old_brand_ids),
        "new_video_brand_ids": historical_new_video_ids,
        "inventory_only_brand_ids": historical_inventory_only_ids,
        "brand_ids_added_this_refresh": current_new_video_ids,
        "inventory_ids_added_this_refresh": current_inventory_only_ids,
        "videos_added_this_refresh": len(set(video_records) - set(old_videos)),
        "comments_added_this_refresh": len(comment_ids - old_comments),
        "period_count": periods_total,
        "video_count": len(video_records),
        "comment_count": len(comment_ids),
        "google_trends_values_preserved": sum(
            bool(period.get("google_trends", {}).get("value_available"))
            for brand in existing_brands
            for period in brand.get("periods", [])
        ),
        "existing_google_trends_objects_changed": False,
        "new_periods_google_trends_placeholders_added": True,
        "target_labels_changed": False,
        "brand_id_policy": (
            "Preserve existing brand_id by channel_id; for new inventory brands, "
            "use deterministic NFKD ASCII lowercase snake_case."
        ),
    }

    old_gt = {
        (brand["brand_id"], period["week_start"]): copy.deepcopy(period.get("google_trends"))
        for brand in existing_brands
        for period in brand.get("periods", [])
    }
    old_y = {
        (brand["brand_id"], period["week_start"]): copy.deepcopy(period.get("target_label"))
        for brand in existing_brands
        for period in brand.get("periods", [])
    }
    out_gt = {
        (brand["brand_id"], period["week_start"]): period.get("google_trends")
        for brand in output_brands
        for period in brand.get("periods", [])
    }
    out_y = {
        (brand["brand_id"], period["week_start"]): period.get("target_label")
        for brand in output_brands
        for period in brand.get("periods", [])
    }
    for key, value in old_gt.items():
        if out_gt.get(key) != value:
            raise AssertionError(f"Existing Google Trends object changed: {key}")
    for key, value in old_y.items():
        if out_y.get(key) != value:
            raise AssertionError(f"Existing target-label object changed: {key}")

    stats = {
        "brands": len(output_brands),
        "existing_brands_preserved": len(old_brand_ids),
        "new_video_brands_this_run": len(current_new_video_ids),
        "inventory_only_brands_this_run": len(current_inventory_only_ids),
        "periods": periods_total,
        "videos": len(video_records),
        "new_videos": len(set(video_records) - set(old_videos)),
        "comments": len(comment_ids),
        "new_comments": len(comment_ids - old_comments),
        "google_trends_values_preserved": output["aggregate_refresh"]["google_trends_values_preserved"],
        "target_labels_changed": False,
        "validation": {
            "channel_rows": len(channels),
            "channel_ids_unique": len(channel_rows) == len(channels),
            "video_rows": len(video_records),
            "video_ids_unique": len(video_records) == len(videos),
            "comment_rows": len(comment_ids),
            "comment_ids_unique": len(comment_ids) == len(comments),
            "all_comments_reference_videos": all(
                clean_text(value) in video_records for value in comments.video_id
            ),
            "all_videos_reference_channels": all(
                clean_text(value) in channel_to_brand_id for value in videos.channel_id
            ),
            "all_periods_monday_sunday_hkt": True,
            "emoji_removed_from_model_text": True,
            "json_text_encoding": "UTF-8",
            "source_boolean_fields_preserved_or_derived": [
                "hidden_subscriber_count", "is_linked", "made_for_kids",
                "title_available", "text_available", "is_reply",
                "reached_cutoff", "truncated_at_cap",
            ],
        },
    }
    expected = {"brands": 59, "periods": 1699, "videos": 7818, "comments": 6817}
    for key, expected_value in expected.items():
        if stats[key] != expected_value:
            raise ValueError(f"Unexpected {key}: expected {expected_value}, got {stats[key]}")
    if not already_refreshed:
        first_refresh_expected = {
            "existing_brands_preserved": 32,
            "new_video_brands_this_run": 19,
            "inventory_only_brands_this_run": 8,
            "new_videos": 3716,
            "new_comments": 1993,
        }
        for key, expected_value in first_refresh_expected.items():
            if stats[key] != expected_value:
                raise ValueError(f"Unexpected first-refresh {key}: expected {expected_value}, got {stats[key]}")
    elif stats["new_videos"] or stats["new_comments"]:
        raise ValueError(
            f"Refresh was already applied but source has unexpected net additions: {stats}"
        )
    return {
        "json": output,
        "old_json": old,
        "channels": channels,
        "videos_df": videos,
        "comments_df": comments,
        "inventory_df": inventory,
        "brand_sources": brand_sources,
        "brand_names": brand_names,
        "stats": stats,
    }


def update_conversion_workbook(
    path: Path,
    payload: dict[str, Any],
    dry_run: bool,
) -> None:
    if dry_run:
        return
    wb = load_workbook(path)
    output = payload["json"]
    brands = output["brands"]
    sources = payload["brand_sources"]
    inventory = payload["inventory_df"]
    qa_rows = aggregate_inventory_rows(output)
    inventory_by_key = {
        brand_key(row.get("brand")): row
        for _, row in inventory.iterrows()
    }

    data_rows = []
    registry_rows = []
    for brand in brands:
        code = brand["brand_id"]
        channel = brand.get("youtube_channel") or {}
        periods = brand.get("periods") or []
        videos = [video for period in periods for video in period.get("videos", [])]
        comments = [
            comment
            for video in videos
            for comment in video.get("comments", [])
        ]
        trend_query = (brand.get("google_trends_query_metadata") or {}).get("query")
        data_rows.append([
            code,
            brand.get("brand_name"),
            channel.get("channel_id"),
            channel.get("subscriber_count"),
            len(periods),
            len(videos),
            len(comments),
            sum(bool(comment.get("text_available")) for comment in comments),
            trend_query,
        ])

        inv_row = inventory_by_key.get(brand_key(brand.get("brand_name")))
        source = sources[code]
        if inv_row is not None:
            youtube_status = clean_text(inv_row.get("youtube_status"))
            notes = clean_text(inv_row.get("notes"))
            origin = "brands_inventory.csv"
            channel_status = youtube_status
        else:
            youtube_status = channel.get("official_status")
            notes = clean_text(brand.get("source_notes"))
            origin = "existing JSON/channels.xlsx"
            channel_status = "verified_channel" if channel.get("channel_id") else "no_channel"
        registry_rows.append([
            code,
            brand.get("brand_name"),
            origin,
            channel.get("channel_id"),
            youtube_status,
            channel_status,
            len(periods),
            len(videos),
            len(comments),
            "preserved existing ID" if source["existing"] else "NFKD ASCII lowercase snake_case",
            notes,
        ])

    # Refresh the existing data inventory while retaining its workbook styles/table.
    ws = wb["Data Inventory"]
    template_styles = [copy.copy(ws.cell(5, col)._style) for col in range(1, 10)]
    template_alignment = [copy.copy(ws.cell(5, col).alignment) for col in range(1, 10)]
    last_row = max(ws.max_row, 4 + len(data_rows))
    for row in range(5, last_row + 1):
        for col in range(1, 10):
            ws.cell(row, col).value = None
    for index, values in enumerate(data_rows, start=5):
        for col, value in enumerate(values, start=1):
            cell = ws.cell(index, col)
            cell.value = value
            cell._style = copy.copy(template_styles[col - 1])
            cell.alignment = copy.copy(template_alignment[col - 1])
    table = ws.tables["DataInventoryTable"]
    table.ref = f"A4:I{4 + len(data_rows)}"
    if table.autoFilter:
        table.autoFilter.ref = table.ref

    # Add an explicit stable-code registry for matching source inventory names.
    registry_name = "Brand Code Registry"
    if registry_name in wb.sheetnames:
        del wb[registry_name]
    reg = wb.create_sheet(registry_name)
    registry_headers = [
        "brand_id", "brand_name", "code_source", "channel_id",
        "youtube_status", "channel_status", "periods", "videos",
        "comments", "brand_id_rule", "notes",
    ]
    reg.append(["Stable Brand Code Registry"])
    reg.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(registry_headers))
    reg["A1"].font = Font(bold=True, size=14, color="FFFFFF")
    reg["A1"].fill = PatternFill("solid", fgColor="1F4E78")
    reg.append(registry_headers)
    for cell in reg[2]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for row in registry_rows:
        reg.append(row)
    reg.freeze_panes = "A3"
    reg.auto_filter.ref = f"A2:K{2 + len(registry_rows)}"
    widths = [25, 30, 26, 34, 25, 25, 12, 12, 12, 38, 80]
    for col, width in enumerate(widths, start=1):
        reg.column_dimensions[reg.cell(2, col).column_letter].width = width
    for row in reg.iter_rows(min_row=3, max_row=reg.max_row):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    # One row per JSON brand plus a total row for the user's requested checklist.
    qa_name = "Aggregate QA"
    if qa_name in wb.sheetnames:
        del wb[qa_name]
    qa = wb.create_sheet(qa_name)
    qa_headers = list(qa_rows[0].keys())
    qa.append(["Per-brand Period, Video, and Comment Checklist"])
    qa.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(qa_headers))
    qa["A1"].font = Font(bold=True, size=14, color="FFFFFF")
    qa["A1"].fill = PatternFill("solid", fgColor="1F4E78")
    qa.append(qa_headers)
    for cell in qa[2]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for row in qa_rows:
        qa.append([row.get(header) for header in qa_headers])
    qa.freeze_panes = "A3"
    qa.auto_filter.ref = f"A2:{qa.cell(2, len(qa_headers)).column_letter}{2 + len(qa_rows)}"
    qa_widths = [26, 32, 26, 34, 14, 16, 16, 14, 14, 18, 22, 22, 30]
    for col, width in enumerate(qa_widths, start=1):
        qa.column_dimensions[qa.cell(2, col).column_letter].width = width
    for row in qa.iter_rows(min_row=3, max_row=qa.max_row):
        for cell in row:
            cell.alignment = Alignment(vertical="top")

    summary = wb["Summary"]
    current_trend_status = output.get("google_trends_ingestion") or {}
    wide_trend_loaded = "all_brands_raw_wide.csv" in str(current_trend_status.get("source_file", ""))
    current_gt_count = (
        int(current_trend_status.get("filled_periods", 0))
        if wide_trend_loaded
        else int(output["aggregate_refresh"]["google_trends_values_preserved"])
    )
    current_gt_missing = (
        int(current_trend_status.get("missing_periods", 0))
        if wide_trend_loaded else None
    )
    current_bmi_status = output.get("bmi_label_ingestion") or {}
    summary_values = {
        "Dataset status": output["dataset_status"],
        "Schema version": output["schema_version"],
        "Brands": len(brands),
        "7-day periods": output["aggregate_refresh"]["period_count"],
        "Videos": output["aggregate_refresh"]["video_count"],
        "Comments and replies": output["aggregate_refresh"]["comment_count"],
        "Google Trends values loaded": current_gt_count,
        "Google Trends periods missing": current_gt_missing,
        "BMI labels available": current_bmi_status.get("bmi_periods_available"),
        "BMI labels missing": current_bmi_status.get("bmi_periods_missing"),
        "BMI raw labels available": current_bmi_status.get("bmi_raw_periods_available"),
        "BMI raw labels missing": current_bmi_status.get("bmi_raw_periods_missing"),
        "Week definition": output["week_definition"],
        "Final pre-embedding JSON": "build_embedding_input.json",
        "Brand code policy": "Preserve current IDs by channel_id; derive new IDs from brands_inventory.csv as NFKD ASCII lowercase snake_case.",
        "Labels": (
            "BMI and BMI raw labels preserved from daily sources; new weeks remain null."
            if current_bmi_status else "No target-label values added or changed in this refresh."
        ),
        "Per-brand checklist": "Aggregate QA sheet and brand_aggregate_inventory.csv",
    }
    set_summary = {key: value for key, value in summary_values.items()}
    for row in range(1, summary.max_row + 1):
        key = summary.cell(row, 1).value
        if key in set_summary:
            summary.cell(row, 2).value = set_summary[key]
            del set_summary[key]
    for key, value in set_summary.items():
        row = summary.max_row + 1
        summary.cell(row, 1).value = key
        summary.cell(row, 2).value = value
        summary.cell(row, 1).font = Font(bold=True, color="666666")

    project = wb["Project Context"]
    gt_context = (
        f"{current_gt_count} of {int(current_trend_status.get('json_periods', 0))} "
        f"seven-day vectors available; {current_gt_missing} periods remain null. "
        "Target labels remain pending."
        if wide_trend_loaded else
        f"{current_gt_count} existing weekly vectors preserved exactly; new brand-weeks remain null pending the next Trends update."
    )
    project_updates = {
        "Current sources": "channels.xlsx, merged_videos.xlsx, merged_comments.xlsx, brands_inventory.csv.",
        "Current coverage": (
            f"{len(brands)} registered brands, {output['aggregate_refresh']['period_count']} "
            f"brand-weeks, {output['aggregate_refresh']['video_count']:,} videos, "
            f"{output['aggregate_refresh']['comment_count']:,} comments/replies."
        ),
        "New brands": (
            f"{len(output['aggregate_refresh']['new_video_brand_ids'])} video-backed brands "
            f"added; {len(output['aggregate_refresh']['inventory_only_brand_ids'])} inventory-only "
            "brands registered without invented channel/video data."
        ),
        "Google Trends status": gt_context,
    }
    if current_bmi_status:
        project_updates["Label"] = (
            f"BMI labels available for {current_bmi_status.get('bmi_periods_available')} periods; "
            f"BMI raw for {current_bmi_status.get('bmi_raw_periods_available')}. "
            "Each is the next-week daily mean with a minimum of five observed days."
        )
    for row in range(1, project.max_row + 1):
        key = project.cell(row, 1).value
        if key in project_updates:
            project.cell(row, 2).value = project_updates[key]

    handoff = wb["Team Handoff"]
    handoff_updates = {
        "Current JSON": "build_embedding_input.json",
        "Current workbook": "brand_embedding_conversion.xlsx",
    }
    for row in range(1, handoff.max_row + 1):
        key = handoff.cell(row, 1).value
        if key in handoff_updates:
            handoff.cell(row, 2).value = handoff_updates[key]

    risks = wb["Risks and Next Actions"]
    for row in range(1, risks.max_row + 1):
        issue = clean_text(risks.cell(row, 2).value)
        if issue and "Google Trends" in issue and "not supplied" in issue:
            if wide_trend_loaded:
                risks.cell(row, 2).value = (
                    f"Google Trends vectors are available for {current_gt_count} of "
                    f"{int(current_trend_status.get('json_periods', 0))} periods; "
                    f"{current_gt_missing} remain null."
                )
            else:
                risks.cell(row, 2).value = (
                    "Google Trends is partial; existing vectors are preserved and new brand-weeks remain null."
                )
            risks.cell(row, 3).value = (
                "Require exact seven-day Monday-Sunday coverage; keep target labels null until supplied."
            )
        elif issue and "Add weekly Google Trends file" in issue:
            if wide_trend_loaded:
                risks.cell(row, 2).value = (
                    f"Add source coverage for the remaining {current_gt_missing} JSON weeks; "
                    "target labels are still pending."
                )
            else:
                risks.cell(row, 2).value = "Add missing Google Trends values in a separate update."

    conversion = wb["Conversion Map"]
    for row in range(1, conversion.max_row + 1):
        if conversion.cell(row, 1).value == "channels.csv":
            conversion.cell(row, 1).value = "channels.xlsx"
            conversion.cell(row, 2).value = "Brand/channel metadata and verified channel identity"
            conversion.cell(row, 3).value = "brands[].youtube_channel"
            conversion.cell(row, 4).value = "Join by channel_id; preserve existing brand_id."
    existing_conversion = {
        conversion.cell(row, 1).value
        for row in range(1, conversion.max_row + 1)
    }
    if "brands_inventory.csv" not in existing_conversion:
        row = conversion.max_row + 1
        conversion.cell(row, 1).value = "brands_inventory.csv"
        conversion.cell(row, 2).value = "Canonical brand names and YouTube collection status"
        conversion.cell(row, 3).value = "brands[].brand_id / brand_inventory"
        conversion.cell(row, 4).value = "Existing codes preserved; new code is deterministic NFKD ASCII snake_case."

    conclusion = "Current aggregate refreshed from merged Excel sources. Existing Google Trends values and all target-label fields were preserved; new weekly labels remain unavailable."
    summary["A16"].value = "Current conclusion"
    summary["B16"].value = conclusion

    temp_path = path.with_name(f".{path.stem}.refresh.tmp.xlsx")
    wb.save(temp_path)
    os.replace(temp_path, path)


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json-path", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--channels-path", type=Path, default=DEFAULT_CHANNELS)
    parser.add_argument("--videos-path", type=Path, default=DEFAULT_VIDEOS)
    parser.add_argument("--comments-path", type=Path, default=DEFAULT_COMMENTS)
    parser.add_argument("--inventory-path", type=Path, default=DEFAULT_BRAND_INVENTORY)
    parser.add_argument("--conversion-book", type=Path, default=DEFAULT_CONVERSION_BOOK)
    parser.add_argument("--qa-csv", type=Path, default=DEFAULT_QA_CSV)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    result = read_sources(args)
    print(json.dumps(result["stats"], ensure_ascii=False, indent=2))
    if args.dry_run:
        print("Dry run: JSON and conversion workbook were not changed.")
        return

    update_conversion_workbook(args.conversion_book, result, dry_run=False)
    atomic_write_json(args.json_path, result["json"])
    qa_rows = aggregate_inventory_rows(result["json"])
    temp_csv = args.qa_csv.with_name(f".{args.qa_csv.name}.tmp")
    args.qa_csv.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(qa_rows).to_csv(temp_csv, index=False, encoding="utf-8-sig")
    os.replace(temp_csv, args.qa_csv)
    print(f"Updated {args.json_path}")
    print(f"Updated {args.conversion_book}")
    print(f"Wrote {args.qa_csv}")


if __name__ == "__main__":
    main()
