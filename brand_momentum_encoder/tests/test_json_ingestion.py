import json
from pathlib import Path

from brand_encoder.ingestion import ingest_embedding_json


def test_aggregated_json_flattens_to_canonical_tables(tmp_path: Path) -> None:
    source = tmp_path / "input.json"
    source.write_text(json.dumps({
        "brands": [{
            "brand_id": "sample_brand",
            "brand_name": "Sample Brand",
            "youtube_channel": {"subscriber_count": 42},
            "google_trends": {"locked_query": "Sample Brand", "status": "pass"},
            "periods": [{
                "week_start": "2025-01-06",
                "videos": [{
                    "video_id": "video-1",
                    "title": "A title",
                    "published_at_utc": "2025-01-08T12:00:00Z",
                    "retrieved_at_hkt": "2026-01-01 12:00:00 HKT",
                    "metrics": {"view_count": 100, "like_count": 4, "comment_count_reported": 2},
                    "thumbnail": {"local_path": "/not/available.jpg"},
                    "comments": [{
                        "comment_id": "comment-1",
                        "parent_comment_id": None,
                        "text": "A comment",
                        "like_count": 12,
                        "published_at_utc": "2025-01-09T12:00:00Z",
                    }],
                }],
            }],
        }],
    }), encoding="utf-8")

    tables = ingest_embedding_json(source)

    assert len(tables["brands"]) == 1
    assert len(tables["posts"]) == 1
    assert tables["posts"].iloc[0]["brand_id"] == "sample_brand"
    assert tables["posts"].iloc[0]["measurement_at"] == "2026-01-01 12:00:00+08:00"
    assert len(tables["images"]) == 1
    assert len(tables["comments"]) == 1
    # The JSON has a Trends query, not a numeric observation: never fabricate it.
    assert tables["trends"].empty
    # Current comment likes are not historical observations.
    assert tables["comments"].iloc[0]["likes"] is None


def test_observed_trends_values_are_ingested(tmp_path: Path) -> None:
    source = tmp_path / "input.json"
    source.write_text(json.dumps({
        "brands": [{
            "brand_id": "sample_brand",
            "brand_name": "Sample Brand",
            "periods": [{
                "week_start": "2025-01-06",
                "week_end": "2025-01-12",
                "google_trends": {
                    "query": "Sample Brand",
                    "value_available": True,
                    "value": [10.0, None, 30.0],
                    "value_dates": ["2025-01-06", "2025-01-07", "2025-01-08"],
                    "geo": None,
                },
                "videos": [],
            }, {
                "week_start": "2025-01-13",
                "google_trends": {"query": "Sample Brand", "value_available": False, "value": None},
                "videos": [],
            }],
        }],
    }), encoding="utf-8")

    tables = ingest_embedding_json(source)

    trends = tables["trends"]
    # Missing daily values and unavailable periods are skipped, not fabricated.
    assert len(trends) == 2
    assert trends.iloc[0]["date"] == "2025-01-06"
    assert trends.iloc[0]["google_trends"] == 10.0
    assert trends.iloc[1]["date"] == "2025-01-08"
    assert trends.iloc[1]["google_trends"] == 30.0
    assert trends.iloc[0]["query"] == "Sample Brand"


def test_scalar_trends_value_uses_week_start(tmp_path: Path) -> None:
    source = tmp_path / "input.json"
    source.write_text(json.dumps({
        "brands": [{
            "brand_id": "sample_brand",
            "periods": [{
                "week_start": "2025-01-06",
                "google_trends": {"value_available": True, "value": 42.5, "query": "Sample Brand"},
                "videos": [],
            }],
        }],
    }), encoding="utf-8")

    trends = ingest_embedding_json(source)["trends"]
    assert len(trends) == 1
    assert trends.iloc[0]["date"] == "2025-01-06"
    assert trends.iloc[0]["google_trends"] == 42.5


def test_bmi_labels_are_ingested_per_period(tmp_path: Path) -> None:
    source = tmp_path / "input.json"
    source.write_text(json.dumps({
        "brands": [{
            "brand_id": "sample_brand",
            "periods": [
                {   # labelled week with no videos at all
                    "week_start": "2025-01-06", "week_end": "2025-01-12", "videos": [],
                    "target_label": {
                        "bmi": {"value": 101.5, "value_available": True, "target_period_start": "2025-01-13"},
                        "bmi_raw": {"value": None, "value_available": False, "target_period_start": "2025-01-13"},
                    },
                },
                {   # an unavailable flag wins over a stale numeric value
                    "week_start": "2025-01-13", "week_end": "2025-01-19", "videos": [],
                    "target_label": {"bmi": {"value": 5.0, "value_available": False}},
                },
                {   # no target_label at all: still one (empty) row so coverage is auditable
                    "week_start": "2025-01-20", "week_end": "2025-01-26", "videos": [],
                },
            ],
        }],
    }), encoding="utf-8")

    labels = ingest_embedding_json(source)["labels"]

    assert list(labels.input_week_start) == ["2025-01-06", "2025-01-13", "2025-01-20"]
    assert labels.loc[0, "bmi"] == 101.5 and labels.loc[0, "bmi_available"] == 1
    assert labels["bmi_raw"].isna().all()
    assert labels.loc[1, "bmi"] != labels.loc[1, "bmi"]  # NaN, not 5.0
    assert labels.loc[0, "target_period"] == "2025-01-13"
    assert labels.loc[2, "target_period"] == "2025-01-27"  # week_end + 1 day
    assert labels["bmi"].dtype == "float64"
