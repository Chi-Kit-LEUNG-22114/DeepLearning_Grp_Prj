# Transfer Learning Pipeline and Model Evaluation

**Part 2 of the project report — encoding-to-transfer handoff, model adaptation, training, and evaluation**  
**Prepared:** 2026-12-01  
**Run artifacts:** 2026-11-30  
**Targets:** next-week `bmi` and `bmi_raw`

> **Scope and connection to Part 1.** This report documents the transfer-learning part of the project. It starts from the joint brand-week dataset produced by the encoding pipeline; it does not replace or rewrite [`Report_Data_and_Encoding_Embedding_part.md`](Report_Data_and_Encoding_Embedding_part.md), which documents source aggregation, JSON construction, encoders, weekly pooling, and the 268-column encoder output. Together, the two reports describe the data path from the source tables to model evaluation.

## 1. Executive summary

The transfer task consumes one brand-week feature row and predicts one supplied next-week BMI label. The encoder's joint table has the form

```text
[brand_id, week_start, target_period | bmi, bmi_raw | x_1, ..., x_268]
```

The transfer loader reads the joint table and its manifest, keeps the two label columns out of the features, excludes leakage-prone inputs, and selects 166 inputs from seven feature groups. Each target is trained as a separate task:

```text
X: [batch, 166]  →  model-specific adapters/backbone  →  one scalar prediction
y: [batch]       =  bmi OR bmi_raw
```

The split is chronological by **unique input-week date**, not random by row: 108 train weeks, 16 validation weeks, and 31 test weeks (70:10:20 by date). The target-specific sample counts are `3,135 / 480 / 930` for `bmi` and `3,240 / 480 / 930` for `bmi_raw`.

Three pretrained backbones were evaluated: IBM Granite TTM r2.1, Chronos-2, and MOMENT-1-large. TTM was fine-tuned after three frozen-backbone epochs; pretrained Chronos-2 stayed frozen throughout the actual runs; MOMENT used three staged fine-tuning phases. MOMENT was run with both concat fusion and a separate gated-fusion ablation. TTM and Chronos-2 scratch controls and training-mean/Ridge baselines were also evaluated.

On the 930-row test split, all pretrained model MAEs were near the training-mean baseline. The best test MAE was from the **Chronos-2 scratch control** on both targets: 3.0784 for `bmi` and 6.6578 for `bmi_raw`. Gated MOMENT was a modest single-seed `bmi` result (MAE 3.0911, R² 0.0482), but was not better than concat on `bmi_raw`. These are weak-signal results, not evidence of dependable forecasting skill or a production-ready model.

## 2. Transfer-learning input and target contract

### 2.1 Encoder-to-transfer handoff

The transfer project reads:

```text
brand_momentum_encoder/output/dataset/brand_week_dataset.parquet
brand_momentum_encoder/output/dataset/dataset_manifest.json
```

The manifest, rather than a guessed column prefix, identifies the exact `y_columns` and ordered `x_columns`. The loader checks that target columns do not overlap the input list, validates unique `(brand_id, week_start)` keys, and uses the labels and inputs from the same row. The legacy separate label CSV is not the transfer pipeline's label source.

Part 1 documents how the encoder's 268 input columns are formed. For transfer, the default multimodal selection excludes 102 columns, including post-publication engagement snapshots and engagement-weighted summaries. The resulting 166 input channels are grouped as follows:

| Transfer input group | Width | Examples/content |
|---|---:|---|
| `comments_bge` | 24 | Reduced BGE-M3 comment features |
| `images_clip` | 15 | Reduced CLIP thumbnail features |
| `titles_bge` | 32 | Reduced BGE-M3 title features |
| `titles_clip` | 64 | Reduced CLIP title features |
| `numeric_context` | 3 | Retained count/context features |
| `availability_quality` | 9 | Social/modality and image-text availability flags |
| `search_trends` | 19 | Weekly Trends value, backward-looking covariates, and availability |
| **Total X width** | **166** | One row per brand-week |

These are already pooled and reduced weekly features, not raw embeddings. The 166 channels are not globally L2-normalized as one vector. Encoder PCA and numeric/Trends preprocessing are fitted using training dates only, through `2025-12-08`. At transfer preparation, non-finite inputs are median-imputed and standardized using training samples; standardized inputs are clipped to ±10. The selected label is separately standardized using its training-split mean and standard deviation. Metrics are inverse-scaled and reported in original BMI units.

### 2.2 Targets

The two outputs are alternative labels, not two outputs predicted together:

- **`bmi`:** the supplied next-week BMI label.
- **`bmi_raw`:** the separate supplied next-week raw-BMI label.

Each model/target combination has its own trained checkpoint and target scaler. A model returns one predicted scalar for the selected target. The two targets cover different brand cohorts (30 brands each, one in common), so their results should be compared within target rather than treated as two measurements on an identical panel.

## 3. Cleaning and chronological split

Joint cleaning is performed before the target-specific samples are selected. Its ordered rules are: drop a row with neither finite `bmi` nor finite `bmi_raw`; drop a row with more than 50% non-finite selected inputs; then drop a row missing the required finite Google Trends input. The saved split manifest records:

| Cleaning step | Rows |
|---|---:|
| Joint dataset input | 9,322 |
| No finite label in either target | −272 |
| More than 50% missing selected inputs | 0 |
| Missing required Google Trends input | −10 |
| **Rows kept for split assignment** | **9,040** |

The dates are sorted and divided by unique `week_start`, using 70% / 10% / 20% date fractions. In practice this yielded 108 / 16 / 31 weeks. A brand-week with no selected target is not included in that target's sample, even if it helps establish the shared date plan.

| Split | Date order and inclusive range | Unique weeks | `bmi` samples | `bmi_raw` samples |
|---|---|---:|---:|---:|
| Train | Earliest; 2023-11-20–2025-12-08 | 108 | 3,135 | 3,240 |
| Validation | Next; 2025-12-15–2026-03-30 | 16 | 480 | 480 |
| Test | Latest; 2026-04-06–2026-11-02 | 31 | 930 | 930 |
| **Total labeled samples** |  | **155** | **4,545** | **4,650** |

`split_targets: [bmi, bmi_raw]` makes the boundaries shared across targets. The split basis is the input week, not the future target-period date. No row-level random shuffle is used to assign splits; training batches are shuffled after the date split is fixed.

### Leakage and preprocessing safeguards

- The joint table and manifest keep labels structurally separate from X.
- The label and feature row remain aligned; the pipeline does not join labels from a second table.
- The chronological split is reused for every target/model comparison.
- Encoder PCA and scaler artifacts are checked for a training-date fit through the shared training cutoff.
- Transfer feature imputation/scaling and target scaling are fit on training samples only.
- Late engagement snapshots and engagement-weighted embedding summaries are excluded; these could use post-publication data.
- Google Trends inputs are backward-looking. The encoding report documents the comment cutoff and other upstream timing rules.
- The test metrics are calculated after the best validation checkpoint has been restored; validation selects training checkpoints, not the test set.

## 4. How the pretrained models were adapted

### 4.1 What “head replacement” means in this implementation

These checkpoints were pretrained for time-series tasks, not for the project's seven heterogeneous feature blocks. The implementation does **not** replace seven original model input heads—none of the backbones had one input head per project modality. Instead, it adds **seven new modality adapter MLPs per model instance**, one for each selected feature group, and maps the 166-value row into the tensor format expected by that backbone.

At the task output, each model instance has a new BMI-specific regression readout producing **one scalar**. This is not an identical operation across all three original architectures:

- TTM's internal 16-step, seven-channel forecast remains part of its learned representation; a new scalar regression head combines that forecast with pooled backbone states.
- Chronos-2's pretrained encoder is called through its `encode` path. Its contextual query representations and normalization statistics feed a new scalar regression head; the pretrained probabilistic forecast output is not the final task output.
- MOMENT's checkpoint was pretrained for reconstruction; this task calls its embedding path and uses the pooled encoder embeddings, not its reconstruction or forecasting output. A new scalar head maps the pooled representation to the selected BMI target.

The `bmi` and `bmi_raw` versions are trained separately. In gated MOMENT, an additional mask-aware fusion MLP is inserted before the final scalar linear layer; the final output width remains one.

All adapter sequence positions are **learned pseudo-series positions**, not previous calendar weeks. The transfer task is not a 52-week-history forecasting task.

### 4.2 Architecture and dimensions

`B` denotes batch size. The dimensions below describe the implemented path from one selected X row to its scalar output.

| Backbone and pretrained task | Added input adapters and model input | Representation passed to new readout | New task output |
|---|---|---|---|
| **TTM r2.1** — `ibm-granite/granite-timeseries-ttm-r2`, revision `52-16-ft-r2.1`; pretrained TinyTimeMixer forecasting checkpoint; `d_model=20`, 12 mixer layers | Seven adapters, each `Linear(d_group→64) → GELU → Dropout → Linear(64→52)`. One channel per group. Concatenate to **`[B,52,7]`**; TTM context length 52, frequency token 9. | Backbone hidden state is mean-pooled over patches: `7×20=140`; TTM's internal inverse-scaled forecast contributes `7×16=112`; concatenated readout input is **252**. | New scalar MLP: `LayerNorm(252) → Linear(128) → GELU → Dropout → Linear(64) → GELU → Dropout → Linear(1)`. TTM's internal forecast is a feature, not the final BMI output. |
| **Chronos-2** — `autogluon/chronos-2`, forecasting-pretrained core encoder; `d_model=768`, 12 transformer layers | Seven adapters, each produces two pseudo-series. Concatenate to **`[B,32,14]`** (32 is a multiple of the 16-step patch size). | One final contextual query token per variate, plus its `loc` and `log(scale)`, is averaged within each 2-variate group. Readout input is **`7×(768+2)=5,390`**. | New scalar MLP: `LayerNorm(5,390) → Linear(192) → GELU → Dropout → Linear(96) → GELU → Dropout → Linear(1)`. |
| **MOMENT-1-large, concat** — `AutonLab/MOMENT-1-large`, reconstruction-pretrained T5 encoder called through its embedding path; `d_model=1,024`, 24 encoder blocks | Seven adapters, one channel per group, each generates 64 positions. Input to MOMENT is **`[B,7,64]`**, giving 8 patches of length 8 per channel. | Mean over 8 embedding patches, plus per-channel RevIN mean and log-scale: **`[B,7,1,026]`**, flattened to **7,182**. | New scalar head: `LayerNorm(7,182) → Linear(256) → GELU → Dropout(0.1) → Linear(1)`. |
| **MOMENT-1-large, gated ablation** | Same MOMENT backbone input, **`[B,7,64]`**; requires a corresponding raw modality-presence mask. | Seven `[1,026]` block representations are gated over present modalities, concatenated with seven mask bits, then fused to width 256. Weighted vectors are concatenated, not summed. | Fusion MLP plus a final **`Linear(256→1)`**. Absent modalities receive zero weight. |

The stable adapter order is `search_trends (19) → comments_bge (24) → images_clip (15) → titles_bge (32) → titles_clip (64) → numeric_context (3) → availability_quality (9)`. Each adapter is trained on the task data, not taken from pretraining.

### 4.3 Pretrained parameters retained and fine-tuned

| Model | Pretrained backbone retained | New task-specific modules | Actual pretrained training policy |
|---|---:|---|---|
| TTM r2.1 | 70,972 parameters; the real checkpoint was verified to retain these at the configured 7 channels | Seven adapters and new scalar head; approximately 0.076M new parameters | Backbone frozen for first 3 epochs, then all trainable |
| Chronos-2 | Approximately 119.48M parameters | Seven adapters and new scalar head; approximately 1.1M new parameters | Backbone frozen for all actual pretrained runs; adapters/head train |
| MOMENT-1-large | Approximately 341.24M total; the unused 32.9M token-embedding table remains frozen | Seven adapters and new head; approximately 1.894M parameters for concat, 2.126M for gated | Three stages: frozen backbone; top 4 blocks; then full eligible encoder fine-tuning |

“Retained” refers to the pretrained backbone initialization, not to all weights being updated during training. MOMENT's verified trainable parameter counts are about 1.89M in the frozen-backbone stage, 53.28M in the top-block stage, and 310.23M in full fine-tuning (the unused token embedding remains frozen). The TTM and Chronos totals are documented in the repository's model audit and verified with the actual checkpoint wrappers.

### 4.4 Important operational deviations from a generic fine-tuning plan

- **Chronos-2 stayed frozen.** Earlier full-backbone fine-tuning on Apple MPS produced non-finite loss. The actual pretrained configuration therefore froze the full 119.48M-parameter core and trained only the adapters and BMI head. The scratch controls are a different experiment: their random backbone was trainable.
- **MOMENT gated fusion is an ablation.** It is mask-aware and trained separately under `ablations/moment_gated_fusion/`. Gated runs prepare mask-bearing arrays; concat runs reuse the existing shared arrays.
- **No MOMENT scratch control was run.** Therefore the MOMENT fusion comparison cannot isolate the effect of pretrained MOMENT weights versus a random MOMENT backbone.

## 5. Training procedure and machine

### 5.1 Common optimization and checkpoint selection

The trainer uses PyTorch and `HuberLoss` on the training-standardized target. At inference/evaluation, predictions are transformed back to original BMI units. The common settings were:

| Setting | Value |
|---|---|
| Random seed | 42 |
| Optimizer | AdamW |
| Weight decay | `1e-4` |
| Gradient clipping | Global norm 1.0 |
| TTM batch size | 8 |
| Chronos-2 batch size | 2 |
| MOMENT batch size | 8 |
| Generic TTM/Chronos epoch limit | 40, with validation early stopping |
| TTM/Chronos patience | 7; minimum validation-Huber improvement `1e-4` |
| MOMENT stage limits | 15 + 15 + 10 epochs; patience 5 per stage |
| Feature standardization clip | ±10 |

Each training batch produces one optimizer update; the last partial batch is retained. The best neural checkpoint is selected by validation Huber loss. TTM and Chronos-2 use one early-stopping counter across their stages. MOMENT has stage-specific early stopping and restores the best checkpoint so far before starting the next stage. The test split is evaluated after training and checkpoint restoration.

Learning rates:

| Model/stage | Backbone LR | Adapter/head LR |
|---|---:|---:|
| TTM first 3 frozen epochs | — | `1e-3` |
| TTM fine-tune | `1e-5` | `1e-3` |
| Chronos-2 pretrained (frozen throughout) | — | `1e-3` |
| MOMENT `adapter_head` | — | `1e-3` |
| MOMENT `top_blocks` (last 4 of 24 + final norm) | `1e-5` | `3e-4` |
| MOMENT `full_finetune` | `2e-6` | `1e-4` |

### 5.2 Actual epochs, updates, and best-checkpoint losses

The table gives what the saved histories show—not the maximum epoch budget. “Huber train/val” is the loss at the best validation-Huber checkpoint, in standardized-target units. `Steps/epoch` is `ceil(train samples / batch size)`; optimizer updates are steps per epoch times epochs actually executed.

| Target | Model / fusion | Executed epochs by phase | Best epoch / phase | Batch; steps/epoch | Updates | Huber train / validation |
|---|---|---|---|---:|---:|---:|
| `bmi` | TTM pretrained | 3 head-only + 15 fine-tune = 18 | 11 / fine-tune | 8; 392 | 7,056 | 0.3007 / 0.3444 |
| `bmi` | Chronos-2 pretrained | 8 head-only = 8 | 1 / head-only | 2; 1,568 | 12,544 | 0.3441 / 0.3755 |
| `bmi` | MOMENT concat | 7 adapter/head + 5 top-block + 5 full = 17 | 2 / adapter/head | 8; 392 | 6,664 | 0.3283 / 0.3755 |
| `bmi` | MOMENT gated | 6 adapter/head + 15 top-block + 5 full = 26 | 16 / top-block | 8; 392 | 10,192 | 0.2999 / 0.3365 |
| `bmi_raw` | TTM pretrained | 3 head-only + 25 fine-tune = 28 | 21 / fine-tune | 8; 405 | 11,340 | 0.3709 / 0.5602 |
| `bmi_raw` | Chronos-2 pretrained | 11 head-only = 11 | 4 / head-only | 2; 1,620 | 17,820 | 0.4177 / 0.5813 |
| `bmi_raw` | MOMENT concat | 7 adapter/head + 5 top-block + 5 full = 17 | 2 / adapter/head | 8; 405 | 6,885 | 0.4169 / 0.5814 |
| `bmi_raw` | MOMENT gated | 15 adapter/head + 6 top-block + 7 full = 28 | 23 / full fine-tune | 8; 405 | 11,340 | 0.3820 / 0.5534 |

These recorded histories also show why “maximum epochs” should not be reported as if every run used the full budget. For example, pretrained Chronos-2 used 8 and 11 epochs, respectively, and remained head-only because its backbone was frozen by configuration.

### 5.3 Execution hardware and software

The training summaries record `device: mps`. This computer is an **Apple MacBook Air with an Apple M5 chip, 10 CPU cores, and 24 GB unified memory**; PyTorch's MPS (Metal) backend was available. The project training environment recorded:

- Python 3.12.10
- PyTorch 2.14.0
- Transformers 4.57.6
- Granite TSFM 0.3.12
- Chronos Forecasting 2.3.2
- `momentfm` 0.1.4

The MOMENT package was installed with `pip install --no-deps momentfm` because its pinned dependency versions conflict with the project's working environment. Granite TSFM 0.3.12 declares a `torch<2.12` constraint while the run used PyTorch 2.14.0; the run and checkpoint reload smoke tests succeeded here, but this compatibility should be revalidated in a rebuilt environment.

## 6. Evaluation protocol and saved artifacts

### 6.1 Metrics and rank definition

Validation and test metrics are computed on the same target-specific rows for each model, in original BMI units:

- **MAE** and **RMSE** measure scalar prediction error.
- **R²**, **Pearson**, and **Spearman** measure fit and overall association.
- **Date Spearman** is the mean within-date brand-rank correlation over the split dates.
- **Mean absolute rank error** compares per-date predicted and actual brand ranks.
- **Top-quartile precision@k / recall@k** compare the predicted and actual top 25% of brands on each date (`k = ceil(brands × 0.25)`).
- A supplementary high-momentum precision/recall/F1 is also written. With no fixed business cutoff configured, it uses that evaluated split's actual median; it is descriptive, not an operational threshold.

**Ranking index in the tables below:** systems are sorted by unrounded MAE within each target and split; rank **1 is the lowest MAE**. These ranks include pretrained systems, the MOMENT gated ablation, the available scratch controls, and the two baselines. This is a transparent single-metric ordering—not a composite score. MAE rank does not imply that one model wins on every ranking/correlation metric.

### 6.2 Checkpoint selection and ranking results

#### Validation — `bmi` (n = 480; 16 dates)

| MAE rank | System | MAE | RMSE | R² | Spearman | Date Spearman | Top-25% P@k |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | MOMENT gated (ablation) | 3.3604 | 5.7649 | 0.1257 | 0.2298 | 0.2153 | 0.4375 |
| 2 | TTM pretrained | 3.4014 | 5.8374 | 0.1036 | 0.2694 | 0.2588 | 0.4844 |
| 3 | TTM scratch | 3.4468 | 5.7956 | 0.1163 | 0.2141 | 0.2358 | 0.4531 |
| 4 | Chronos-2 pretrained | 3.6006 | 6.1659 | -0.0002 | -0.0334 | 0.0011 | 0.3125 |
| 5 | MOMENT concat | 3.6031 | 6.1654 | -0.0000 | -0.0808 | -0.0909 | 0.3672 |
| 6 | Chronos-2 scratch | 3.6140 | 6.1484 | 0.0055 | 0.0705 | 0.0365 | 0.1406 |
| 7 | Training mean | 3.6165 | 6.1668 | -0.0005 | — | — | 0.2266 |
| 8 | Ridge | 3.6561 | 5.9464 | 0.0698 | 0.2271 | 0.2407 | 0.4922 |

#### Test — `bmi` (n = 930; 31 dates)

| MAE rank | System | MAE | RMSE | R² | Spearman | Date Spearman | Top-25% P@k |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | Chronos-2 scratch | 3.0784 | 5.2916 | 0.0388 | 0.2398 | 0.2214 | 0.2258 |
| 2 | MOMENT gated (ablation) | 3.0911 | 5.2654 | 0.0482 | 0.1901 | 0.1706 | 0.3911 |
| 3 | MOMENT concat | 3.1584 | 5.4237 | -0.0098 | -0.0100 | -0.0179 | 0.3629 |
| 4 | Training mean | 3.1587 | 5.4421 | -0.0167 | — | — | 0.2097 |
| 5 | Chronos-2 pretrained | 3.1620 | 5.4186 | -0.0080 | -0.0823 | -0.0669 | 0.3145 |
| 6 | TTM pretrained | 3.1669 | 5.4056 | -0.0031 | 0.1668 | 0.1692 | 0.3750 |
| 7 | TTM scratch | 3.2055 | 5.4448 | -0.0177 | 0.2078 | 0.2106 | 0.4194 |
| 8 | Ridge | 3.4548 | 5.6461 | -0.0944 | 0.1248 | 0.1355 | 0.3911 |

#### Validation — `bmi_raw` (n = 480; 16 dates)

| MAE rank | System | MAE | RMSE | R² | Spearman | Date Spearman | Top-25% P@k |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | MOMENT gated (ablation) | 7.6269 | 9.5229 | 0.0514 | 0.2386 | 0.2623 | 0.3672 |
| 2 | TTM scratch | 7.6795 | 9.5522 | 0.0456 | 0.2251 | 0.2423 | 0.3516 |
| 3 | TTM pretrained | 7.6866 | 9.5945 | 0.0371 | 0.2413 | 0.2581 | 0.3516 |
| 4 | Chronos-2 scratch | 7.7339 | 9.6522 | 0.0255 | 0.1724 | 0.1944 | 0.3281 |
| 5 | Chronos-2 pretrained | 7.8362 | 9.7785 | -0.0002 | -0.0196 | -0.0311 | 0.2500 |
| 6 | MOMENT concat | 7.8381 | 9.7777 | -0.0000 | 0.0033 | 0.0243 | 0.2734 |
| 7 | Training mean | 7.8393 | 9.7777 | 0.0000 | — | — | 0.2188 |
| 8 | Ridge | 7.8762 | 9.8051 | -0.0056 | 0.1555 | 0.1794 | 0.3203 |

#### Test — `bmi_raw` (n = 930; 31 dates)

| MAE rank | System | MAE | RMSE | R² | Spearman | Date Spearman | Top-25% P@k |
|---:|---|---:|---:|---:|---:|---:|---:|
| 1 | Chronos-2 scratch | 6.6578 | 8.3925 | 0.0246 | 0.1516 | 0.1586 | 0.3306 |
| 2 | Training mean | 6.7775 | 8.4978 | 0.0000 | — | — | 0.2500 |
| 3 | MOMENT concat | 6.7780 | 8.4979 | -0.0000 | -0.0116 | 0.0110 | 0.2540 |
| 4 | Chronos-2 pretrained | 6.7793 | 8.4988 | -0.0002 | -0.0488 | -0.0570 | 0.2097 |
| 5 | MOMENT gated (ablation) | 6.7971 | 8.5181 | -0.0048 | 0.1265 | 0.1438 | 0.3145 |
| 6 | TTM scratch | 6.8485 | 8.5478 | -0.0118 | 0.1594 | 0.1722 | 0.3347 |
| 7 | TTM pretrained | 7.0260 | 8.8455 | -0.0835 | 0.1064 | 0.1198 | 0.2863 |
| 8 | Ridge | 7.4788 | 9.4930 | -0.2479 | 0.1034 | 0.1128 | 0.2903 |

The constant training-mean predictor has no meaningful Spearman/date-rank correlation; its top-k result is tie-dependent and should not be interpreted as genuine brand ranking. Top-k metrics are descriptive and use only 16 or 31 dates. The binary median-threshold precision/recall is also descriptive: it does not use a fixed business cutoff, and constant/near-constant predictions can make precision undefined or recall degenerate.

### 6.3 Interpretation

1. **The main pretrained comparison is close to the mean baseline.** On `bmi`, pretrained TTM, Chronos-2, and MOMENT concat test MAEs were 3.1669, 3.1620, and 3.1584; the training-mean baseline was 3.1587. On `bmi_raw`, the corresponding MAEs were 7.0260, 6.7793, and 6.7780; the mean baseline was 6.7775.
2. **The scratch controls matter.** Chronos-2 scratch ranked first by test MAE for both targets (3.0784 and 6.6578). This does not prove a general benefit from random initialization, but it does show that pretraining did not reliably improve the observed test MAE.
3. **MOMENT gating was target-dependent.** It ranked second in `bmi` test MAE (3.0911) and fifth in `bmi_raw` test MAE (6.7971). Its `bmi` test R² was 0.0482, while its `bmi_raw` test R² was -0.0048. Both results are single-seed results over 31 dates.
4. **No strong generalization claim is justified.** Test R² is near zero for the primary pretrained runs, with most values slightly negative. The small positive R² values should be treated as exploratory, not reliable predictive skill.
5. **Gating learned a very different pattern by target.** On `bmi`, present-block test mean weights were about 0.731 Trends, 0.184 availability/quality, 0.278 CLIP titles, 0.079 BGE titles, 0.160 BGE comments, 0.192 CLIP images, and 0.0001 numeric context. On `bmi_raw`, Trends received about 0.999 of the mean present-block weight and the other blocks were near zero. Conditional means need not sum to one because modalities have different presence rates. Absent modalities received exactly zero weight.
6. **Pretraining is not isolated for MOMENT.** No MOMENT from-scratch run was included. Comparing MOMENT concat and gated answers which fusion variant did better on this split; it does not establish whether pretrained MOMENT weights outperform random MOMENT weights.

## 7. Evaluation artifacts and reproducibility

### 7.1 Output files

The runs save model weights, model/backbone configuration, transfer preprocessing and target scaling, training history, predictions, and evaluation summaries. Principal checkpoint locations:

```text
brand_momentum_transfer_learning/outputs/models/ttm/best/                  # bmi, pretrained
brand_momentum_transfer_learning/outputs/models/chronos2/best/             # bmi, pretrained
brand_momentum_transfer_learning/outputs/models/moment/best/               # bmi, concat
brand_momentum_transfer_learning/outputs/ablations/moment_gated_fusion/models/moment/best/
brand_momentum_transfer_learning/outputs/bmi_raw/models/ttm/best/
brand_momentum_transfer_learning/outputs/bmi_raw/models/chronos2/best/
brand_momentum_transfer_learning/outputs/bmi_raw/models/moment/best/       # concat
brand_momentum_transfer_learning/outputs/bmi_raw/ablations/moment_gated_fusion/models/moment/best/
```

Each model directory includes files such as `model.safetensors`, `model_config.json`, `preprocessing.json`, `training_summary.json`, `metrics.json`, `validation_predictions.csv`, `test_predictions.csv`, and evaluation exports (ranked predictions, per-brand metrics, rank metrics, error cases, and watchlists). Gated MOMENT also writes `gate_summary.json`. Scratch TTM/Chronos-2 checkpoints and their metrics are isolated below `outputs/ablations/from_scratch/` and `outputs/bmi_raw/ablations/from_scratch/`.

The saved validation/test tables were re-evaluated with `evaluate_results.py`; the offline evaluator checks that compared models use the same brands, dates, target periods, and actual values. Checkpoint reload smoke tests ran `predict.py` on a one-row joint-dataset example for the eight pretrained target/model/fusion checkpoints and produced finite predictions.

### 7.2 Reproduction commands

The first-half report contains the source-refresh and dense-encoder commands. From the transfer project directory, the actual model families and target-specific runs can be reproduced with:

```bash
cd brand_momentum_transfer_learning

# Shared row-level data, TTM and Chronos-2 pretrained models, both targets
python train_compare.py --config config/default.yaml --models ttm chronos2
python train_compare.py --config config/default.yaml --target bmi_raw --models ttm chronos2

# MOMENT concat, then the separate gated ablation
python train_compare.py --models moment --skip-prepare
python train_compare.py --models moment --skip-prepare --target bmi_raw
python train_compare.py --models moment --fusion gated
python train_compare.py --models moment --fusion gated --target bmi_raw

# Scratch controls actually included for TTM and Chronos-2 (no MOMENT scratch run)
python train_compare.py --models ttm chronos2 --from-scratch
python train_compare.py --target bmi_raw --models ttm chronos2 --from-scratch

# Rebuild exported evaluation tables from saved predictions
python evaluate_results.py --split validation
python evaluate_results.py --split test
python evaluate_results.py --split validation --target bmi_raw
python evaluate_results.py --split test --target bmi_raw
```

MOMENT requires `pip install --no-deps momentfm` in the recorded environment. The concat commands reuse the corresponding saved shared arrays. The gated commands intentionally do not use `--skip-prepare`: they prepare availability masks and isolate artifacts under the gated-fusion ablation roots.

### 7.3 Reproducible pipeline diagram

This Mermaid block records the transfer flow and can recreate the diagram. Paste it into a Mermaid-enabled Markdown viewer or the Mermaid Live Editor. It documents the executed row-level workflow; the sequence axes inside the models are pseudo-series positions, not historical weeks.

```mermaid
flowchart LR
  A["Encoder joint dataset<br/>metadata | bmi, bmi_raw | 268 X"] --> B["Read manifest<br/>assert y and x disjoint"]
  B --> C["Select 166 X channels<br/>7 feature groups"]
  C --> D["Joint clean and split by sorted week_start<br/>70% train / 10% validation / 20% test"]
  D --> E["Train-only impute/scale/clip X<br/>standardize selected y"]
  E --> F["Seven learned modality adapters"]
  F --> T["TTM r2.1<br/>[B,52,7]"]
  F --> C2["Chronos-2<br/>[B,32,14]"]
  F --> M["MOMENT-1-large<br/>[B,7,64]"]
  T --> T1["Huber train; validation early stop<br/>restore best; scalar output"]
  C2 --> C21["Frozen pretrained encoder<br/>adapters/head trained; scalar output"]
  M --> M1["Concat path<br/>3-stage fine-tuning; scalar output"]
  M --> M2["Gated path (ablation)<br/>availability masks + fusion MLP"]
  T1 --> V["Validation and test evaluation"]
  C21 --> V
  M1 --> V
  M2 --> V
  V --> R["MAE/RMSE/R² and rank metrics<br/>CSV, JSON, predictions, checkpoints"]
```

## 8. Limits and provenance notes

- This is a single random seed (42) and a single chronological holdout with 31 test dates. Brands repeat over time, so test rows are temporally related and are not independent observations. Multi-seed and/or rolling-origin evaluation would be needed to estimate stability.
- Because the adapters turn a single weekly feature vector into a learned pseudo-series, a pretrained time-series backbone is being repurposed as a feature mixer. The pseudo-series has no calendar-time interpretation. Do not claim that the models consumed 52 weeks of historical BMI or social features.
- The encoder-side report notes that some legacy encoder run/feature-validation manifests are stale relative to the latest dense joint dataset. The transfer split manifest and preprocessor identify the actual dataset and require the reducer/scaler cutoff to match `2025-12-08`; for a clean end-to-end rerun, follow Part 1 and reconcile the encoder run, dataset, reducer, preprocessing, and validation manifests before submission.
- The reported high-momentum binary metrics use each evaluated split's median actual outcome because no fixed operating threshold was configured. They are not business classification results.
- MOMENT gated fusion is an ablation, not the default. The `bmi_raw` gate nearly collapsed to the always-present Trends channel, and the real-data results do not show consistent gains from gating.
- TTM/Chronos-2 scratch controls were included; MOMENT scratch was not. Consequently the three backbones are not all compared under both pretrained and random initialization.

## 9. Repository references

- Part 1: [`Report_Data_and_Encoding_Embedding_part.md`](Report_Data_and_Encoding_Embedding_part.md)
- Transfer results tables and checkpoint overview: [`TRANSFER_LEARNING_RESULTS.md`](TRANSFER_LEARNING_RESULTS.md)
- Architecture/training audit and controlled fusion diagnostic: [`AUDIT_REPORT.md`](AUDIT_REPORT.md)
- Transfer configuration: `brand_momentum_transfer_learning/config/default.yaml`
- Dataset loading, cleaning, and split: `brand_momentum_transfer_learning/src/brand_momentum_transfer/data.py`
- Model adapters and regression heads: `brand_momentum_transfer_learning/src/brand_momentum_transfer/models/`
- Training loop and checkpoint selection: `brand_momentum_transfer_learning/src/brand_momentum_transfer/training.py`
- Saved split and training records: `brand_momentum_transfer_learning/outputs/shared/split_manifest.json` and each checkpoint's `training_summary.json`
- Evaluation implementation: `brand_momentum_transfer_learning/src/brand_momentum_transfer/evaluation.py`
