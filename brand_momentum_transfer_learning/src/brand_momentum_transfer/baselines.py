"""Training-mean and Ridge references on the shared prepared row-level splits."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from .data import load_saved_splits
from .evaluation import export_evaluation, write_json


def check_rows(values: np.ndarray) -> np.ndarray:
    """Baselines see exactly what the neural models see: one feature row per sample."""
    values = np.asarray(values)
    if values.ndim != 2 or min(values.shape) == 0 or not np.isfinite(values).all():
        raise ValueError("Baseline inputs must be finite non-empty [samples, features] arrays.")
    return values


def prediction_table(arrays: dict, predictions: np.ndarray, model: str, target: str = "bmi") -> pd.DataFrame:
    # Match the neural export's float64 conversion so CSV serialization does not
    # round float32 outcomes differently and invalidate exact sample comparisons.
    actual = np.asarray(arrays["y_raw"], dtype=np.float64)
    return pd.DataFrame({
        "brand_id": arrays["brand_id"],
        "input_week_start": arrays["input_week_start"],
        "target_period": arrays["target_period"],
        "bmi_actual": actual,
        "bmi_predicted": predictions,
        "residual": np.asarray(predictions) - actual,
        "target": target,
        "model": model,
    })


def run_baselines(output_dir: Path, config: dict) -> list[dict]:
    """Fit only when explicitly invoked by the runner or training comparison.

    Ridge alpha is selected on validation MAE; test outcomes never select it.
    Baselines use original-scale BMI and the exact prepared neural-model samples.
    """
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import FunctionTransformer, StandardScaler

    arrays, manifest, _, _ = load_saved_splits(output_dir)
    settings = config.get("baselines", {})
    alphas = [float(value) for value in settings.get("ridge_alphas", [0.1, 1.0, 10.0, 100.0])]
    if not alphas or any(not np.isfinite(value) or value <= 0 for value in alphas):
        raise ValueError("baselines.ridge_alphas must contain positive finite values.")
    # Nearly constant training features (e.g. sparse social channels) get a
    # near-zero scaler variance, so validation/test deviations explode. Clip
    # standardized inputs with the same fixed bound used for the neural models.
    summary_clip_z = float(config.get("data", {}).get("feature_clip_z", 10.0))
    if not np.isfinite(summary_clip_z) or summary_clip_z <= 0:
        raise ValueError("data.feature_clip_z must be finite and positive.")
    x = {name: check_rows(data["X"]) for name, data in arrays.items()}
    train_y = np.asarray(arrays["train"]["y_raw"], dtype=float)
    if not len(train_y) or not np.isfinite(train_y).all():
        raise ValueError("Training BMI values must be non-empty and finite.")
    training_mean = float(train_y.mean())
    best = None
    best_mae = float("inf")
    selected_alpha = None
    candidates = []
    for alpha in alphas:
        candidate = make_pipeline(
            StandardScaler(),
            FunctionTransformer(np.clip, kw_args={"a_min": -summary_clip_z, "a_max": summary_clip_z}),
            Ridge(alpha=alpha),
        )
        candidate.fit(x["train"], train_y)
        prediction = candidate.predict(x["validation"])
        mae = float(np.abs(prediction - arrays["validation"]["y_raw"]).mean())
        candidates.append({"alpha": alpha, "validation_mae": mae})
        print(f"[ridge] alpha={alpha:g}  validation MAE={mae:.4f}", flush=True)
        if np.isfinite(mae) and mae < best_mae:
            best, best_mae, selected_alpha = candidate, mae, alpha
    if best is None:
        raise ValueError("Ridge validation did not produce a finite score.")
    print(
        f"[ridge] selected alpha={selected_alpha:g} (validation MAE={best_mae:.4f}); "
        f"training-mean reference={training_mean:.4f}",
        flush=True,
    )
    results = []
    reporting = config.get("reporting", {})
    threshold = float(reporting.get("change_threshold", 0.0))
    high_momentum_threshold = (
        float(reporting["high_momentum_threshold"])
        if reporting.get("high_momentum_threshold") is not None else None
    )
    top_fraction = float(reporting.get("top_fraction", 0.25))
    for name in ("training_mean", "ridge"):
        directory = output_dir / "baselines" / name
        result = {"model": name, "split_counts": manifest["sample_counts"], "split_basis": manifest["split_basis"]}
        for split in ("validation", "test"):
            predicted = np.full(len(arrays[split]["y_raw"]), training_mean) if name == "training_mean" else best.predict(x[split])
            table = prediction_table(arrays[split], predicted, name, manifest.get("target_column", "bmi"))
            result[split] = export_evaluation(
                table, directory, split, threshold,
                high_momentum_threshold=high_momentum_threshold,
                top_fraction=top_fraction,
            )
            table.to_csv(directory / f"{split}_predictions.csv", index=False)
        write_json(directory / "metrics.json", result)
        print(
            f"[{name}] test MAE={result['test']['mae']:.4f}  RMSE={result['test']['rmse']:.4f}  "
            f"R2={result['test']['r2']:.4f}",
            flush=True,
        )
        results.append(result)
    # Persist the linear model as inspectable numeric coefficients, not an opaque pickle.
    scaler, ridge = best.steps[0][1], best.steps[2][1]
    write_json(output_dir / "baselines/ridge/model.json", {
        "feature_names": manifest["feature_names"],
        "input_mode": "row",
        "alpha": selected_alpha,
        "clip_z": summary_clip_z,
        "selection": "minimum validation MAE; no test-based selection",
        "candidates": candidates,
        "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
        "coefficients": ridge.coef_.tolist(), "intercept": float(ridge.intercept_),
    })
    write_json(output_dir / "baselines/training_mean/model.json", {"training_mean": training_mean})
    return results
