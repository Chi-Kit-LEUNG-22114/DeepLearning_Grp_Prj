# Brand Momentum Transfer Learning — Dense Row-Level Results

**Run date:** 2026-11-30  
**Targets:** next-week `bmi` and `bmi_raw`  
**Models:** IBM Granite TTM r2.1, Chronos-2, and MOMENT-1-large  
**Status:** Dense encoder, TTM/Chronos comparisons and scratch controls, MOMENT concat/gated runs, baselines, evaluations, and checkpoint reload smoke tests completed.

> This report replaces the earlier 52-week-window results. Those checkpoints and metrics were from a different task and are not comparable to this row-level run.

## Executive summary

The final task uses one brand-week row of 166 inputs to predict its supplied next-week BMI scalar. Both targets use the same chronological split. Results are close to a training-mean baseline:

- For `bmi`, pretrained TTM test MAE was 3.167 and pretrained Chronos-2 3.162, compared with 3.159 for the training-mean baseline. The from-scratch Chronos-2 control scored 3.078.
- For `bmi_raw`, pretrained TTM scored 7.026 and pretrained Chronos-2 6.779, compared with 6.778 for the training-mean baseline. The from-scratch Chronos-2 control scored 6.658.
- MOMENT concat scored 3.158 (`bmi`) and 6.778 (`bmi_raw`), effectively the training-mean baseline. Gated MOMENT scored 3.091 on `bmi` but 6.797 on `bmi_raw`.
- Pretrained models did **not** show a clear, consistent advantage over the from-scratch controls. Most test R² values were near or below zero; gated MOMENT on `bmi` was a small positive exception (0.048 on one seed).

Treat these as weak-signal exploratory results, not evidence of a dependable production forecast. Dense data improves coverage substantially, but the next-week target itself remains difficult to predict. MOMENT concat/gated results are summarized in §7.

## Dense data and no-post-week handling

`embedding_json_package/build_embedding_input_dense.json` was created separately from the original JSON. Its README now records its provenance and semantics. Original periods are retained; missing brand-weeks are added with `videos: []` and zero video counts. The attach scripts fill Trends and BMI values from their source data where available.

The full encoder rerun reported:

- 9,322 brand-weeks (59 brands × 158 weeks), 7,818 posts, 6,817 comments, and 11,732 daily Trends observations ingested.
- 43 local images encoded, 7,817 titles encoded, and 3,425 eligible comments encoded across 330 posts. Captions and tags are unavailable in the source.
- 9,099 of 9,322 periods have Trends vectors; both BMI labels are retained in the joint dataset when available.
- The encoder validation report had **zero issues**.

No-post rows were **not** zeroed wholesale. Across the dense joint dataset, 7,623 rows had no posts; all 7,623 had zero `post_count_log1p` and `social_data_available=0`. Of those rows, 3,657 still had a finite `bmi` label, 3,882 had a finite `bmi_raw` label, and 7,423 had a Trends value. The model's joint row cleaner retained labeled rows with usable selected inputs and dropped only missing/unusable rows as documented below.

The encoder writes `output/dataset/brand_week_dataset.parquet` with `[brand_id, week_start, target_period | bmi, bmi_raw | x…]` and a manifest identifying the exact y and x columns. Transfer loading uses this joint file, not the legacy separate label CSV, and checks that no label column is included in x.

## Cleaning, inputs, and chronological split

The joint dataset has 9,322 rows. For the multimodal configuration, joint cleaning retained **9,040** rows:

- 272 rows with neither finite target were removed.
- 10 rows with missing required Google Trends input were removed.
- 0 rows exceeded the configured 50% non-finite-input limit.

The same unique-week 70:10:20 chronological boundaries were used for both targets and all model runs:

| Split | Input weeks | `bmi` samples | `bmi_raw` samples |
|---|---|---:|---:|
| Train (70%) | 2023-11-20–2025-12-08; 108 weeks | 3,135 | 3,240 |
| Validation (10%) | 2025-12-15–2026-03-30; 16 weeks | 480 | 480 |
| Test (20%) | 2026-04-06–2026-11-02; 31 weeks | 930 | 930 |

The two labels are distinct tasks from different brand cohorts (30 brands each, one brand in common), not two outcomes on the same panel. Their sample counts differ; their date cutoffs are shared.

The transfer feature selection retained **166 inputs in seven blocks**:

| Block | Channels |
|---|---:|
| BGE comments | 24 |
| CLIP images | 15 |
| BGE titles | 32 |
| CLIP titles | 64 |
| Numeric context | 3 |
| Availability/quality | 9 |
| Google Trends/search | 19 |

Encoder-side PCA and scalers were fitted through the shared train cutoff only; the all-weeks fallback was disabled. The transfer scaler is fitted on training samples only, and standardized inputs are clipped to ±10. Late engagement snapshots and engagement-weighted embedding summaries are excluded because their values or weights may use post-publication information.

## Model and training setup

Each example is a single 166-feature brand-week row with one future scalar label. Modality-specific adapters expand the feature blocks into learned pseudo-series for the pretrained backbones. These adapter steps are **not calendar time**; whether pretrained temporal weights help with this representation is tested using the from-scratch controls.

- **TTM:** `ibm-granite/granite-timeseries-ttm-r2`, revision `52-16-ft-r2.1`; the adapters feed a 52-step, seven-channel pseudo-series, weekly frequency token 9, and TTM's 16-step representation. The scalar regression head uses pooled backbone states and forecast features. The backbone is frozen for the first three epochs, then fine-tuned.
- **Chronos-2:** `autogluon/chronos-2`; adapters feed a 32-step, 14-variate pseudo-series, with a scalar regression head over contextual query representations and instance-normalization statistics. The pretrained backbone is kept frozen; only adapters and the BMI head train. Full unfreezing previously produced non-finite losses on MPS.
- **Shared training:** Huber loss on a training-standardized target, inverse-scaled for metrics; seed 42; up to 40 epochs; validation early stopping (patience 7); AdamW, weight decay `1e-4`, gradient clipping 1.0. TTM batch size is 8; Chronos-2 batch size is 2. Training ran on Apple MPS.
- **Baselines:** training-mean and validation-selected Ridge on the same cleaned row-level samples. A `--from-scratch` control used the same adapters, backbone architecture, split, and training protocol, but random backbone initialization and backbone training.

## Test results

Regression metrics are in the original BMI units. “Date Spearman” is mean within-date rank correlation over the 31 test weeks. Rows are ordered by target/model type.

| Target | Model | Test n | Best epoch | Val MAE | Test MAE | Test RMSE | Test R² | Spearman | Date Spearman |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `bmi` | TTM pretrained | 930 | 11 | 3.401 | 3.167 | 5.406 | -0.003 | 0.167 | 0.169 |
| `bmi` | Chronos-2 pretrained | 930 | 1 | 3.601 | 3.162 | 5.419 | -0.008 | -0.082 | -0.067 |
| `bmi` | TTM from scratch | 930 | 12 | 3.447 | 3.206 | 5.445 | -0.018 | 0.208 | 0.211 |
| `bmi` | Chronos-2 from scratch | 930 | 3 | 3.614 | **3.078** | **5.292** | **0.039** | **0.240** | **0.221** |
| `bmi` | Training mean | 930 | — | 3.616 | 3.159 | 5.442 | -0.017 | — | — |
| `bmi` | Ridge | 930 | — | 3.656 | 3.455 | 5.646 | -0.094 | 0.125 | 0.136 |
| `bmi_raw` | TTM pretrained | 930 | 21 | 7.687 | 7.026 | 8.846 | -0.084 | 0.106 | 0.120 |
| `bmi_raw` | Chronos-2 pretrained | 930 | 4 | 7.836 | 6.779 | 8.499 | -0.000 | -0.049 | -0.057 |
| `bmi_raw` | TTM from scratch | 930 | 8 | 7.679 | 6.849 | 8.548 | -0.012 | 0.159 | 0.172 |
| `bmi_raw` | Chronos-2 from scratch | 930 | 7 | 7.734 | **6.658** | **8.393** | **0.025** | **0.152** | **0.159** |
| `bmi_raw` | Training mean | 930 | — | 7.839 | 6.778 | 8.498 | 0.000 | — | — |
| `bmi_raw` | Ridge | 930 | — | 7.876 | 7.479 | 9.493 | -0.248 | 0.103 | 0.113 |

### Interpretation

- **Pretraining did not reliably help.** The from-scratch Chronos-2 control was better than pretrained Chronos-2 on both targets; TTM's pretrained version slightly beat its scratch control on `bmi` but not on `bmi_raw`.
- **Absolute lift is small.** The best result beats the training-mean baseline MAE by about 0.08 `bmi` units and 0.12 `bmi_raw` units. On `bmi_raw`, pretrained Chronos-2 MAE is essentially tied with the mean baseline.
- **R² is near zero.** Small positive test R² appeared for the from-scratch Chronos-2 controls and gated MOMENT on `bmi`; these are single-seed values and do not establish robust generalization.
- **The outcome is consistent with the target diagnostics.** Lag-1 label autocorrelation is 0.204 (`bmi`) and 0.072 (`bmi_raw`); the next-week labels are much less associated with Trends than same-week changes are. For example, `gt_slope_4` correlates 0.18/0.14 with next-week `bmi`/`bmi_raw`, while same-week Trends changes have stronger correlations (up to 0.31/0.45).

## Precision/recall and date-wise ranking

The configured high-momentum cutoff is null, so classification metrics use a **descriptive median of the evaluated split's actual labels**, not a business threshold. Chronos-2 often predicts nearly all cases on one side of that cutoff; its precision/recall should not be treated as an operational classifier.

Per-date top-quartile precision/recall (31 test dates):

| Target | TTM pretrained | Chronos-2 pretrained | TTM scratch | Chronos-2 scratch | Training mean | Ridge |
|---|---:|---:|---:|---:|---:|---:|
| `bmi` | 0.375 | 0.315 | **0.419** | 0.226 | 0.210 | 0.391 |
| `bmi_raw` | 0.286 | 0.210 | 0.335 | **0.331** | 0.250 | 0.290 |

These rankings are descriptive as well; the test set has 31 dates and the rows are temporally related.

The binary high-momentum precision/recall uses the test split's median actual label as its threshold (about 100.04 for `bmi`, 100.07 for `bmi_raw`). It is a descriptive median split, not a business cutoff. Chronos-2 pretrained predicted every test example below that threshold in these runs, so its precision is undefined and recall is 0; do not read it as a useful classifier.

## MOMENT-1-large: concat versus gated fusion

MOMENT was added as a third backbone and evaluated under both fusion methods. Each row vector is adapted into seven 64-step pseudo-series; these are learned feature-mixing slots, **not calendar-time steps**. The pretrained 341M-parameter encoder remains in the gradient path. Its embedding-task output is patch-mean pooled and passed to a scalar head: `LayerNorm → Linear(256) → GELU → Dropout(0.1) → Linear(1)`. It does not use MOMENT's forecasting output.

The staged schedule was: (1) adapters/head, backbone frozen, up to 15 epochs; (2) top four encoder blocks plus head, up to 15; (3) full encoder plus head, up to 10. Each stage used patience 5 and restored the best overall checkpoint between stages.

| Target | Fusion | Best stage / epoch | Validation MAE | Test MAE | Test RMSE | Test R² | Test Spearman | Date Spearman |
|---|---|---|---:|---:|---:|---:|---:|---:|
| `bmi` | Concat | adapter_head / 2 | 3.603 | 3.158 | 5.424 | -0.010 | -0.010 | -0.018 |
| `bmi` | Gated | top_blocks / 16 | 3.360 | 3.091 | 5.265 | 0.048 | 0.190 | 0.171 |
| `bmi_raw` | Concat | adapter_head / 2 | 7.838 | 6.778 | 8.498 | -0.000 | -0.012 | 0.011 |
| `bmi_raw` | Gated | full_finetune / 23 | 7.627 | 6.797 | 8.518 | -0.005 | 0.127 | 0.144 |

Gated fusion improved `bmi` test MAE by 0.067 BMI units and raised R² from -0.010 to 0.048. On `bmi_raw`, gated fusion was 0.019 worse than concat and effectively tied with the training-mean baseline. The improvements are single-seed results on 31 test dates, so they need multi-seed confirmation.

Gating is applied **after** MOMENT's encoder: its per-series RevIN removes input scaling, so a pre-encoder gate would not work as intended. Weighted modality vectors are concatenated with masks rather than summed. Absent modalities receive exactly zero gate weight.

- `bmi` gated test: when present, mean gate weights were Trends 0.731, availability/quality 0.184, CLIP titles 0.278, BGE titles 0.079, BGE comments 0.160, CLIP images 0.192, and numeric context about 0.0001. These conditional means need not sum to one because block presence varies.
- `bmi_raw` gated test: Trends received mean weight 0.999; other present blocks received weights near zero. This looks like a Trends-dominated solution, not evidence that learned multimodal weighting helped.
- Test mask presence was: `bmi` images 1.9%, comments 4.7%, titles 20.6%; `bmi_raw` images 0.3%, comments 9.9%, titles 26.1%. Trends and the availability block were present in all cleaned test rows.

The controlled synthetic tests in `AUDIT_REPORT.md` found gating helps when absent blocks contain random noise, but fixed standardized-zero absent blocks make concat as good or better. The real `bmi_raw` result is consistent with that caution. Gated fusion remains an ablation, not the default.

No MOMENT from-scratch control was run in this request, so the fusion experiment does not isolate MOMENT pretraining benefit. Compare the concat/gated runs with the existing TTM/Chronos and Ridge controls, and run a MOMENT `--from-scratch` control before attributing any gain to pretrained MOMENT weights.

## Checkpoints and verification

Saved pretrained checkpoints:

- `brand_momentum_transfer_learning/outputs/models/ttm/best/`
- `brand_momentum_transfer_learning/outputs/models/chronos2/best/`
- `brand_momentum_transfer_learning/outputs/bmi_raw/models/ttm/best/`
- `brand_momentum_transfer_learning/outputs/bmi_raw/models/chronos2/best/`
- `brand_momentum_transfer_learning/outputs/models/moment/best/` (concat)
- `brand_momentum_transfer_learning/outputs/ablations/moment_gated_fusion/models/moment/best/`
- `brand_momentum_transfer_learning/outputs/bmi_raw/models/moment/best/` (concat)
- `brand_momentum_transfer_learning/outputs/bmi_raw/ablations/moment_gated_fusion/models/moment/best/`

TTM/Chronos-2 from-scratch controls are saved separately under `outputs/ablations/from_scratch/` and `outputs/bmi_raw/ablations/from_scratch/`. Each checkpoint includes `model.safetensors`, model/backbone config, the fitted transfer preprocessor, training summary, and the encoder PCA/scaler artifacts used to build its inputs. MOMENT checkpoints are about 1.4 GB each.

Additional verification:

- `predict.py` reloaded all eight pretrained target/model/fusion checkpoints and generated finite predictions from a one-row joint dataset input.
- Tests pass: 10 encoder, 7 data-package, and 78 transfer tests.
- Environment used: Python 3.12, PyTorch 2.14.0, Transformers 4.57.6, Granite TSFM 0.3.12, Chronos Forecasting 2.3.2, Sentence Transformers 5.7.0; training ran on MPS.
- Compatibility caveat: Granite TSFM 0.3.12 declares `torch<2.12`; the installed PyTorch is 2.14.0. The run and smoke tests succeeded in this environment, but revalidate if rebuilding it.

## Reproduction

The dense JSON is documented at `embedding_json_package/README.md`. It preserves no-post weeks and attaches available Trends and labels without inventing them.

```bash
cd brand_momentum_encoder
python run_all.py --input-json ../embedding_json_package/build_embedding_input_dense.json

cd ../brand_momentum_transfer_learning
python diagnose_dataset.py
python train_compare.py --config config/default.yaml
python train_compare.py --config config/default.yaml --target bmi_raw
python train_compare.py --config config/default.yaml --from-scratch
python train_compare.py --config config/default.yaml --target bmi_raw --from-scratch
```

`train_compare.py` refits encoder PCA/scalers at the shared training cutoff, prepares the joint row-level samples, trains both pretrained models, and fits the mean/Ridge baselines. For business-facing precision/recall, set `reporting.high_momentum_threshold` to an agreed BMI threshold instead of the descriptive median.

MOMENT was run concat-first, then gated. Reproduce just the MOMENT runs with:

```bash
pip install --no-deps momentfm
python train_compare.py --models moment --skip-prepare
python train_compare.py --models moment --skip-prepare --target bmi_raw
python train_compare.py --models moment --fusion gated
python train_compare.py --models moment --fusion gated --target bmi_raw
```

The concat runs reuse the existing row arrays. The gated runs intentionally prepare their own mask-bearing arrays in isolated `ablations/moment_gated_fusion/` output directories; do not pass `--skip-prepare` to them.
