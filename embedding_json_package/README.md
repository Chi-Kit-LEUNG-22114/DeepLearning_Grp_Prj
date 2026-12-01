# Brand Momentum Pre-Embedding JSON

## Purpose

`build_embedding_input.json` is the canonical, hierarchical source for the
brand-week encoder and later transfer-learning workflow. It contains brand and
YouTube channel metadata, videos grouped into Hong Kong weeks, comments nested
under their videos, daily Google Trends input vectors, and two future BMI target
labels.

The JSON is UTF-8 (`ensure_ascii=False`). Text is NFC-normalized; emoji,
format/control characters, surrogates, private-use, and unassigned code points
are removed. Missing source metrics remain `null`, not fabricated zeroes.

## Current aggregate

- Schema version: `2.2.0`
- Brands registered: **59**
  - 32 previously existing brand IDs retained.
  - 19 new brands with video data.
  - 8 inventory-only brands without a verified YouTube channel or video rows.
- Brand-week records: **1,699**
- Videos: **7,818**
- Comments/replies: **6,817** (6,468 have non-empty text)
- Source and coverage checklist: `brand_aggregate_inventory.csv`
- Brand code and collection-status tracker: `brand_embedding_conversion.xlsx`
  (`Brand Code Registry` and `Aggregate QA` sheets)

`brand_id` is the stable grouping/code key. Existing codes are retained by
`channel_id`; new inventory brands use a deterministic normalized snake_case
code. Inventory-only brands have `periods: []`; they are not given invented
channel or social records.

## Structure and weekly assignment

```text
brands[]
  brand_id
  brand_name
  youtube_channel
  brand_inventory                  # source inventory metadata, when available
  periods[]
    week_start                     # Monday, Asia/Hong_Kong
    week_end                       # Sunday, Asia/Hong_Kong
    google_trends
    target_label
    weekly_metrics
    videos[]
      metrics
      attributes
      thumbnail
      comments[]
comments[]                         # flat encoding/index view of nested comments
```

Each period is exactly seven days, Monday through Sunday. A video is assigned
using its `published_at` timestamp converted to `Asia/Hong_Kong`. This JSON is
sparse: it contains observed video weeks, not every intervening no-video week.
Video and comment IDs are the authoritative join keys; channel IDs identify
brands.

`weekly_metrics` contains video count, summed views/likes/reported comments,
and the number of comments captured in the file. Item-level video metrics are
stored under `videos[].metrics`: `view_count`, `like_count`,
`comment_count_reported`, and `comments_in_file`. Video attributes include
duration, privacy, `made_for_kids`, category, and tag count. The source
workbook has no share-count or impressions column; no such values are invented.
Missing counts stay null. Source checks such as `hidden_subscriber_count`,
`is_linked`, `made_for_kids`, `title_available`, `text_available`,
`is_reply`, `reached_cutoff`, and `truncated_at_cap` remain Boolean or null.

Comments are stored both under their video and in the top-level `comments[]`
index. Both views carry the source brand/channel/video IDs and comment fields.
The index is regenerated from the nested comments to keep them consistent.

## Google Trends input

`periods[].google_trends.value` is a **seven-number vector** ordered from the
period's Monday through Sunday. It is input data for that same period, not the
BMI target. The current source,
`../trend/all_brands_raw_wide.csv`, has 59 matched brand columns and daily rows
from 2023-11-15 through 2026-11-15.

- Complete seven-day vectors: **1,676 / 1,699 periods**
- Unavailable weeks remain `value: null`, `value_available: false`.
- No partial-week vectors are created.
- Coverage inventory: `../trend/all_brands_raw_wide_inventory.csv`

`google_trends_ingestion` and each period's `data_status`, source column, and
available/missing-day counts document this coverage.

## BMI target labels

For an input week ending on date `t`, the target window is the following
Monday–Sunday week: **`t+1` through `t+7`, inclusive**. The labels are separate
scalar values:

- `periods[].target_label.bmi.value`: arithmetic mean of daily values from
  `trend/brand_momentum_index_daily_wide.csv`.
- `periods[].target_label.bmi_raw.value`: arithmetic mean from
  `trend/brand_momentum_index_raw_daily_wide.csv`.

Each label includes its own `value_available`, target dates, source column,
observed-day count, and status. Each label is calculated independently. At
least **5 of the 7** daily values must be finite; when fewer than five are
available, that label stays null. The existing null Google Trends target
placeholder is retained separately at
`periods[].target_label.google_trends_t_plus_1`.

Current label coverage:

- BMI: **898 available**, 801 missing
- BMI raw: **768 available**, 931 missing
- Label coverage inventory: `../trend/bmi_label_coverage_inventory.csv`
- Target values are labels, not input-period features; no Google Trends input
  vectors are overwritten by BMI processing.

## Repeatable refresh scripts

Run from this folder. Each script supports `--dry-run`.

```bash
# Rebuild the aggregate from current channel/video/comment workbooks
python sync_excel_sources.py --dry-run
python sync_excel_sources.py

# Attach/update same-week seven-day Google Trends input vectors
python attach_wide_google_trends.py --dry-run
python attach_wide_google_trends.py

# Calculate next-week BMI and BMI-raw scalar labels
python attach_bmi_labels.py --dry-run
python attach_bmi_labels.py
```

## Optional: densify to every brand-week (recommended for training)

`periods[]` only exists for weeks with at least one video (1,699 of 9,322 brand-weeks), and the two
attach scripts above only fill periods that already exist. So 80 % of the Trends inputs and BMI
labels available in the daily CSVs never reach the encoder, and Trends lag/rolling features are
mostly missing. `densify_periods.py` is **non-destructive**: it writes a separate file, adds the
empty no-video weeks, then runs the two attach scripts on that copy (their workbook and inventory
side effects go to temporary files).

```bash
python densify_periods.py --dry-run      # report only
python densify_periods.py                # writes build_embedding_input_dense.json
```

| | `build_embedding_input.json` | `build_embedding_input_dense.json` |
|---|---:|---:|
| periods | 1,699 | 9,322 |
| periods with videos | 1,699 | 1,699 (unchanged) |
| Google Trends vectors | 1,676 | 9,099 |
| `bmi` labels | 898 | 4,555 |
| `bmi_raw` labels | 768 | 4,650 |

Existing periods are copied unchanged; added weeks have `videos: []` and zero video counts (true for
a week with no video), and no value is invented. Use the dense file with
`python run_all.py --input-json ../embedding_json_package/build_embedding_input_dense.json` in
`brand_momentum_encoder/`. Note: `bmi` and `bmi_raw` come from different CSVs that cover different
brand cohorts (30 brands each, one brand in common).

### Current generated artifact

`build_embedding_input_dense.json` has been generated from the sparse source. Its latest verified
coverage is 9,322 brand-weeks, 9,099 Google Trends vectors, 4,555 available `bmi` labels, and
4,650 available `bmi_raw` labels. The original `build_embedding_input.json`, workbook, and source
inventory files are left unchanged by `densify_periods.py`.

For a no-video week, the period is still a valid sample: `videos` is empty and video counts are
zero, while the Trends vector and BMI label are retained when their sources provide them. In the
encoder/model table, only post-derived inputs are zero for such a week; modality availability flags
are 0. The row is not zero-filled as a whole. The transfer loader then cleans the label and inputs
together according to its documented missingness rules.

The label script preserves existing Google Trends objects and validates that
each input period is a non-overlapping Monday–Sunday week. The Excel sync keeps
previously attached Trends and BMI labels for existing brand-weeks; newly added
weeks start with null placeholders until the corresponding daily sources are
processed.
