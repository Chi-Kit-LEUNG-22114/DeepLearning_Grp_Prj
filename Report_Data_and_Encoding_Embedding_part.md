# Data Aggregation and Embedding Layer

**Prepared:** 2026-12-01  
**Scope:** source-table aggregation → brand-week JSON → multimodal encoder → `[Y | X]` handoff

## Scope and summary

This report documents the data path from the source tables to the brand-week
feature vector handed to the transfer-learning project. It describes the code
and artifacts currently in the repository; the supplied pipeline illustration
is treated as a design reference, not as evidence that every illustrated
feature was implemented.

The unit of aggregation is **one brand × one Monday–Sunday week**. Posts,
thumbnails, titles, and eligible comments are pooled **within that brand-week**.
Different brands are never averaged together into one weekly vector.

The current densified JSON has 59 registered brands and 9,322 weekly periods
(59 × 158). The encoder's joint table has 9,322 rows, two separate target
columns (`bmi`, `bmi_raw`), and 268 numeric input columns (`x`). The default
transfer configuration removes leakage-prone or otherwise excluded columns,
leaving 166 selected model inputs. The targets are not features.

**Reproducibility caveat:** the artifacts currently in `brand_momentum_encoder/output`
are not all from one synchronized run. The latest `dataset_manifest.json`
records 9,322 rows and 268 x-columns, but `run_manifest.json` still names the
sparse JSON as its input, and `feature_validation_report.json` is older and
reports a different x-column count. This report therefore distinguishes the
latest dataset manifest from the stale run/validation manifests rather than
claiming a clean, fully validated production run.

---

## 1. Source data and JSON construction

### 1.1 Source files and their structure

The input consists of flat tabular sources with different row units:

| Source | Row unit / layout | How it is used |
|---|---|---|
| `channels.xlsx` (`channels` sheet) | One row per YouTube channel | Supplies channel identity and channel metadata. |
| `merged_videos.xlsx` (`videos` sheet) | One row per video | Supplies video ID, channel ID, publish time, title, video metrics, and attributes. |
| `merged_comments.xlsx` (`comments` sheet) | One row per comment/reply | Supplies comment ID, video ID, parent/reply information, text, and comment metadata. |
| `brands_inventory.csv` | One row per brand in the inventory | Preserves the 59-brand registry, including brands with no channel/video rows. |
| `trend/all_brands_raw_wide.csv` | Daily rows; one column per brand plus a date column | Supplies daily Google Trends inputs. |
| `trend/brand_momentum_index_daily_wide.csv` | Daily rows; one column per BMI brand plus a date column | Supplies daily values for the `bmi` target. |
| `trend/brand_momentum_index_raw_daily_wide.csv` | Daily rows; one column per raw-BMI brand plus a date column | Supplies daily values for the `bmi_raw` target. |

The Trends and BMI files are **wide-form daily tables**, not post-level data.
The video and comment tables are joined by IDs; they are not concatenated as if
their rows represented the same kind of observation. The source workbook
refresh also uses stable `channel_id` mapping to preserve existing `brand_id`
values.

The current aggregate refresh consumes Excel workbooks for the channel/video/
comment extracts, plus `brands_inventory.csv`; it does not read those three
workbooks as CSVs. The daily wide CSVs are read directly by the Trends and BMI
attachment scripts. Per-brand raw-download CSV collections and inventory/QA
CSV exports are upstream/source-audit material; they are not added as separate
model feature channels by `sync_excel_sources.py`.

The registry has 59 brand IDs: 51 channel-backed entries and 8 inventory-only
brands without a verified YouTube channel/video record. The inventory-only
brands are kept in the registry rather than given synthetic social content.

### 1.2 Refreshing the aggregate JSON

`embedding_json_package/sync_excel_sources.py` is the current aggregate
refresh. It reads the channel, video, comment, and inventory tables; validates
IDs and joins; assigns videos to weeks; nests comments under their videos; and
writes `build_embedding_input.json`. Existing Google Trends and target-label
objects are preserved during a source refresh. New records receive null
placeholders rather than fabricated values.

Week assignment uses `published_at` converted to `Asia/Hong_Kong`, then assigns
the video to the Monday–Sunday week containing its local publication date.
Text is NFC-normalized and control/format, emoji, surrogate, private-use, and
unassigned code points are removed. Missing item metrics remain `null`.

The JSON is hierarchical:

```text
root
├── source/dataset metadata
├── brands[]
│   ├── brand_id, brand_name, youtube_channel, inventory metadata
│   └── periods[]
│       ├── week_start, week_end
│       ├── google_trends
│       ├── target_label
│       ├── weekly_metrics
│       └── videos[]
│           ├── title, published time, metrics, attributes, thumbnail
│           └── comments[]
└── comments[]  # flat index view of nested comments
```

The nested comments are the video-to-comment relationship used for encoding.
The top-level `comments[]` is an index/lookup view; it is not counted again as
a second set of comments by the encoder.

### 1.3 Attaching Google Trends and BMI labels

`attach_wide_google_trends.py` maps daily source columns to JSON brands using
normalized brand identifiers/names/query metadata. A JSON input week receives a
seven-value list only when **all seven exact dates** are present and finite.
The list order is Monday through Sunday. Incomplete weeks remain null; no
partial weekly vector is synthesized.

`attach_bmi_labels.py` reads the two daily BMI tables independently. For an
input week ending on Sunday \(t\), it calculates each target from the following
Monday–Sunday window, \(t+1,\ldots,t+7\):

\[
y^{bmi}_{b,t} = \operatorname{mean}\left(\text{available daily BMI values in } t+1:t+7\right)
\]

\[
y^{bmi\_raw}_{b,t} = \operatorname{mean}\left(\text{available daily raw-BMI values in } t+1:t+7\right)
\]

A target is marked available only when at least five of the seven daily
observations are finite. `bmi` and `bmi_raw` are separate labels and can have
different availability for the same brand-week. The legacy
`google_trends_t_plus_1` placeholder is retained separately; the encoder does
not use it as an input or as the current BMI target.

The two BMI sources cover different brand cohorts; BMI and BMI-raw are
independent regression targets, not two complete labels for the same set of
brands.

### 1.4 Sparse and densified JSON

The original aggregate is sparse: it has periods for video weeks only. The
current sparse JSON contains 1,699 periods, while the daily sources cover many
more brand-weeks. `densify_periods.py` creates a **separate** JSON copy; it does
not overwrite the sparse input. It adds missing Monday–Sunday periods for the
registered brands, with `videos: []` and zero video counts for those no-video
weeks, then attaches available Trends and BMI source values to the copy.
It does not invent Trends scores or labels.

| Count | Sparse JSON | Densified JSON |
|---|---:|---:|
| Registered brands | 59 | 59 |
| Brand-week periods | 1,699 | 9,322 |
| Videos | 7,818 | 7,818 |
| Comments/replies | 6,817 | 6,817 |
| Complete weekly Trends inputs | 1,676 | 9,099 |
| Available `bmi` labels | 898 | 4,555 |
| Available `bmi_raw` labels | 768 | 4,650 |

The dense file is the appropriate input when the objective is a regular
brand-week table. The current encoder config still names the sparse
`build_embedding_input.json`; the documented run command must explicitly pass
`build_embedding_input_dense.json` unless that config default is deliberately
changed.

---

## 2. Encoder ingestion and per-item representations

### 2.1 Canonical data tables

`brand_momentum_encoder/01_validate_raw_data.py` reads the aggregated JSON
through `brand_encoder/ingestion.py` and normalizes it into canonical tables:

- `canonical/brands.parquet`
- `canonical/posts.parquet`
- `canonical/comments.parquet`
- `canonical/images.parquet`
- `canonical/trends.parquet`
- `canonical/labels.parquet`

The JSON's available flags are respected for labels and Trends: unavailable or
non-finite values are not turned into numbers. Daily Trends vectors are
exploded into dated rows for the temporal feature builder. If the JSON lacks a
local thumbnail path, ingestion searches `project.raw_root` for local image
files whose names contain the video ID. The audit run found and encoded 43
local thumbnails after archive extraction.

The validation report is intended to catch malformed dates, IDs, foreign-key
problems, and invalid metrics before GPU/model work begins.

### 2.2 Encoders and why there are separate spaces

| Content | Model | Raw output width | Reason/use |
|---|---|---:|---|
| Available video thumbnail | `openai/clip-vit-base-patch32` image tower | 512 | Visual representation; its paired CLIP text tower shares a contrastive image/text space. |
| Video title | CLIP text tower from the same CLIP checkpoint | 512 | Gives title text in CLIP's image-aligned space and supports image–title cosine alignment. |
| Video title | `BAAI/bge-m3` through Sentence Transformers | 1,024 | General multilingual text semantics; kept separate from CLIP coordinates. |
| Eligible audience comment | `BAAI/bge-m3` | 1,024 | Comment-language representation; pooled within post, then within brand-week. |
| Caption/description, tags | Not encoded in this dataset | — | The current aggregate has no populated captions/descriptions or tag text. Their availability flags are zero; `tags_count` is metadata, not tag text. |

CLIP and BGE vectors are never averaged together or compared as if they shared
one embedding space. The reducers are fitted per embedding block and pooling
statistic. CLIP vectors are normalized by the CLIP wrapper; BGE embeddings are
normalized according to `text.normalize_embeddings`. The final concatenated
feature row is **not** L2-normalized as a whole.

### 2.3 Text and comment handling

Titles, captions, and tags are separate fields in the encoder. Text is
chunked by the configured maximum character length (6,000 characters) before
encoding; chunk embeddings are averaged back to an item vector. In the current
data, 7,817 of 7,818 titles are non-empty, while caption and tag text counts
are zero.

Comments use a two-level operation:

1. Select non-empty comments whose timestamp is no later than the Sunday at the
   end of the video’s input week (Hong Kong time).
2. Encode eligible comments with BGE-M3 and pool them to a post-level
   `comment_mean`, `comment_weighted_mean`, and `comment_std`.
3. Pool those post-level comment vectors again with the other weekly content
   vectors.

The run report records 3,425 eligible comment texts across 330 posts. Comment
like counts are not used as historical comment weights because the JSON stores
current counts, not a time-matched historical snapshot; the within-post
comment-weighted mean consequently uses unit weights and duplicates the
comment mean for this input.

### 2.4 Post-level joins, metrics, and timing

`05_build_post_vectors.py` joins each post to its text, image, and
post-comment representations by `post_id`. It also computes a post-level
engagement weight used by weekly weighted pooling:

\[
w_i = 1 + \log(1 + likes_i + 2\,reportedComments_i + 3\,shares_i)
\]

The input source has likes, views, and reported comment counts; it does not
provide shares or impressions, so no values are invented for those fields.
Item metrics retain their snapshot time and receive a late-snapshot flag.
The audit found that 7,720 of 7,818 metric snapshots were captured after the
video's publication week. They are present in the encoder dataset for
description/traceability but are removed from the default transfer feature
selection because they are not valid historical predictors.

For the available image/title pairs, the encoder computes CLIP cosine
alignment. Since captions are absent, it falls back to the CLIP title vector
for this alignment feature. The weekly block stores mean, standard deviation,
and an availability flag.

---

## 3. Weekly pooling and dimensionality reduction

### 3.1 The grouping key is brand **and** week

`06_pool_brand_weeks.py` groups post records with:

```python
groupby(["brand_id", "week_start"])
```

Every `brand_id`/week group is reduced independently. For example, Jellycat in
week \(t\) and DJI in week \(t\) become two distinct weekly records. No
operation averages their posts, images, comments, or features together.

`08_build_weekly_vectors.py` constructs one row for each registered brand and
each Monday-start date in the calendar union of video weeks, Trends weeks, and
label weeks. No-video weeks keep zeroed post-derived counts and explicit
availability flags; the row is not zero-filled as a whole. In the current
dense output this is 59 × 158 = 9,322 brand-week rows, with no duplicate
`(brand_id, week_start)` keys.

### 3.2 Pooling used for variable post counts

The number of weekly posts/comments/images varies. For each available
embedding block, the enabled weekly summaries are:

- arithmetic mean;
- engagement-weighted mean;
- elementwise standard deviation;
- elementwise maximum;
- elementwise minimum.

These are elementwise summaries over vectors from posts **belonging to that
brand-week**. They do not pool across brands. The image standard-deviation
block was omitted in the generated PCA manifest because its training values
had zero variance. Embeddings for absent modalities are represented by zero
reduced coordinates plus their availability flags.

Count/engagement values are a separate numerical block. Per metric the weekly
table stores total, observed-post count, mean, median, min, max, and 90th
percentile. The scalar counts are log-transformed and standardized using
training-period statistics; they are not treated as semantic embeddings.

### 3.3 PCA and scaler fitting

`07_fit_feature_reducers.py` fits separate PCA reducers for each modality and
pooling statistic. It does not fit one PCA across CLIP and BGE features. The
current artifact manifest records training-date fitting through **2025-12-08**.
The code limits component counts by both requested dimensions and available
training observations:

| Block | Encoder width | PCA width per retained pooling statistic |
|---|---:|---:|
| CLIP image | 512 | 5 in the current generated dataset |
| CLIP title | 512 | 16 |
| BGE title | 1,024 | 8 |
| BGE comments | 1,024 | 6 |

The requested config dimensions are larger for image/comment blocks, but PCA
cannot produce more components than the training sample/feature rank permits.
The reducer manifest records each actual component count, explained variance,
fit scope, and cutoff. This is more authoritative than the requested config
alone.

The daily Google Trends vector is converted to a weekly mean and then to
backward-looking weekly covariates: current score, lags 1/2/4/8/13/26/52,
differences, four-week percentage change, trailing rolling means/standard
deviations, trailing slopes, acceleration, and `trends_available`. These
features use no centered/future window. Trend scalers are fitted on the
training cutoff as well.

---

## 4. Input vector and handoff contract

### 4.1 Joint row format

The current encoder's supervised artifact is:

```text
output/dataset/brand_week_dataset.parquet
```

Its row schema, from `dataset_manifest.json`, is:

```text
[brand_id, week_start, target_period | bmi, bmi_raw | x_1, ..., x_268]
```

`brand_id`, `week_start`, and `target_period` are metadata. `bmi` and
`bmi_raw` are Y labels from the following week's daily index data. They are
not part of X. The manifest contains the exact `y_columns` and ordered
`x_columns`; this is the downstream source of truth. The parallel
`weekly/brand_week_features.parquet` contains inputs only, for prediction or
inspection.

The latest `dataset_manifest.json` records:

- 9,322 rows, 59 brands, 158 weekly dates;
- `x_columns`: 268 numeric input columns;
- available labels: 4,555 BMI and 4,650 BMI-raw rows;
- zero label rows without a matching feature row.

### 4.2 Ordered 268-column encoder input

The following ranges are **1-based x positions** and follow the current
`dataset_manifest.json` order. Each PCA component is a learned projection
coordinate; an individual component is not a named concept such as “luxury” or
“sentiment”.

| X positions | Block | Width | Statistic order |
|---:|---|---:|---|
| 1–30 | Per-post comment mean, BGE-M3 | 30 | max × 6, mean × 6, min × 6, std × 6, engagement-weighted mean × 6 |
| 31–60 | Per-post comment-weighted mean, BGE-M3 | 30 | max × 6, mean × 6, min × 6, std × 6, engagement-weighted mean × 6 |
| 61–80 | CLIP thumbnail/image | 20 | max × 5, mean × 5, min × 5, engagement-weighted mean × 5; std omitted as zero-variance |
| 81–120 | BGE-M3 title | 40 | max × 8, mean × 8, min × 8, std × 8, engagement-weighted mean × 8 |
| 121–200 | CLIP title text | 80 | max × 16, mean × 16, min × 16, std × 16, engagement-weighted mean × 16 |
| 201–239 | Numerical engagement/count summary | 39 | 4 general scalars, then 5 metrics × 7 summaries |
| 240 | `post_count_log1p` | 1 | log1p post count |
| 241–245 | Modality availability | 5 | image, title, caption, tag, comment |
| 246–248 | Image/text alignment | 3 | mean, std, available |
| 249 | Social availability | 1 | any post in this brand-week |
| 250–268 | Search/trend covariates | 19 | current score, 7 lags, 10 trend-change/rolling features, availability |

The 39 numerical summary columns at positions 201–239 are ordered as:

```text
post_count
engagement_weight_total
metrics_snapshot_late_posts
comments_encoded_total
[likes, comments_count, shares, views, impressions] ×
    [total, observed_posts, mean, median, min, max, p90]
```

The scalar metrics are log1p-transformed and standardized at the encoder
stage using training dates. The seven Google Trends source values for a week
are not seven separate X channels: the encoder first averages the available
Monday–Sunday values to the weekly score, then computes the 18 additional
backward-looking/availability features.

The transfer config then excludes post-publication engagement snapshot
summaries (`likes_*`, reported comments, shares, views, impressions, late
snapshot count), `engagement_weight_total`, and weighted-mean embedding
summaries. The retained numeric context is the post-count/log count and
encoded-comment count. This is the source of the 166-wide default transfer X,
not a second cross-brand pooling stage.

The audit's transfer preparation reports 9,050 rows with at least one finite
target, then 10 additional rows removed for missing required Google Trends,
leaving 9,040 jointly clean rows before target-specific sample selection. The
shared chronological split uses 155 label-covered input-week dates:
108 train dates (2023-11-20 through 2025-12-08), 16 validation dates, and 31
test dates. BMI and BMI-raw samples share those date boundaries, but a row
without the selected target is not a sample for that target.

| Target | Train rows | Validation rows | Test rows | Total labelled rows |
|---|---:|---:|---:|---:|
| `bmi` | 3,135 | 480 | 930 | 4,545 |
| `bmi_raw` | 3,240 | 480 | 930 | 4,650 |

These are row-level samples, not counts of 52-week windows.

### 4.3 Transfer-time selected vector

The transfer config selects 166 of the 268 encoder x-columns for its default
multimodal input. The removed 102 are the post-publication engagement count
summaries, the late-snapshot/engagement totals, and weighted embedding
summaries. The retained transfer groups are:

| Selected X order | Group | Width |
|---:|---|---:|
| 1–24 | `comments_bge` | 24 |
| 25–39 | `images_clip` | 15 |
| 40–71 | `titles_bge` | 32 |
| 72–135 | `titles_clip` | 64 |
| 136–138 | `numeric_context` | 3 |
| 139–147 | `availability_quality` | 9 |
| 148–166 | `search_trends` | 19 |
| **Total** | | **166** |

These selected inputs are then imputed/standardized from training rows and
clipped to the configured ±10 standardized-unit range. The row-level sample
contract is `X: [N, 166]`, `y: [N]` for the selected target. The current
implementation does **not** build 52-week histories: one labeled
brand-week row is one sample. Model adapters subsequently map feature groups
into the pseudo-series formats required by TTM, Chronos-2, and MOMENT; that is
downstream model adaptation, not aggregation across brands or calendar weeks.

---

## 5. How the implementation differs from the reference illustration

The supplied illustration is helpful as an architecture sketch, but these
differences are material:

1. **No cross-brand pooling:** the aggregation key is `(brand_id, week_start)`.
2. **No single concatenated BMI score is computed by the encoder.** It emits
   feature inputs and keeps BMI/BMI-raw labels separate for regression.
3. **Trends are numbers, not semantic embeddings.** Daily vectors are rolled
   into weekly values and trailing numerical features; they are not L2-normalized
   with CLIP/BGE vectors.
4. **Text availability differs from the sketch.** Titles and comments exist;
   captions/descriptions and hashtag text are absent in the source. Titles get
   both BGE and CLIP encodings. The CLIP alignment calculation therefore uses
   title text when no caption vector exists.
5. **The final concatenated vector is not globally L2-normalized.** Semantic
   embeddings are normalized per encoder; PCA coordinates, standardized
   numerical features, and 0/1 availability flags remain different feature
   types.
6. **Pooling is hierarchical.** Comments are first pooled within a post and
   then across posts in that brand-week. Posts are pooled to a brand-week; the
   pipeline does not pool an entire week's brands together.

---

## 6. Recreating the diagram

The Mermaid source below is the diagram's reproducible record. To recreate it,
copy the fenced Mermaid block into a Mermaid-compatible Markdown viewer or the
Mermaid Live Editor. It deliberately shows the implemented structure, not the
unimplemented caption/tag modalities or a manually combined BMI score.

```mermaid
flowchart LR
  subgraph Sources["Tabular and media sources"]
    CH["channels.xlsx"]
    VI["merged_videos.xlsx"]
    CO["merged_comments.xlsx"]
    BI["brands_inventory.csv"]
    GT["Daily wide Google Trends CSV"]
    BMI["Daily wide BMI CSV"]
    BMIR["Daily wide BMI-raw CSV"]
    IMG["Extracted thumbnail archive"]
  end

  CH --> SYNC["sync_excel_sources.py<br/>stable channel/brand IDs; join IDs"]
  VI --> SYNC
  CO --> SYNC
  BI --> SYNC
  SYNC --> SPARSE["Sparse hierarchical JSON<br/>one period per video week"]
  GT --> ATTACHGT["attach_wide_google_trends.py<br/>require all 7 daily values"]
  SPARSE --> ATTACHGT
  BMI --> ATTACHY["attach_bmi_labels.py<br/>next week, require >=5/7 days"]
  BMIR --> ATTACHY
  ATTACHGT --> ATTACHY
  ATTACHY --> DENSE["densify_periods.py<br/>all registered brands × weeks"]
  DENSE --> CANON["01_validate_raw_data.py<br/>canonical brands/posts/comments/images/trends/labels"]
  IMG --> CANON

  CANON --> CLIPI["02_encode_images.py<br/>CLIP image, 512-D"]
  CANON --> TEXT["03_encode_text.py<br/>BGE-M3 title 1024-D<br/>CLIP title 512-D"]
  CANON --> CM["04_encode_comments.py<br/>BGE-M3; cutoff by input-week Sunday"]

  CLIPI --> POST["05_build_post_vectors.py<br/>join by post_id"]
  TEXT --> POST
  CM --> POST
  POST --> POOL["06_pool_brand_weeks.py<br/>group by brand_id + week_start<br/>mean / weighted mean / std / max / min"]
  POOL --> REDUCE["07_fit_feature_reducers.py<br/>per-block PCA + numeric scalers<br/>training dates only"]
  REDUCE --> WEEK["08_build_weekly_vectors.py<br/>one X row per brand-week<br/>Trends trailing features"]
  ATTACHY --> LABEL["canonical label rows<br/>bmi / bmi_raw (Y)"]
  WEEK --> JOIN["09_build_supervised_dataset.py<br/>one-to-one join on brand_id + week_start"]
  LABEL --> JOIN
  JOIN --> TABLE["[brand_id, week_start, target_period | Y | X]<br/>268 encoder X columns"]
  TABLE --> CLEAN["Transfer preparation<br/>joint row cleaning; select 166 X channels"]
  CLEAN --> MODELS["TTM / Chronos-2 / MOMENT adapters"]
```

---

## 7. Reproduction commands and output files

The following sequence recreates the source JSON and encoder handoff. The
densified JSON is required to include the full calendar; the encoder config's
default still points to the sparse JSON, so the explicit override matters.

```bash
# From embedding_json_package/
python sync_excel_sources.py --dry-run
python sync_excel_sources.py
python attach_wide_google_trends.py --dry-run
python attach_wide_google_trends.py
python attach_bmi_labels.py --dry-run
python attach_bmi_labels.py
python densify_periods.py --dry-run
python densify_periods.py

# Extract thumbnails from the archive if not already present.
# Then from brand_momentum_encoder/
python run_all.py --input-json ../embedding_json_package/build_embedding_input_dense.json
```

The encoder stages are:

| Stage | Script | Main artifact |
|---:|---|---|
| 01 | `01_validate_raw_data.py` | Canonical tables and data-quality report |
| 02 | `02_encode_images.py` | `embeddings/images.parquet` |
| 03 | `03_encode_text.py` | `embeddings/post_text.parquet` |
| 04 | `04_encode_comments.py` | `embeddings/comments_by_post.parquet` |
| 05 | `05_build_post_vectors.py` | `features/post_vectors.parquet` |
| 06 | `06_pool_brand_weeks.py` | `weekly/brand_week_unreduced.parquet` |
| 07 | `07_fit_feature_reducers.py` | PCA/scaler artifacts and fit manifests |
| 08 | `08_build_weekly_vectors.py` | `weekly/brand_week_features.parquet` |
| 09 | `09_build_supervised_dataset.py` | `dataset/brand_week_dataset.parquet` and `dataset_manifest.json` |
| 10 | `10_validate_features.py` | Validation and run manifests |

The transfer project reads the joint `[meta | y | x]` table and the manifest;
it cleans label and input rows together, then splits labels from the x columns.
PCA/scalers are re-fit against the shared chronological training cutoff when
transfer preparation runs.

The three transfer backbones do not receive a 52-week history window in this
version. Each selected 166-value brand-week row is adapted into a model-specific
pseudo-series (the sequence lengths are internal model input formatting, not
calendar weeks). This report documents the embedding/data interface, not the
backbone's training results.

---

## 8. Provenance, verification, and caveats

The latest `dataset_manifest.json` on disk records 9,322 rows, 59 brands,
158 weeks, 268 x-columns, and finite labels for 4,555 BMI / 4,650 BMI-raw
rows. The reducer manifest records training-date fits through 2025-12-08.
An earlier encoder QA snapshot records 43 available encoded thumbnails,
7,817 non-empty titles, 3,425 eligible comments, and zero issues for that
snapshot; it is not sufficient to validate the newer joint dataset because its
reported x-width is different.

However, the current artifacts are not fully synchronized:

- `run_manifest.json` still records the sparse `build_embedding_input.json`
  and older split settings.
- `feature_validation_report.json` predates the latest joint dataset and says
  x-width 188, while the current dataset manifest says 268.
- The default encoder config also names the sparse JSON.

In addition, the newest reducer/preprocessing artifacts record a fit cutoff of
2025-12-08, but the older run manifest records the config's former 2024 cutoff.
Therefore, before a final submission or a claim that the latest dense encoder
run passed stage 10, rerun the documented dense-input `run_all.py` command and
check that the feature-validation report, run manifest, reducer manifest, and
dataset manifest all describe the same input path, cutoff, row count, and x
width. The transfer model scores are deliberately outside this report; consult
the separate transfer-learning report/results and verify their provenance
before quoting them.

---

## References inside the repository

- Aggregate specification and source counts: `embedding_json_package/README.md`
- Aggregate conversion procedure: `embedding_json_package/README_embedding_conversion.md`
- Encoder plan and current-run caveats: `brand_momentum_encoder/ENCODING_PLAN.md`
- Current vector dimensions/order: `brand_momentum_encoder/WEEKLY_INPUT_VECTOR.md`
- Encoder and transfer audit: `AUDIT_REPORT.md`
- Authoritative x/y list for the current joint artifact:
  `brand_momentum_encoder/output/dataset/dataset_manifest.json`
