# Brand Momentum Weekly Encoder

This pipeline turns `../embedding_json_package/build_embedding_input.json` (or its densified
variant) into **one supervised table**: one row per brand × Monday-start week holding that week's
fixed-width input vector `x` **and** its labels `y` (`bmi`, `bmi_raw`). It encodes titles and
comments with BGE-M3, titles with CLIP's text tower, and available thumbnails with CLIP's image
tower; CLIP and BGE blocks are pooled and reduced separately and only then concatenated.

## End-to-end workflow

```bash
cd ../brand_momentum_encoder
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
python run_all.py                       # the JSON configured in config/pipeline.yaml
# or, with the densified JSON (recommended, see below):
python run_all.py --input-json ../embedding_json_package/build_embedding_input_dense.json
```

The first embedding run downloads BGE-M3 and CLIP. Set `models.offline: true` and provide the
weights locally for offline use. Stages 01-10 run in order; each can also be run alone with
`--config config/pipeline.yaml`.

### Use the densified JSON

The aggregate JSON only contains weeks in which a brand published a video, so only ~18 % of
brand-weeks carry Google Trends inputs and BMI labels, and the lag/rolling Trends features are
mostly missing. The daily Trends/BMI CSVs cover almost every brand-week.
`../embedding_json_package/densify_periods.py` adds the empty weeks (without touching the original
file) and fills Trends and BMI from the CSVs:

| | original JSON | densified JSON |
|---|---:|---:|
| brand-weeks with Trends inputs | 1,676 | 9,099 |
| `bmi` labels | 898 | 4,555 |
| `bmi_raw` labels | 768 | 4,650 |

## Main output: the joint `[y, x]` table

```text
output/dataset/brand_week_dataset.parquet    one row per brand-week
output/dataset/dataset_manifest.json         exact y_columns and x_columns, counts, label coverage
```

Columns are ordered `[brand_id, week_start, target_period | bmi, bmi_raw | x_1 … x_n]`. Rows with
no label are kept (their `y` is empty) so nothing is lost silently; the transfer project drops
unusable rows **jointly** and only then separates `X` and `y`. `target_period` is the first day of
the label week (`week_start + 7 days`, checked by stage 10). `x` excludes every label and the
legacy `target_gt_t_plus_1` column, and stage 10 fails if a label-like column appears in `x`.

There are **no 52-week windows**: one row is one sample. The earlier `output/sequences/*.npz`
files came from the removed `09_build_forecasting_sequences.py` and can be deleted.

Other outputs: `output/weekly/brand_week_features.parquet` (inputs only, same row order, used for
prediction on unlabelled weeks), `output/artifacts/` (training-period-only PCA/scalers and
manifests), `output/canonical/` (incl. `labels.parquet`), `output/feature_validation_report.json`.

## Inputs and their timing

- **Google Trends**: observed daily vectors are ingested from `periods[].google_trends` and turned
  into backward-looking features (current score, lags 1-52, differences, rolling means/stds,
  slopes, acceleration). Missing weeks stay `NaN`; nothing is fabricated.
- **Labels**: `bmi` and `bmi_raw` are the next Monday-Sunday week's mean daily value (≥ 5 of 7 days),
  attached by `embedding_json_package/attach_bmi_labels.py`. They cover different brand cohorts.
- **Social content**: titles, comments and thumbnails are pooled per brand-week with mean,
  engagement-weighted mean, std, max and min. Comments after the input week's Sunday are excluded.
  Video likes/views/comment counts are retained but most were snapshotted after publication; treat
  them as descriptive, not valid historical covariates (the transfer config excludes them).
- **Thumbnails** are matched by video ID under `project.raw_root` (unzip `other 30 brands.zip`
  there); weeks without images keep explicit availability flags.
- Weeks are Monday-Sunday in `Asia/Hong_Kong`. The calendar spans the union of weeks with posts,
  Trends observations and labels, for every registered brand.

## Train-only preprocessing

`07_fit_feature_reducers.py` fits PCA and scalers on training dates only (`--train-end`, default
`splits.train_end`; the transfer project's `prepare_data.py` passes its own 70 % cutoff and then
re-runs 08 and 09). The all-weeks fallback PCA is disabled: sparse blocks without enough
training-date vectors are omitted, never fitted on validation/test weeks. Do not use output from
an encoder run whose `reducer_manifest.json` reports `all_observed_weeks_unlabeled_fallback`.

## Configuration

`config/pipeline.yaml` points to the JSON, models, pooling, reducers, default split boundaries and
`dataset.y_columns`. `--input-json` on `run_all.py` / `01_validate_raw_data.py` overrides the JSON
path. Source manifests (`--sources config/sources.yaml`) remain supported when
`project.input_json` is removed. Tests: `python -m pytest tests -q`.
