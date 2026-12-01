# Multimodal Brand Momentum Transfer Learning

This project compares three pretrained time-series backbones, IBM Granite TinyTimeMixer (TTM),
Chronos-2 and MOMENT-1-large, on one task:

> Given **one brand's feature vector for one week**, predict that brand's **next-week Brand
> Momentum Index** (BMI) as one continuous scalar.

It is **regression**, not classification, and **one sample is one row**: a brand-week input vector
`x` (Google Trends features plus pooled CLIP/BGE text, image and comment embeddings and numeric
context) paired with its label `y`. There is **no 52-week history window**. The backbones are
borrowed for their pretrained weights; what is swapped is the input structure (a feature row
instead of a calendar series) and the output (one BMI value instead of a forecast horizon).

Training is never run by project setup, by `prepare_data.py`, or by the tests.

## Project layout

```text
brand_momentum_transfer_learning/
├── config/default.yaml
├── src/brand_momentum_transfer/
│   ├── data.py            # joint [y, x] loading, joint row cleaning, chronological split, train-only scaling
│   ├── training.py        # shared train/evaluate/checkpoint loop with live terminal output
│   ├── evaluation.py      # metrics (MAE/RMSE/R2/correlations/precision/recall), rankings, watchlists
│   ├── baselines.py       # training mean + validation-selected Ridge on the same rows
│   └── models/
│       ├── common.py      # ModalityAdapters: feature row -> learned pseudo-series; scalar head
│       ├── ttm.py         # TTM r2.1 backbone + head
│       ├── chronos2.py    # Chronos-2 backbone + head
│       └── moment.py      # MOMENT-1-large backbone + head, optional gated fusion
├── prepare_data.py        # builds the shared split (+ re-runs encoder stages 07-09 at that cutoff)
├── train_compare.py       # TTM, Chronos-2, MOMENT (or a subset via --models), baselines, comparison table
├── run_baselines.py       # baselines only
├── evaluate_results.py    # reports from saved prediction CSVs (never trains)
├── predict.py             # one prediction per brand-week row with a saved checkpoint
├── diagnose_dataset.py    # pre-training data sanity report (no model trained)
├── diagnose_gated_fusion.py # synthetic check of the optional gated fusion (no data, ~2 min)
├── build_labels.py        # LEGACY label-CSV exporter, no longer part of the pipeline
└── outputs/               # shared/, models/, baselines/, comparison/ (bmi_raw/ and ablations/ nest here)
```

## 1. Input: one joint `[y, x]` file

```text
../brand_momentum_encoder/output/dataset/brand_week_dataset.parquet
../brand_momentum_encoder/output/dataset/dataset_manifest.json
```

Written by the encoder's `09_build_supervised_dataset.py`. One row = one brand × Monday-start
week, with columns in this order:

```text
[ brand_id, week_start, target_period | bmi, bmi_raw | x_1 ... x_n ]
```

The label and its input vector are saved **together**, so they cannot be mismatched by sorting,
filtering or joining two files. `dataset_manifest.json` lists the exact `y_columns` and
`x_columns`; the transfer code takes inputs from that list rather than inferring them, and refuses
to start if a label column appears among the inputs. The encoder's old `target_gt_t_plus_1`
Google-Trends label is removed from the inputs. The previous separate label CSV
(`data/labels/bmi_labels.csv`, `build_labels.py`) is **legacy** and unused.

`bmi` and `bmi_raw` are separate regression targets, selected with `--target`. In the current data
they cover **different brand cohorts** (30 brands each; one brand and 155 rows in common), so they
are two independent tasks, not two labels of the same samples.

## 2. Joint row cleaning, then the 70 : 10 : 20 split

Cleaning acts on whole rows (label and inputs together) **before** the table is split back into
`X` and `y`. Rules are applied in order and counted in the terminal summary and
`outputs/shared/split_manifest.json`:

1. no finite label (for the split plan: in any of `columns.split_targets`);
2. more than `data.max_missing_feature_fraction` (default 0.5) of the inputs are non-finite;
3. an input listed in `data.require_finite_columns` (default `google_trends`) is non-finite, but
   only if that column is part of the selected feature set (so `social_only` is unaffected).

The split is chronological over the unique `week_start` dates of the cleaned rows: earliest 70 %
of weeks train, next 10 % validation, last 20 % test, identical for every brand and both models.
There is no random row split. `bmi` and `bmi_raw` share the same split dates (the union of dates
having either label) so a single encoder PCA/scaler fit serves both.

`prepare_data.py` computes the cutoff, then runs the encoder's `07_fit_feature_reducers.py
--train-end <cutoff>`, `08_build_weekly_vectors.py` and `09_build_supervised_dataset.py`, and
verifies that the PCA/scaler manifests were fitted through exactly that cutoff and never on
validation/test weeks. It does not re-run the image/text encoders.

Transfer-side preprocessing is limited to: training-sample median imputation and standardization;
a fixed symmetric clip of the standardized inputs at `data.feature_clip_z` (default ±10, stored
with the preprocessor so `predict.py` applies it identically); and training-only mean/std scaling
of the target, inverted before any metric is reported.

## 3. How a feature row is fed to a time-series backbone

TTM and Chronos-2 expect `[batch, time, channels]`. A brand-week row is a flat vector, so:

1. The 166 input columns are grouped by name into blocks (`search_trends`, `comments_bge`,
   `images_clip`, `titles_bge`, `titles_clip`, `numeric_context`, `availability_quality`, plus
   caption/tag blocks if present). CLIP and BGE coordinates stay in separate blocks.
2. **Each block has its own adapter** (`Linear → GELU → Dropout → Linear`) that maps the block's
   values to `latent_channels_per_block` series of `sequence_length` steps.
   The "time" axis is **learned, not calendar time**.
3. The pretrained backbone processes these series; a new scalar head regresses the label.

| | TTM | Chronos-2 | MOMENT-1-large |
|---|---|---|---|
| Base | `ibm-granite/granite-timeseries-ttm-r2`, revision `52-16-ft-r2.1` | `autogluon/chronos-2` | `AutonLab/MOMENT-1-large` (T5 encoder, 24 blocks, d_model 1024) |
| Pseudo-series length | 52 (the checkpoint's pretraining context) | 32 (multiple of its patch size 16) | 64 (8 patches of 8; MOMENT pretrained on 512) |
| Channels | 1 per block (7 total) | 2 per block (14 total; one sample's series attend to each other) | 1 per block (7 total; MOMENT is channel-independent) |
| Head input | pooled backbone states + inverse-scaled forecast | final contextual token + each series' loc and log-scale | patch-mean-pooled embedding per block + RevIN loc and log-scale |
| Pretrained weights kept | all 70,972 (the model is channel-independent) | all 119.5 M | all 341.2 M |

Honest caveat: the pretrained weights were learned on calendar time series, and a learned
pseudo-series has no temporal structure. The backbone therefore acts as a pretrained feature mixer,
and whether that initialisation helps is an empirical question. Two controls exist for exactly
this: the baselines (§6) and `--from-scratch` (same architecture, random initialisation).
Instance normalisation inside both backbones removes each series' offset and scale; the heads are
given them back explicitly (forecast for TTM, loc/log-scale for Chronos-2).

### MOMENT-1-large: staged transfer learning

MOMENT is a general-purpose time-series foundation model pretrained by masked reconstruction. Here it
is used as an **encoder inside the gradient path**, not as a frozen feature extractor:

```text
x [B, 166] -> per-block adapters -> pseudo-series [B, C=7, T=64]
  -> MOMENT: RevIN -> 8-step patches -> patch embedding -> 24 T5 blocks -> [B, C, 8 patches, 1024]
  -> mean over patches, + RevIN loc and log-scale          -> [B, C, 1026]   (one vector per block)
  -> concat -> LayerNorm -> Linear(7182 -> 256) -> GELU -> Dropout(0.1) -> Linear(256 -> 1)
```

RevIN erases each series' offset and scale (the same reason Chronos-2 gets loc/log-scale), so they
are handed back to the head. The final linear layer starts at zero so the model begins by predicting
the training mean instead of a large arbitrary value.

Training has **three stages**, configured under `models.moment.stages`. The weight decay (1e-4) and the
Huber loss come from `training:`; early stopping is **per stage** (patience 5) and the best checkpoint
so far is restored before the next stage starts, so a stage that does not help cannot make the model worse:

| Stage | Trainable | Epochs (max) | Learning rate |
|---|---|---:|---|
| 1 `adapter_head` | adapters + head (1.9 M); backbone frozen | 15 | head 1e-3 |
| 2 `top_blocks` | + top 4 encoder blocks and final norm (53.3 M) | 15 | backbone 1e-5, head 3e-4 |
| 3 `full_finetune` | whole encoder except the unused token table (310 M) | 10 | backbone 2e-6, head 1e-4 |

Set a stage's `epochs` to 0 to skip it. Stage 3 is the expensive one (about 5 minutes per epoch on Apple
MPS for ~3,100 training rows; stage 1 about 2 minutes). Chronos-2 produced non-finite losses when fully
unfrozen on MPS, and MOMENT ran finite through all three stages on both CPU and MPS in the verification
runs, but the loop still stops with an explicit message on a non-finite loss or gradient.

#### Optional: mask-aware gated fusion (`--fusion gated`)

Many brand-weeks have no title, comment or image block. The optional fusion computes, per block,
`alpha_m = softmax over PRESENT blocks of g_m([LN(h_m); mask_m])` and feeds
`MLP([alpha_1 h_1; ...; alpha_M h_M; mask_1; ...; mask_M])` to the same final linear layer. The weighted
vectors are **concatenated, not summed**, so modality-specific information is kept; absent blocks get
exactly zero weight; the masks come from the raw availability flags (saved as `M` next to `X`); the gate
starts uniform. `gate_type: sigmoid|none` and `append_masks` allow ablations, and the run prints and saves
(`gate_summary.json`) the mean gate weight per modality when present and absent.

**Verdict from controlled tests: do not expect a gain on this data.** With the real fusion code on a
synthetic task, gating helps a lot only when an absent block carries random noise (test MSE 1.24 for
concat vs 0.13 gated). In this pipeline an absent block is a *fixed constant* (standardised zeros), and in
that realistic case plain concat was as good or better (0.102 vs 0.113 to 0.125). Even where gating
helped, hard 0/1 masking matched the learned weights, so the benefit is neutralising absent blocks, not
learned weighting. On the real data images are present in under 0.5 % of labelled brand-weeks, comments
2 %, titles 20 %. It is therefore an **add-on, not the default**; run it as an ablation.
Reproduce the synthetic study with `python diagnose_gated_fusion.py`.

### Leakage protection

Engagement counts were mostly collected after publication, so the default config excludes the
late-snapshot indicator, engagement-weight totals, likes, reported comments, shares, views,
impressions, engagement-weighted embedding summaries and the duplicate `comment_weighted_mean`
block (`data.exclude_feature_patterns`). Comments after the input week's Sunday are excluded by the
encoder. Trends features are backward-looking only. The saved feature manifest lists the exact
columns used; review it after any upstream change.

## 4. Commands

```bash
cd ../brand_momentum_encoder && python run_all.py        # once; writes the joint dataset
cd ../brand_momentum_transfer_learning

python diagnose_dataset.py                                # optional: is there anything to learn?
python prepare_data.py --config config/default.yaml       # shared rows + split (no training)
python train_compare.py --config config/default.yaml      # TTM + Chronos-2 + MOMENT + baselines (TRAINS)
python train_compare.py --models moment --skip-prepare    # add MOMENT to an existing run (reuses outputs/shared)
python train_compare.py --target bmi_raw                  # second target -> outputs/bmi_raw/
python evaluate_results.py --split test [--target bmi_raw]
```

Variants (each isolated under `outputs/[bmi_raw/]ablations/<name>/`):
`--from-scratch` (random-init control), `--feature-set search_only|social_only`,
`--fusion gated` (MOMENT only, `ablations/moment_gated_fusion`). `--models ttm chronos2 moment` selects a
subset; the comparison table is merged by model name, so a subset run never deletes earlier rows.

### Terminal output during training

Each model prints a header (device, sample counts, feature blocks, steps per epoch, parameter
counts, learning rates, which epochs the backbone is frozen), then for every epoch:

* a live per-iteration progress bar with the current loss, running average and gradient norm
  (`training.progress_bar`), and optionally a plain line every N steps
  (`training.log_every_n_batches` or `--log-every-n-batches N`);
* one summary line: epoch, **phase** (`head-only` while the backbone is frozen, `fine-tune`
  afterwards; for MOMENT the stage name `adapter_head` / `top_blocks` / `full_finetune`, announced with its trainable-parameter count), mean train loss, validation loss, validation MAE in original BMI units, R², learning
  rates, seconds, and whether the checkpoint improved or `no improvement k/patience`.

Early stopping, checkpoint restore, then validation/test metrics (MAE, RMSE, R², Spearman,
precision, recall, F1) are printed. A non-finite loss or gradient stops training immediately with
the epoch, step, phase and device, instead of silently producing NaNs.

Example (illustrative values):

```text
[ttm] epoch  3/40 | head-only | train loss 0.3779  val loss 0.3910 | val MAE 3.31  R2 -0.012 | lr backbone 0.0e+00 head 1.0e-03 |  12.4s | no improvement 2/7
[ttm] epoch  4/40 | fine-tune | train loss 0.3702  val loss 0.3851 | val MAE 3.29  R2 +0.004 | lr backbone 1.0e-05 head 1.0e-03 |  14.0s | best -> checkpoint saved
```

## 5. Outputs

```text
outputs/shared/                 train|validation|test.npz (X [N, F], y, y_raw, brand_id, week), split_manifest.json,
                                feature_preprocessor.json, target_scaler.json
outputs/models/<model>/best/    model.safetensors (MOMENT: ~1.4 GB), model_config.json, preprocessing.json,
                                encoder_artifacts/, training_summary.json (per-epoch history)
outputs/models/<model>/         {validation,test}_predictions.csv, *_evaluation.json, rankings, watchlists, metrics.json
outputs/baselines/<name>/       same layout for training_mean and ridge
outputs/comparison/             metrics.csv, {split}_evaluation.csv
```

Checkpoints from the earlier window-based design are incompatible (`predict.py` refuses them) and
must be retrained.

## 6. Baselines and evaluation

`train_compare.py` also fits a training-mean predictor and Ridge on the same standardized rows
(alpha chosen on validation MAE only). Any neural model must beat these on the held-out dates.
`diagnose_dataset.py` additionally prints per-brand-mean and persistence errors on the real test
dates and how strongly the label relates to the Trends inputs.

Metrics: MAE, RMSE, bias, R², Pearson/Spearman, per-date rank correlation and rank error,
binary "high momentum" precision/recall/F1/accuracy (threshold `reporting.high_momentum_threshold`,
default the median of the split's actual BMI, a descriptive convention rather than a business
rule), and per-date top-k precision/recall (`reporting.top_fraction`).

`evaluate_results.py` only reads saved prediction CSVs; it never trains or loads weights, rejects
tables with different samples, and writes `{split}_evaluation.json`, per-brand metrics, per-date
ranking metrics, ranked predictions, error cases and a watchlist. Watchlist statuses describe
changes in **predicted** BMI, not observed growth.

## 7. Configuration

`config/default.yaml` holds the dataset path, target and split targets, split ratios, row-cleaning
rules, clip bound, leakage exclusions, training schedule (epochs, batch size, patience, freeze
epochs, learning rates, device, logging), per-model `sequence_length`, `latent_channels_per_block`,
`adapter_hidden_width`, `pretrained`, and `freeze_pretrained` (Chronos-2 ships frozen because full
unfreezing produced non-finite losses on Apple MPS), and the reporting thresholds.
`device: auto` picks CUDA, then Apple MPS, then CPU. MOMENT is installed with `pip install --no-deps momentfm` (see `requirements.txt`).

## 8. Tests

```bash
python -m unittest discover -s tests -v
```

They run on synthetic fixtures with a tiny stand-in backbone: row construction and label/input
alignment, cleaning, chronological splitting, train-only scaling, adapters, the training loop and
its terminal output, the non-finite-loss guard, baselines, metrics, rankings and the offline report
CLI. Real backbone forward/backward/reload and any model fitting need the model environment
(`pip install -r requirements.txt`).

## Topic 2 calendar-week forecasting upgrade

`train_compare.py` runs the original Chronos-2, Granite TTM and MOMENT comparison. Its adapters turn a single brand-week's features into a learned sequence. The additional entry point, `train_calendar.py`, gives each time step a calendar date. It reuses the same pretrained Granite checkpoint and the existing BGE and CLIP features. Selecting a model for the watchlist is a separate decision based on how accurately each candidate ranks the portfolio during validation.

Run from this directory with the project Python dependencies installed. On Apple Silicon the default uses two CPU threads. The default experiment downloads IBM Granite's small 52-week checkpoint on first use. A local copy can be passed with `--granite-checkpoint PATH`.

```bash
python train_calendar.py
python train_calendar.py --release-delay-weeks 1
python train_calendar.py --target bmi
```

The primary target is `bmi_raw`. Its existing 30-brand portfolio includes both Jellycat and Stanley, the two brands named in the course Q&A. The separate `bmi` portfolio covers a different set of 30 brands. The command checks the encoder features and outcomes against the saved split arrays before fitting. It uses the checked-in train/validation/test dates. All predictions have a one-week horizon and use a fixed training fit. Later forecast origins may use observations that have since become available.

The history Ridge uses each brand's preceding 13 weekly outcomes and longer lags at 26, 51, 52 and 53 weeks. Missing calendar weeks have an explicit indicator. The external inputs include search changes, posting activity, availability and mean-pooled features from BGE and CLIP. The comparison includes persistence, history alone, external signals alone, history with search, history with search and social inputs, an eight-week pooled GRU, the pretrained Granite forecast, and a multimodal Ridge combining the Granite forecasts with the other inputs. Granite receives 52 actual calendar weeks of BMI and search separately, with an observation mask and the weekly frequency token. Its weights are frozen. The supervised readout learns from training outcomes only.

The default assumes a weekly BMI becomes available at Sunday close. The delay experiment moves every BMI lag back one additional week and excludes training and selection outcomes unavailable at the first validation and test forecast origins respectively. Publication dates, historical revisions and the upstream construction of the BMI and search series still need confirmation from the data producer. The recent observation is backfilled with the training mean for persistence if the required week is missing.

### Findings on the primary portfolio

With BMI available at Sunday close, the history-only Ridge earned the highest validation rank correlation (0.367) and produced the primary watchlist. With publication delayed by one week, 15 validation weeks had outcomes available for model selection. Ridge using both BMI history and search ranked highest on those weeks. Its test rank correlation was 0.268 and its MAE was 6.637. These are two timing assumptions applied to the same portfolio. [Delay experiment metrics](outputs/calendar/bmi_raw/delay_1/metrics.csv)

Each test week ranks 30 brands. The 31 test weeks contain 930 forecasts. Model selection uses mean weekly Spearman correlation on the preceding 16 validation weeks. Precision at eight measures how many of the eight forecast leaders actually finish in the top eight.

| Model | Validation weekly Spearman | Test weekly Spearman | Test MAE | Test precision at eight |
|---|---:|---:|---:|---:|
| Original Granite row model | 0.258 | 0.120 | 7.026 | 28.6% |
| Original Chronos-2 row model | −0.031 | −0.057 | 6.779 | 21.0% |
| Original MOMENT row model | 0.024 | 0.011 | 6.778 | 25.4% |
| History Ridge, selected on validation | 0.367 | 0.251 | 6.576 | 38.3% |
| History and search Ridge | 0.357 | 0.270 | 6.624 | 37.5% |
| History, search and social Ridge | 0.334 | 0.256 | 6.724 | 34.3% |
| Multimodal GRU | 0.244 | 0.134 | 7.535 | 35.5% |
| Frozen Granite on calendar BMI alone | 0.184 | 0.048 | 6.988 | 29.0% |
| Multimodal Ridge with frozen Granite predictions | 0.332 | 0.249 | 6.722 | 35.1% |

History accounted for most of the improvement. The training-mean baseline scored 6.778 test MAE. Adding Granite outputs to the otherwise identical multimodal Ridge changed test MAE from 6.724 to 6.722 and weekly Spearman from 0.256 to 0.249. Evidence for an additional contribution from Granite or social features is weak. Across the 31 previously examined test weeks, the paired mean rank-correlation gain for history Ridge relative to original Granite was 0.131 (descriptive 95% interval 0.056 to 0.203, circular bootstrap sampling four consecutive weeks per block, 10,000 resamples, seed 42).

The selected primary forecast's weekly rank correlation with *next-week search growth* averaged 0.119 in validation and 0.059 in test. This check orders brands by change in search interest divided by each brand's training-period standard deviation of weekly changes. It measures agreement with a search proxy. Sales outcomes and independently verified demand rankings are unavailable. On the secondary BMI portfolio, validation selected persistence; its test weekly Spearman fell to 0.114 against the original Granite's 0.169.

Results appear in `outputs/calendar/<target>/delay_<weeks>/`. The metrics table covers all candidates. The predictions file contains the selected model's rolling forecasts and the latest complete portfolio forecast. The watchlist includes rank, forecast revision versus the previous forecast, and forecast change versus the latest available observed BMI. The available inputs end with the week starting 9 November 2026 for the primary forecast, which targets the week starting 16 November. The search verification file gives per-week agreement and coverage. The run manifest records selection and timing. Use `--skip-granite` for the offline comparison without the checkpoint, saved to a directory ending in `_light`.
