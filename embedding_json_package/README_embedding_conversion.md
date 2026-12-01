# Brand Momentum Pre-Embedding Aggregate

`build_embedding_input.json` is the aggregate consumed by the weekly encoder.
The JSON hierarchy is:

```text
brands[]
  brand_id                 # stable snake_case code
  brand_name
  youtube_channel
  periods[]
    week_start             # Monday in Asia/Hong_Kong
    week_end               # Sunday in Asia/Hong_Kong
    google_trends.value    # seven daily scores, Monday through Sunday
    target_label           # remains null until labels are supplied
    weekly_metrics
    videos[]
      metrics
      attributes
      comments[]
comments[]                  # flat index of the nested comments
```

## Refresh the JSON from the Excel sources

From this folder:

```bash
python sync_excel_sources.py --dry-run
python sync_excel_sources.py
```

The sync joins channels by `channel_id`, videos by their channel and HKT
publication week, and comments by `video_id`. Existing brand IDs and existing
Google Trends and target-label objects are preserved. New inventory-only brands
receive deterministic codes and remain empty when no channel/video data exists.
The sync checks unique IDs, complete joins, and expected aggregate counts before
writing.

## Attach weekly Google Trends vectors

The daily wide-form Trends source is
`../trend/all_brands_raw_wide.csv`. To preview coverage:

```bash
python attach_wide_google_trends.py --dry-run
```

To apply it:

```bash
python attach_wide_google_trends.py
```

For each JSON week, `google_trends.value` is populated only if all seven dates
from `week_start` through `week_end` exist and have numeric values. The vector
is ordered Monday to Sunday. Incomplete/out-of-range weeks remain `null`; no
partial vectors or values are invented. Target labels are not changed.
Coverage is written to `../trend/all_brands_raw_wide_inventory.csv`, and the
conversion workbook summary is updated.

## Add BMI/BMI-raw target labels

For an input period ending on Sunday `t`, each target uses daily source values
from `t+1` through `t+7`. BMI and raw BMI are averaged independently. A label is
available only when at least five of the seven daily values are finite;
otherwise that label remains null.

```bash
python attach_bmi_labels.py --dry-run
python attach_bmi_labels.py
```

The JSON stores the targets separately at `periods[].target_label.bmi` and
`periods[].target_label.bmi_raw`. Each label includes its value, target dates,
observed-day count, source column, and availability status. The prior null
Google Trends target placeholder remains under
`target_label.google_trends_t_plus_1`; the Google Trends input vector is not
changed. Per-brand coverage is written to
`../trend/bmi_label_coverage_inventory.csv`.

## Text and missing-data conventions

- Text is Unicode NFC and UTF-8; emoji, control/formatting, surrogate,
  private-use, and unassigned code points are removed.
- Multilingual letters remain. Empty/deleted text has an availability flag.
- Missing metrics remain `null` at item level; they are not fabricated as zero.
- IDs and URLs are retained for joins/provenance, not treated as ordinary model
  features.

The current aggregate has 59 brands, 1,699 brand-weeks, 7,818 videos, and
6,817 comments. The Trends source has complete seven-day vectors for 1,676
weeks; 23 weeks remain blank. BMI labels are available for 898 periods and
BMI-raw labels for 768 periods under the five-day threshold.
