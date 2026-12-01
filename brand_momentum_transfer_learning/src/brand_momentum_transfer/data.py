from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


@dataclass
class PreparedSplits:
    arrays: dict[str, dict[str, np.ndarray]]
    feature_names: list[str]
    feature_groups: dict[str, list[int]]
    preprocessor: dict[str, Any]
    split_manifest: dict[str, Any]
    target_scaler: dict[str, float]


def _read_table(path: Path) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"Input table does not exist: {path}")
    if path.suffix.lower() in {".parquet", ".pq"}:
        return pd.read_parquet(path)
    if path.suffix.lower() in {".csv", ".tsv"}:
        return pd.read_csv(path, sep="\t" if path.suffix.lower() == ".tsv" else ",")
    raise ValueError(f"Supported table formats are CSV, TSV, and Parquet: {path}")


def _as_dates(values: pd.Series, name: str) -> pd.Series:
    dates = pd.to_datetime(values, errors="coerce", utc=True).dt.tz_convert(None).dt.normalize()
    if dates.isna().any():
        examples = values[dates.isna()].head(5).tolist()
        raise ValueError(f"Invalid dates in {name}; examples: {examples}")
    return dates


def _feature_group(name: str) -> str:
    if name == "google_trends" or name.startswith(("gt_", "trends_available")):
        return "search_trends"
    if name.startswith(("comment_mean__", "comment_weighted_mean__")):
        return "comments_bge"
    if name.startswith("image_embedding__"):
        return "images_clip"
    if name.startswith("title_bge__"):
        return "titles_bge"
    if name.startswith("title_clip__"):
        return "titles_clip"
    if name.startswith("caption_bge__"):
        return "captions_bge"
    if name.startswith("caption_clip__"):
        return "captions_clip"
    if name.startswith("tags_bge__"):
        return "tags_bge"
    if name.startswith((
        "image_posts_available",
        "title_posts_available",
        "caption_posts_available",
        "tag_posts_available",
        "comment_posts_available",
        "image_text_alignment_",
        "social_data_available",
    )):
        return "availability_quality"
    return "numeric_context"


# Which RAW availability flag says "this brand-week has this modality". None = always present.
# Used only by the optional gated-fusion model; the flags are read before standardization.
DEFAULT_MODALITY_MASK_COLUMNS: dict[str, str | None] = {
    "search_trends": "trends_available",
    "comments_bge": "comment_posts_available",
    "images_clip": "image_posts_available",
    "titles_bge": "title_posts_available",
    "titles_clip": "title_posts_available",
    "captions_bge": "caption_posts_available",
    "captions_clip": "caption_posts_available",
    "tags_bge": "tag_posts_available",
    "numeric_context": "social_data_available",
    "availability_quality": None,
}


def modality_masks(
    frame: pd.DataFrame, group_names: list[str], mask_columns: dict[str, str | None]
) -> np.ndarray:
    """``[N, n_groups]`` float32 availability (1 = present) from raw availability flags."""
    masks = np.ones((len(frame), len(group_names)), dtype=np.float32)
    for index, name in enumerate(group_names):
        column = mask_columns.get(name)
        if column is None:
            continue
        if column not in frame.columns:
            raise ValueError(
                f"Modality mask column {column!r} for block {name!r} is not in the table; "
                "set data.modality_mask_columns or rebuild the dataset."
            )
        values = np.asarray(frame[column], dtype=np.float64)
        masks[:, index] = (np.isfinite(values) & (values > 0.5)).astype(np.float32)
    return masks


def _resolve_mask_columns(
    group_names: list[str], data_cfg: dict[str, Any], available: set[str]
) -> dict[str, str | None]:
    merged = {**DEFAULT_MODALITY_MASK_COLUMNS, **(data_cfg.get("modality_mask_columns") or {})}
    resolved: dict[str, str | None] = {}
    for name in group_names:
        column = merged.get(name)
        # A block whose availability flag does not exist in this dataset is treated as always present.
        resolved[name] = column if column in available else None
    return resolved


def select_feature_set(feature_names: list[str], feature_set: str) -> list[str]:
    """Select ablation inputs without changing samples, labels, or split dates."""
    if feature_set not in {"multimodal", "search_only", "social_only"}:
        raise ValueError(f"Unknown data.feature_set: {feature_set!r}")
    selected = [name for name in feature_names if (
        feature_set == "multimodal"
        or (feature_set == "search_only" and _feature_group(name) == "search_trends")
        or (feature_set == "social_only" and _feature_group(name) != "search_trends")
    )]
    if not selected:
        raise ValueError(f"No eligible input columns for feature set {feature_set!r}.")
    return selected


def _date_splits(dates: list[pd.Timestamp], train: float, validation: float, test: float):
    if not np.isclose(train + validation + test, 1.0, atol=1e-8):
        raise ValueError("train_fraction + validation_fraction + test_fraction must equal 1.")
    unique = sorted(pd.Timestamp(value) for value in set(dates))
    if len(unique) < 3:
        raise ValueError("At least three distinct input-week dates are needed for the split.")
    train_count = max(1, int(round(len(unique) * train)))
    validation_count = max(1, int(round(len(unique) * validation)))
    if train_count + validation_count >= len(unique):
        validation_count = max(1, len(unique) - train_count - 1)
    train_dates = unique[:train_count]
    validation_dates = unique[train_count:train_count + validation_count]
    test_dates = unique[train_count + validation_count:]
    if not train_dates or not validation_dates or not test_dates:
        raise ValueError("The available input-week dates cannot form non-empty splits.")
    return {
        "train": set(train_dates),
        "validation": set(validation_dates),
        "test": set(test_dates),
    }, {
        "train_start": train_dates[0].date().isoformat(),
        "train_end": train_dates[-1].date().isoformat(),
        "validation_start": validation_dates[0].date().isoformat(),
        "validation_end": validation_dates[-1].date().isoformat(),
        "test_start": test_dates[0].date().isoformat(),
        "test_end": test_dates[-1].date().isoformat(),
        "date_counts": {
            "train": len(train_dates),
            "validation": len(validation_dates),
            "test": len(test_dates),
        },
    }


def _load_labels(config: dict[str, Any], project_root: Path):
    """LEGACY: loader for a separate label CSV (build_labels.py).

    Not used by the pipeline any more: labels now travel inside the encoder's joint
    [y, x] dataset (see load_dataset). Kept only so build_labels.py and its test keep
    working as an audit utility.
    """
    columns = config["columns"]
    label_path = (project_root / config["paths"]["labels"]).resolve()
    labels = _read_table(label_path)
    brand_col = columns["label_brand_id"]
    input_week_col = columns["input_week_start"]
    target_col = columns["target"]
    target_period_col = columns.get("target_period")
    required = {brand_col, input_week_col, target_col}
    if not required.issubset(labels.columns):
        raise ValueError(
            f"BMI label table must contain {sorted(required)}; found {sorted(labels.columns)}. "
            "Run build_labels.py to export bmi/bmi_raw from the embedding JSON, "
            "or see README.md for the label schema."
        )
    labels[input_week_col] = _as_dates(labels[input_week_col], input_week_col)
    labels[brand_col] = labels[brand_col].astype(str)
    labels[target_col] = pd.to_numeric(labels[target_col], errors="coerce")
    # Split dates are shared across targets: use the union of input weeks where
    # any configured target is finite. This keeps one chronological cutoff (and
    # one encoder PCA/scaler fit) for bmi and bmi_raw. Windows are still formed
    # only for rows whose selected target is finite.
    split_targets = list(columns.get("split_targets") or [target_col])
    if target_col not in split_targets:
        split_targets.append(target_col)
    split_targets = [name for name in split_targets if name in labels.columns]
    for name in split_targets:
        labels[name] = pd.to_numeric(labels[name], errors="coerce")
        availability_col = f"{name}_available"
        if availability_col in labels.columns:
            available = pd.to_numeric(
                labels[availability_col], errors="coerce"
            ).fillna(0) > 0
            labels.loc[~available, name] = np.nan
    any_finite = np.zeros(len(labels), dtype=bool)
    for name in split_targets:
        any_finite |= np.isfinite(labels[name].to_numpy())
    labels = labels.loc[any_finite].copy()
    if labels.empty:
        raise ValueError("No finite numeric BMI labels were found.")
    if not np.isfinite(labels[target_col]).any():
        raise ValueError(
            f"Label table has no finite values for the selected target {target_col!r}."
        )
    if labels.duplicated([brand_col, input_week_col]).any():
        raise ValueError("BMI labels must be unique by brand_id and input_week_start.")

    if target_period_col and target_period_col in labels.columns:
        raw_periods = labels[target_period_col]
        parsed = pd.to_datetime(raw_periods, errors="coerce", utc=True)
        invalid = raw_periods.notna() & parsed.isna()
        if invalid.any():
            raise ValueError(f"Invalid dates in optional {target_period_col}.")
        labels[target_period_col] = parsed.dt.tz_convert(None).dt.normalize()
        known = labels[target_period_col].notna()
        if (
            labels.loc[known, target_period_col]
            <= labels.loc[known, input_week_col]
        ).any():
            raise ValueError(
                f"{target_period_col} must be later than {input_week_col} when supplied."
            )
    else:
        target_period_col = None
    return labels, label_path, brand_col, input_week_col, target_col, target_period_col


def load_dataset(config: dict[str, Any], project_root: Path):
    """Load the encoder's joint [y, x] table and its manifest.

    The label and the input vector of a sample live on the same row of one file,
    so rows can be cleaned jointly and the X/y split can never be misaligned.
    """
    path = (project_root / config["paths"]["dataset"]).resolve()
    manifest_path = path.with_name("dataset_manifest.json")
    if not path.is_file() or not manifest_path.is_file():
        raise FileNotFoundError(
            f"Joint [y, x] dataset not found at {path} (or its dataset_manifest.json). "
            "Run the encoder first: `cd ../brand_momentum_encoder && python run_all.py`."
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    columns = config["columns"]
    brand_col, week_col, target_col = columns["brand_id"], columns["week_start"], columns["target"]
    frame = _read_table(path)
    needed = {brand_col, week_col, *manifest["y_columns"], *manifest["x_columns"]}
    absent = sorted(needed - set(frame.columns))
    if absent:
        raise ValueError(f"Dataset is missing columns listed in its manifest: {absent[:10]}")
    if target_col not in manifest["y_columns"]:
        raise ValueError(
            f"Target {target_col!r} is not a y column of the dataset ({manifest['y_columns']})."
        )
    overlap = set(manifest["x_columns"]) & set(manifest["y_columns"])
    if overlap:
        raise ValueError(f"Label columns are listed among the inputs: {sorted(overlap)}")
    frame[week_col] = _as_dates(frame[week_col], week_col)
    frame[brand_col] = frame[brand_col].astype(str)
    if frame.duplicated([brand_col, week_col]).any():
        raise ValueError("Dataset has duplicate brand/week rows.")
    period_col = columns.get("target_period")
    if period_col and period_col in frame.columns:
        frame[period_col] = pd.to_datetime(frame[period_col], errors="coerce")
    return frame, manifest, path


def _select_features(manifest: dict[str, Any], data_cfg: dict[str, Any], frame: pd.DataFrame) -> list[str]:
    """Input columns come from the dataset manifest, never inferred from the table."""
    patterns = [re.compile(p, flags=re.IGNORECASE) for p in data_cfg.get("exclude_feature_patterns", [])]
    names = [
        name for name in manifest["x_columns"]
        if pd.api.types.is_numeric_dtype(frame[name]) and not any(p.search(name) for p in patterns)
    ]
    if not names:
        raise ValueError("No numeric feature columns remain after applying exclusions.")
    return select_feature_set(names, data_cfg.get("feature_set", "multimodal"))


def clean_rows(
    frame: pd.DataFrame,
    feature_names: list[str],
    label_columns: list[str],
    data_cfg: dict[str, Any],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Drop unusable rows jointly (label and inputs together) and report why.

    Rules, applied in order and counted separately:
      1. no finite label in any of ``label_columns``;
      2. more than ``data.max_missing_feature_fraction`` of the inputs are non-finite;
      3. a column in ``data.require_finite_columns`` that is part of the selected
         inputs (default: google_trends) is non-finite.
    """
    values = frame[feature_names].to_numpy(dtype=np.float64)
    nonfinite = ~np.isfinite(values)
    has_label = np.zeros(len(frame), dtype=bool)
    for name in label_columns:
        has_label |= np.isfinite(frame[name].to_numpy(dtype=np.float64))
    max_fraction = float(data_cfg.get("max_missing_feature_fraction", 0.5))
    too_sparse = nonfinite.mean(axis=1) > max_fraction
    required = [c for c in data_cfg.get("require_finite_columns", ["google_trends"]) if c in feature_names]
    missing_required = np.zeros(len(frame), dtype=bool)
    for name in required:
        missing_required |= nonfinite[:, feature_names.index(name)]

    keep = has_label.copy()
    report = {"input_rows": int(len(frame)), "dropped_no_finite_label": int((~has_label).sum())}
    after_label = keep.copy()
    keep &= ~too_sparse
    report["dropped_too_many_missing_features"] = int((after_label & too_sparse).sum())
    after_sparse = keep.copy()
    keep &= ~missing_required
    report["dropped_missing_required_feature"] = int((after_sparse & missing_required).sum())
    report.update({
        "kept_rows": int(keep.sum()),
        "max_missing_feature_fraction": max_fraction,
        "require_finite_columns": required,
        "label_columns_considered": list(label_columns),
    })
    if not keep.any():
        raise ValueError(f"Row cleaning removed every row: {report}")
    return frame.loc[keep].copy(), report


def _split_label_columns(config: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    columns = config["columns"]
    names = list(columns.get("split_targets") or [columns["target"]])
    if columns["target"] not in names:
        names.append(columns["target"])
    return [name for name in names if name in manifest["y_columns"]]


def get_shared_split_plan(config: dict[str, Any], project_root: Path):
    """Calculate the one chronological split used by both models and encoder PCA.

    Split dates come from the cleaned rows that have a finite label for ANY
    configured split target, so bmi and bmi_raw share one cutoff.
    """
    frame, manifest, path = load_dataset(config, project_root)
    data_cfg = config["data"]
    features = _select_features(manifest, data_cfg, frame)
    cleaned, _ = clean_rows(frame, features, _split_label_columns(config, manifest), data_cfg)
    split_sets, summary = _date_splits(
        cleaned[config["columns"]["week_start"]].tolist(),
        float(data_cfg["train_fraction"]),
        float(data_cfg["validation_fraction"]),
        float(data_cfg["test_fraction"]),
    )
    return split_sets, summary, path


def validate_encoder_preprocessing(feature_path: Path, expected_train_end: str) -> dict[str, Any]:
    """Reject PCA/scalers fitted on a different cutoff or on all observed weeks."""
    artifacts = feature_path.parent.parent / "artifacts"
    reducer_path = artifacts / "reducer_manifest.json"
    preprocessing_path = artifacts / "preprocessing_manifest.json"
    if not reducer_path.is_file() or not preprocessing_path.is_file():
        raise FileNotFoundError(
            "Encoder preprocessing manifests are missing. Run the encoder's "
            "07_fit_feature_reducers.py and 08_build_weekly_vectors.py first."
        )
    reducers = json.loads(reducer_path.read_text(encoding="utf-8"))
    preprocessing = json.loads(preprocessing_path.read_text(encoding="utf-8"))
    if preprocessing.get("fit_scope") != "training_dates":
        raise ValueError("Encoder numeric/trend preprocessing was not fit on training dates.")
    if preprocessing.get("fit_through") != expected_train_end:
        raise ValueError(
            "Encoder preprocessing cutoff does not match the shared split: "
            f"expected {expected_train_end}, found {preprocessing.get('fit_through')}."
        )
    mismatched = []
    unsafe = []
    for column, spec in reducers.items():
        if int(spec.get("components", 0)) <= 0:
            continue
        if spec.get("fit_scope") != "training_dates":
            unsafe.append(column)
        elif spec.get("fit_through") != expected_train_end:
            mismatched.append(column)
    if unsafe:
        raise ValueError(
            "Encoder PCA used a non-training fallback for: "
            f"{unsafe[:8]}. Disable the all-weeks fallback and refit."
        )
    if mismatched:
        raise ValueError(
            "Encoder PCA cutoff differs from the shared transfer split for: "
            f"{mismatched[:8]}."
        )
    return {
        "fit_scope": preprocessing["fit_scope"],
        "fit_through": preprocessing["fit_through"],
        "reducer_manifest": str(reducer_path),
        "preprocessing_manifest": str(preprocessing_path),
        "reduced_blocks": sum(int(item.get("components", 0)) > 0 for item in reducers.values()),
    }


def _transform_features(frame: pd.DataFrame, preprocessor: dict[str, Any]) -> np.ndarray:
    names = preprocessor["feature_names"]
    missing = sorted(set(names) - set(frame.columns))
    if missing:
        raise ValueError(f"Reduced encoder table is missing trained features: {missing[:12]}")
    values = np.array(frame[names], dtype=np.float64)  # copy: to_numpy() may be read-only
    values[~np.isfinite(values)] = np.nan
    medians = np.asarray(preprocessor["median"], dtype=np.float64)
    means = np.asarray(preprocessor["mean"], dtype=np.float64)
    scales = np.asarray(preprocessor["scale"], dtype=np.float64)
    values = np.where(np.isfinite(values), values, medians[None, :])
    standardized = (values - means[None, :]) / scales[None, :]
    # Sparse social channels are zero for most brand-weeks, so active weeks can
    # land 50-100 standard deviations from the training mean. Clip standardized
    # inputs symmetrically; the bound is a fixed constant, not fitted on
    # validation/test data, and is saved so prediction applies the same clip.
    clip_z = preprocessor.get("clip_z")
    if clip_z is not None:
        clip_z = float(clip_z)
        if not np.isfinite(clip_z) or clip_z <= 0:
            raise ValueError("Saved feature clip_z must be finite and positive.")
        standardized = np.clip(standardized, -clip_z, clip_z)
    return standardized.astype(np.float32)


def _fit_feature_scaler(train_frame: pd.DataFrame, feature_names: list[str]) -> dict[str, Any]:
    """Training-sample median imputation and standardization statistics."""
    if train_frame.empty:
        raise ValueError("No training rows are available for model scaling.")
    values = np.array(train_frame[feature_names], dtype=np.float64)  # copy: to_numpy() may be read-only
    values[~np.isfinite(values)] = np.nan
    medians = np.nanmedian(values, axis=0)
    medians = np.where(np.isfinite(medians), medians, 0.0)
    imputed = np.where(np.isfinite(values), values, medians[None, :])
    means = imputed.mean(axis=0)
    scales = imputed.std(axis=0)
    scales = np.where(np.isfinite(scales) & (scales > 1e-8), scales, 1.0)
    return {
        "feature_names": feature_names,
        "median": medians.tolist(),
        "mean": means.tolist(),
        "scale": scales.tolist(),
    }


def _empty_split(n_features: int, n_masks: int = 0) -> dict[str, np.ndarray]:
    return {
        "X": np.empty((0, n_features), dtype=np.float32),
        "M": np.empty((0, n_masks), dtype=np.float32),
        "y_raw": np.empty((0,), dtype=np.float32),
        "brand_id": np.asarray([], dtype=str),
        "input_week_start": np.asarray([], dtype=str),
        "split_date": np.asarray([], dtype=str),
        "target_period": np.asarray([], dtype=str),
    }


def prepare_splits(config: dict[str, Any], project_root: Path) -> PreparedSplits:
    """Build one-row-per-sample arrays: X [N, F] and y [N] from the joint table."""
    columns = config["columns"]
    data_cfg = config["data"]
    brand_col, week_col, target_col = columns["brand_id"], columns["week_start"], columns["target"]
    period_col = columns.get("target_period")

    frame, dataset_manifest, dataset_path = load_dataset(config, project_root)
    feature_names = _select_features(dataset_manifest, data_cfg, frame)
    feature_set = data_cfg.get("feature_set", "multimodal")
    split_labels = _split_label_columns(config, dataset_manifest)

    cleaned, cleaning = clean_rows(frame, feature_names, split_labels, data_cfg)
    split_sets, split_summary = _date_splits(
        cleaned[week_col].tolist(),
        float(data_cfg["train_fraction"]),
        float(data_cfg["validation_fraction"]),
        float(data_cfg["test_fraction"]),
    )
    split_assignments = {date: name for name, dates in split_sets.items() for date in dates}
    encoder_manifest = validate_encoder_preprocessing(dataset_path, split_summary["train_end"])

    # The selected target is evaluated on its own labelled rows; both targets
    # still share the split dates above.
    rows = cleaned.loc[np.isfinite(cleaned[target_col].to_numpy(dtype=np.float64))].copy()
    if rows.empty:
        raise ValueError(f"No cleaned rows have a finite {target_col!r} label.")
    rows["_split"] = rows[week_col].map(split_assignments)
    rows = rows.sort_values([week_col, brand_col]).reset_index(drop=True)

    feature_scaler = _fit_feature_scaler(rows.loc[rows["_split"] == "train"], feature_names)
    clip_z = float(data_cfg.get("feature_clip_z", 10.0))
    if not np.isfinite(clip_z) or clip_z <= 0:
        raise ValueError("data.feature_clip_z must be finite and positive.")
    feature_scaler["clip_z"] = clip_z
    transformed = _transform_features(rows, feature_scaler)
    targets = rows[target_col].to_numpy(dtype=np.float64)
    feature_groups: dict[str, list[int]] = {}
    for index, name in enumerate(feature_names):
        feature_groups.setdefault(_feature_group(name), []).append(index)
    feature_groups = {name: indices for name, indices in feature_groups.items() if indices}
    mask_groups = list(feature_groups)
    mask_columns = _resolve_mask_columns(mask_groups, data_cfg, set(frame.columns))
    mask_values = modality_masks(rows, mask_groups, mask_columns)
    feature_scaler["modality_masks"] = {"groups": mask_groups, "columns": mask_columns}
    if not np.isfinite(transformed).all() or not np.isfinite(targets).all():
        raise ValueError("Non-finite values remained after cleaning and scaling.")

    arrays: dict[str, dict[str, np.ndarray]] = {}
    for split in ("train", "validation", "test"):
        mask = (rows["_split"] == split).to_numpy()
        if not mask.any():
            arrays[split] = _empty_split(len(feature_names), len(mask_groups))
            continue
        chosen = rows.loc[mask]
        dates = chosen[week_col].dt.date.map(lambda d: d.isoformat()).to_numpy(dtype=str)
        periods = (
            chosen[period_col].map(lambda d: d.date().isoformat() if pd.notna(d) else "").to_numpy(dtype=str)
            if period_col and period_col in chosen else np.full(len(chosen), "", dtype=str)
        )
        arrays[split] = {
            "X": transformed[mask].astype(np.float32),
            "M": mask_values[mask],
            "y_raw": targets[mask].astype(np.float32),
            "brand_id": chosen[brand_col].to_numpy(dtype=str),
            "input_week_start": dates,
            "split_date": dates,
            "target_period": periods,
        }
    if any(len(arrays[name]["y_raw"]) == 0 for name in ("train", "validation", "test")):
        counts = {name: len(values["y_raw"]) for name, values in arrays.items()}
        raise ValueError(f"At least one split has no labelled rows for {target_col!r}: {counts}.")

    training_y = arrays["train"]["y_raw"].astype(np.float64)
    y_mean = float(training_y.mean())
    y_scale = float(training_y.std())
    if not np.isfinite(y_scale) or y_scale < 1e-8:
        y_scale = 1.0
    target_scaler = {"mean": y_mean, "scale": y_scale}
    for split in arrays:
        arrays[split]["y"] = ((arrays[split]["y_raw"] - y_mean) / y_scale).astype(np.float32)

    manifest = {
        "input_mode": "row",
        "sample_definition": "one brand x week row: X is the feature vector, y is that row's label",
        "split_basis": week_col,
        "ratios": {
            "train": float(data_cfg["train_fraction"]),
            "validation": float(data_cfg["validation_fraction"]),
            "test": float(data_cfg["test_fraction"]),
        },
        **split_summary,
        "sample_counts": {name: int(len(values["y_raw"])) for name, values in arrays.items()},
        "row_cleaning": cleaning,
        "rows_with_selected_target": int(len(rows)),
        "target_column": target_col,
        "split_target_columns": split_labels,
        "target_period_column": period_col,
        "dataset_path": str(dataset_path),
        "dataset_rows": int(len(frame)),
        "feature_count": len(feature_names),
        "feature_set": feature_set,
        "feature_names": feature_names,
        "feature_groups": {name: len(indices) for name, indices in feature_groups.items()},
        "feature_groups_indices": feature_groups,
        "mask_groups": mask_groups,
        "mask_columns": mask_columns,
        "mask_presence_rate": {
            name: float(mask_values[:, i].mean()) for i, name in enumerate(mask_groups)
        },
        "encoder_preprocessing": encoder_manifest,
    }
    return PreparedSplits(
        arrays=arrays,
        feature_names=feature_names,
        feature_groups=feature_groups,
        preprocessor=feature_scaler,
        split_manifest=manifest,
        target_scaler=target_scaler,
    )


def save_prepared_splits(prepared: PreparedSplits, output_dir: Path) -> None:
    shared_dir = output_dir / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)
    for split, arrays in prepared.arrays.items():
        np.savez_compressed(shared_dir / f"{split}.npz", **arrays)
    (shared_dir / "feature_preprocessor.json").write_text(
        json.dumps(prepared.preprocessor, indent=2), encoding="utf-8"
    )
    (shared_dir / "target_scaler.json").write_text(
        json.dumps(prepared.target_scaler, indent=2), encoding="utf-8"
    )
    (shared_dir / "split_manifest.json").write_text(
        json.dumps(prepared.split_manifest, indent=2), encoding="utf-8"
    )


def load_saved_splits(output_dir: Path):
    shared_dir = output_dir / "shared"
    manifest = json.loads((shared_dir / "split_manifest.json").read_text(encoding="utf-8"))
    preprocessor = json.loads(
        (shared_dir / "feature_preprocessor.json").read_text(encoding="utf-8")
    )
    target_scaler = json.loads(
        (shared_dir / "target_scaler.json").read_text(encoding="utf-8")
    )
    arrays = {}
    for split in ("train", "validation", "test"):
        with np.load(shared_dir / f"{split}.npz", allow_pickle=False) as data:
            arrays[split] = {key: data[key] for key in data.files}
    return arrays, manifest, preprocessor, target_scaler


def transform_feature_table(
    feature_df: pd.DataFrame,
    preprocessor: dict[str, Any],
    brand_col: str,
    week_col: str,
    return_masks: bool = False,
):
    """Standardize a (label-free) encoder table row by row for prediction.

    With ``return_masks`` a fourth value, the ``[N, n_groups]`` modality-availability matrix,
    is returned for the gated-fusion model.
    """
    if brand_col not in feature_df or week_col not in feature_df:
        raise ValueError(f"Prediction input requires {brand_col!r} and {week_col!r}.")
    feature_df = feature_df.copy()
    feature_df[brand_col] = feature_df[brand_col].astype(str)
    feature_df[week_col] = _as_dates(feature_df[week_col], week_col)
    names = preprocessor["feature_names"]
    missing = sorted(set(names) - set(feature_df.columns))
    if missing:
        raise ValueError(f"Prediction table is missing trained features: {missing[:12]}")
    if feature_df.duplicated([brand_col, week_col]).any():
        raise ValueError("Prediction table has duplicate brand/week rows.")
    feature_df = feature_df.sort_values([brand_col, week_col]).reset_index(drop=True)
    transformed = _transform_features(feature_df, preprocessor)
    result = (
        transformed.astype(np.float32),
        feature_df[brand_col].to_numpy(dtype=str),
        feature_df[week_col].dt.date.map(lambda d: d.isoformat()).to_numpy(dtype=str),
    )
    if not return_masks:
        return result
    spec = preprocessor.get("modality_masks")
    if not spec:
        raise ValueError("This checkpoint's preprocessor has no modality-mask spec; retrain or use fusion=concat.")
    return (*result, modality_masks(feature_df, spec["groups"], spec["columns"]))
