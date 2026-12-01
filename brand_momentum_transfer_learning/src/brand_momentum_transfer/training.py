from __future__ import annotations

import math
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import torch
from safetensors.torch import save_file
from torch import nn
from torch.utils.data import DataLoader, TensorDataset
from tqdm import tqdm

from .data import (
    get_shared_split_plan,
    load_saved_splits,
    prepare_splits,
    save_prepared_splits,
)
from .models import Chronos2MultimodalRegressor, MomentMultimodalRegressor, TTMMultimodalRegressor
from .evaluation import export_evaluation, regression_metrics, write_json


def seed_everything(seed: int) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def resolve_device(setting: str) -> torch.device:
    if setting != "auto":
        return torch.device(setting)
    if torch.cuda.is_available():
        return torch.device("cuda")
    # Apple Silicon: use the Metal (MPS) backend, matching the encoder's
    # select_device. TTM r2.1 and Chronos-2 forward/backward verified on MPS.
    if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


def _json_write(path: Path, value: Any) -> None:
    write_json(path, value)


def _say(message: str = "") -> None:
    """Print without corrupting an active tqdm progress bar."""
    tqdm.write(message, file=sys.stdout)
    sys.stdout.flush()


def _banner(title: str) -> None:
    _say()
    _say("=" * 78)
    _say(title)
    _say("=" * 78)


def _count_parameters(parameters) -> int:
    return int(sum(p.numel() for p in parameters))


def describe_split(manifest: dict[str, Any]) -> None:
    """Terminal summary of the shared row-level dataset and split."""
    cleaning = manifest["row_cleaning"]
    _say(
        f"Dataset rows: {manifest['dataset_rows']}  ->  kept {cleaning['kept_rows']} after joint cleaning "
        f"(dropped: no label {cleaning['dropped_no_finite_label']}, "
        f"too many missing inputs {cleaning['dropped_too_many_missing_features']}, "
        f"missing required input {cleaning['dropped_missing_required_feature']})"
    )
    _say(
        f"Target '{manifest['target_column']}': {manifest['rows_with_selected_target']} labelled rows | "
        f"features: {manifest['feature_count']} in {len(manifest['feature_groups'])} blocks "
        f"{manifest['feature_groups']}"
    )
    counts, dates = manifest["sample_counts"], manifest["date_counts"]
    for name in ("train", "validation", "test"):
        _say(
            f"  {name:<10} {counts[name]:>6} samples | {dates[name]:>3} weeks | "
            f"{manifest[f'{name}_start']} -> {manifest[f'{name}_end']}"
        )


MODEL_NAMES = ("ttm", "chronos2", "moment")


def _make_model(
    model_name: str,
    feature_groups: dict[str, list[int]],
    model_config: dict[str, Any],
    dropout: float,
):
    model_config = dict(model_config)
    if model_name == "ttm":
        return TTMMultimodalRegressor(feature_groups, model_config, dropout=dropout)
    if model_name == "chronos2":
        return Chronos2MultimodalRegressor(feature_groups, model_config, dropout=dropout)
    if model_name == "moment":
        return MomentMultimodalRegressor(feature_groups, model_config, dropout=dropout)
    raise ValueError(f"Unknown model name: {model_name}")


def _loader(arrays: dict[str, np.ndarray], batch_size: int, shuffle: bool) -> DataLoader:
    n = len(arrays["y"])
    masks = arrays["M"] if "M" in arrays else np.zeros((n, 0), dtype=np.float32)
    dataset = TensorDataset(
        torch.from_numpy(arrays["X"]),
        torch.from_numpy(np.ascontiguousarray(masks, dtype=np.float32)),
        torch.from_numpy(arrays["y"]),
    )
    return DataLoader(dataset, batch_size=batch_size, shuffle=shuffle, num_workers=0)


def _score(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float]:
    return regression_metrics(y_true, y_pred)


def _predict_scaled(
    model: nn.Module,
    arrays: dict[str, np.ndarray],
    batch_size: int,
    device: torch.device,
) -> np.ndarray:
    if len(arrays["y"]) == 0:
        return np.asarray([], dtype=np.float32)
    model.eval()
    predictions = []
    loader = _loader(arrays, batch_size=batch_size, shuffle=False)
    with torch.no_grad():
        for x, m, _ in loader:
            output = model(x.to(device), m.to(device))
            predictions.extend(output.detach().cpu().numpy().reshape(-1).tolist())
    return np.asarray(predictions, dtype=np.float32)


def build_schedule(model_name: str, training_cfg: dict[str, Any], model_cfg: dict[str, Any]) -> dict[str, Any]:
    """Ordered training stages.

    TTM / Chronos-2 keep the original two phases (backbone frozen for the first
    ``freeze_pretrained_epochs``, then trained) with ONE early-stopping counter for the run.
    A model may instead define ``stages`` (MOMENT does): each stage has its own backbone
    mode, learning rates and patience; early stopping ends only that stage, and the best
    checkpoint so far is restored before the next stage starts.
    """
    patience = int(training_cfg["patience"])
    head_lr = float(training_cfg["head_learning_rate"])
    legacy_backbone_lr = float(
        model_cfg.get("backbone_learning_rate", training_cfg.get(f"{model_name}_learning_rate", 0.0))
    )
    stages_cfg = model_cfg.get("stages")
    if stages_cfg:
        stages = []
        for index, stage in enumerate(stages_cfg):
            mode = stage.get("backbone", "frozen")
            if mode not in {"frozen", "last_blocks", "all"}:
                raise ValueError(f"Stage {index + 1}: backbone must be frozen, last_blocks or all.")
            stages.append({
                "name": str(stage.get("name", f"stage{index + 1}")),
                "epochs": int(stage["epochs"]),
                "backbone": mode,
                "unfreeze_last_blocks": stage.get("unfreeze_last_blocks"),
                "backbone_lr": float(stage.get("backbone_lr", legacy_backbone_lr)),
                "head_lr": float(stage.get("head_lr", head_lr)),
                "patience": int(stage.get("patience", patience)),
            })
        stages = [stage for stage in stages if stage["epochs"] > 0]
        if not stages:
            raise ValueError("models.<name>.stages must contain at least one stage with epochs > 0.")
        return {"stages": stages, "shared_patience": False}
    total = int(training_cfg["epochs"])
    freeze = min(int(training_cfg["freeze_pretrained_epochs"]), total)
    if model_cfg.get("freeze_pretrained", False):
        freeze = total
    stages = []
    if freeze > 0:
        stages.append({"name": "head-only", "epochs": freeze, "backbone": "frozen",
                       "unfreeze_last_blocks": None, "backbone_lr": 0.0, "head_lr": head_lr, "patience": patience})
    if total - freeze > 0:
        stages.append({"name": "fine-tune", "epochs": total - freeze, "backbone": "all",
                       "unfreeze_last_blocks": None, "backbone_lr": legacy_backbone_lr, "head_lr": head_lr,
                       "patience": patience})
    return {"stages": stages, "shared_patience": True}


def _model_batch_size(model_name: str, training_cfg: dict[str, Any], model_cfg: dict[str, Any]) -> int:
    if model_cfg.get("batch_size"):
        return int(model_cfg["batch_size"])
    if model_name == "chronos2":
        return int(training_cfg.get("chronos2_batch_size", 2))
    return int(training_cfg["batch_size"])


def gate_summary(model, arrays: dict[str, np.ndarray], batch_size: int, device: torch.device) -> dict[str, Any] | None:
    """Mean gate weight per modality when it is present vs absent (gated fusion only)."""
    if getattr(model, "fusion", None) is None or "M" not in arrays or not len(arrays["y"]):
        return None
    model.eval()
    alphas, presence = [], []
    mask_index = model.mask_index.cpu().numpy()
    with torch.no_grad():
        for x, m, _ in _loader(arrays, batch_size=batch_size, shuffle=False):
            model(x.to(device), m.to(device))
            alphas.append(model.last_gate_alpha.cpu().numpy())
            presence.append(m.numpy()[:, mask_index] > 0.5)
    alpha, present = np.concatenate(alphas), np.concatenate(presence)
    summary = {}
    for index, name in enumerate(model.block_names):
        here = present[:, index]
        summary[name] = {
            "presence_rate": float(here.mean()),
            "mean_weight_when_present": float(alpha[here, index].mean()) if here.any() else None,
            "mean_weight_when_absent": float(alpha[~here, index].mean()) if (~here).any() else None,
        }
    return summary


def _format_gate(summary: dict[str, Any] | None) -> str:
    if not summary:
        return ""
    return " | ".join(
        f"{name} {'n/a' if v['mean_weight_when_present'] is None else format(v['mean_weight_when_present'], '.2f')}"
        f" (present {100 * v['presence_rate']:.0f}%)"
        for name, v in summary.items()
    )


def _save_weights(model: nn.Module, destination: Path) -> None:
    state = {
        name: tensor.detach().to(device="cpu").contiguous()
        for name, tensor in model.state_dict().items()
    }
    save_file(state, str(destination))


def prepare_shared_dataset(config: dict[str, Any], project_root: Path) -> Path:
    output_dir = (project_root / config["paths"]["output"]).resolve()
    encoder_cfg = config.get("encoder", {})
    _banner(f"Preparing shared row-level dataset (target: {config['columns']['target']})")
    if encoder_cfg.get("refit_preprocessing_for_shared_split", False):
        _, split_summary, _ = get_shared_split_plan(config, project_root)
        _say(
            f"Chronological split computed from the joint [y, x] table: "
            f"train through {split_summary['train_end']} "
            f"({split_summary['date_counts']['train']} weeks)"
        )
        encoder_root = (project_root / encoder_cfg["root"]).resolve()
        pipeline_config = (encoder_root / encoder_cfg["pipeline_config"]).resolve()
        stages = [
            ("07_fit_feature_reducers.py", ["--train-end", split_summary["train_end"]]),
            ("08_build_weekly_vectors.py", []),
            ("09_build_supervised_dataset.py", []),
        ]
        for script_name, extra in stages:
            script = encoder_root / script_name
            if not script.is_file():
                raise FileNotFoundError(
                    f"Could not locate encoder stage {script_name} under {encoder_root}."
                )
        for index, (script_name, extra) in enumerate(stages, 1):
            _say(f"[encoder {index}/{len(stages)}] {script_name} {' '.join(extra)}".rstrip())
            subprocess.run(
                [sys.executable, str(encoder_root / script_name), "--config", str(pipeline_config), *extra],
                check=True,
                cwd=encoder_root,
            )
    prepared = prepare_splits(config, project_root)
    save_prepared_splits(prepared, output_dir)
    describe_split(prepared.split_manifest)
    _say(f"Shared arrays and manifests written to {output_dir / 'shared'}")
    return output_dir


def _r2(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    denominator = float(np.sum((y_true - y_true.mean()) ** 2))
    return float(1 - np.sum((y_pred - y_true) ** 2) / denominator) if denominator > 1e-12 else float("nan")


def train_one_model(
    model_name: str,
    config: dict[str, Any],
    project_root: Path,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    training_cfg = config["training"]
    model_cfg = dict(config["models"][model_name])
    output_dir = output_dir or (project_root / config["paths"]["output"]).resolve()
    seed_everything(int(training_cfg["seed"]))
    arrays, split_manifest, preprocessor, target_scaler = load_saved_splits(output_dir)
    feature_groups = split_manifest["feature_groups_indices"]
    model_cfg["mask_groups"] = split_manifest.get("mask_groups")
    device = resolve_device(str(training_cfg.get("device", "auto")))
    dropout = float(config.get("model_defaults", {}).get("dropout", 0.2))
    target_mean = float(target_scaler["mean"])
    target_scale = float(target_scaler["scale"])

    _say(f"[{model_name}] building model (downloads pretrained weights on first use) ...")
    model = _make_model(
        model_name=model_name,
        feature_groups=feature_groups,
        model_config=model_cfg,
        dropout=dropout,
    ).to(device)

    batch_size = _model_batch_size(model_name, training_cfg, model_cfg)
    schedule = build_schedule(model_name, training_cfg, model_cfg)
    stages, shared_patience = schedule["stages"], schedule["shared_patience"]
    head_lr = float(training_cfg["head_learning_rate"])
    optimizer = torch.optim.AdamW(
        [
            {"params": list(model.pretrained_parameters()), "lr": stages[0]["backbone_lr"]},
            {"params": list(model.head_parameters()), "lr": head_lr},
        ],
        weight_decay=float(training_cfg["weight_decay"]),
    )
    loss_fn = nn.HuberLoss()
    train_loader = _loader(arrays["train"], batch_size=batch_size, shuffle=True)
    validation_loader = _loader(arrays["validation"], batch_size=batch_size, shuffle=False)
    min_delta = float(training_cfg["min_delta"])
    total_epochs = sum(stage["epochs"] for stage in stages)
    log_every = int(training_cfg.get("log_every_n_batches", 0) or 0)
    show_bar = bool(training_cfg.get("progress_bar", True))
    n_batches = len(train_loader)
    epoch_width = len(str(total_epochs))
    phase_width = max(len(stage["name"]) for stage in stages)
    best_val = float("inf")
    best_epoch = 0
    best_stage = None
    history: list[dict[str, Any]] = []
    last_gate: dict[str, Any] | None = None

    model_dir = output_dir / "models" / model_name
    checkpoint_dir = model_dir / "best"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)

    backbone_params = _count_parameters(model.pretrained_parameters())
    new_params = _count_parameters(model.head_parameters())
    counts = split_manifest["sample_counts"]
    fusion = getattr(model, "fusion_mode", None)
    _banner(f"Training {model_name.upper()}  (target: {split_manifest['target_column']})")
    _say(
        f"[{model_name}] device={device} | samples train/val/test = "
        f"{counts['train']}/{counts['validation']}/{counts['test']} | "
        f"{len(split_manifest['feature_names'])} features in {len(feature_groups)} blocks | "
        f"batch={batch_size} ({n_batches} steps/epoch)"
    )
    _say(
        f"[{model_name}] pretrained={getattr(model, 'pretrained_weights', True)} | "
        f"backbone {backbone_params / 1e6:.2f}M params | new adapters+head {new_params / 1e6:.3f}M"
        + (f" | fusion={fusion}" if fusion else "")
        + f" | Huber loss on standardized target (1 unit = {target_scale:.3f} target units)"
    )
    for index, stage in enumerate(stages, 1):
        detail = {
            "frozen": "backbone frozen",
            "all": "whole backbone trainable",
            "last_blocks": f"top {stage['unfreeze_last_blocks']} backbone blocks trainable",
        }[stage["backbone"]]
        _say(
            f"[{model_name}] stage {index}/{len(stages)} '{stage['name']}': {detail}, up to {stage['epochs']} "
            f"epochs, lr backbone={stage['backbone_lr']:g} head={stage['head_lr']:g}"
            + ("" if shared_patience else f", patience {stage['patience']}")
        )
    if shared_patience:
        _say(f"[{model_name}] one early-stopping counter for the whole run (patience {stages[0]['patience']}, "
             f"min_delta {min_delta:g}).")
    else:
        _say(f"[{model_name}] early stopping is per stage (min_delta {min_delta:g}); the best checkpoint so far is "
             "restored before the next stage.")

    from safetensors.torch import load_file

    epoch = 0
    stop_run = False
    for stage_index, stage in enumerate(stages, 1):
        if stop_run:
            break
        optimizer.param_groups[0]["lr"] = stage["backbone_lr"]
        optimizer.param_groups[1]["lr"] = stage["head_lr"]
        phase = stage["name"]
        patience = stage["patience"]
        if not shared_patience or stage_index == 1:
            stale_epochs = 0
        stage_announced = False
        for _ in range(stage["epochs"]):
            epoch += 1
            epoch_started = time.time()
            model.train()
            model.apply_backbone_mode(stage["backbone"], stage["unfreeze_last_blocks"])
            if not stage_announced:
                _say(f"[{model_name}] stage {stage_index}/{len(stages)} '{phase}' starts: "
                     f"{model.trainable_parameter_count() / 1e6:.2f}M trainable parameters")
                stage_announced = True
            train_loss_total = 0.0
            train_count = 0
            bar = tqdm(
                train_loader,
                total=n_batches,
                desc=f"[{model_name}] epoch {epoch:>{epoch_width}}/{total_epochs} {phase:<{phase_width}}",
                unit="batch",
                leave=False,
                dynamic_ncols=True,
                disable=not show_bar,
                file=sys.stdout,
            )
            for step, (x, m, y) in enumerate(bar, 1):
                x, m, y = x.to(device), m.to(device), y.to(device)
                optimizer.zero_grad(set_to_none=True)
                prediction = model(x, m)
                loss = loss_fn(prediction.reshape_as(y), y)
                loss_value = float(loss.detach().cpu())
                if not math.isfinite(loss_value):
                    raise FloatingPointError(
                        f"[{model_name}] non-finite training loss at epoch {epoch}, step {step}/{n_batches} "
                        f"(stage '{phase}', device={device}). Try device: cpu, a lower learning rate, or "
                        "a frozen backbone stage."
                    )
                loss.backward()
                grad_norm = float(
                    torch.nn.utils.clip_grad_norm_(
                        model.parameters(), float(training_cfg["gradient_clip_norm"])
                    )
                )
                if not math.isfinite(grad_norm):
                    raise FloatingPointError(
                        f"[{model_name}] non-finite gradient norm at epoch {epoch}, step {step}/{n_batches} "
                        f"(stage '{phase}', device={device})."
                    )
                optimizer.step()
                train_loss_total += loss_value * len(y)
                train_count += len(y)
                running = train_loss_total / train_count
                bar.set_postfix(loss=f"{loss_value:.4f}", avg=f"{running:.4f}", grad=f"{grad_norm:.2f}")
                if log_every and (step % log_every == 0 or step == n_batches):
                    _say(
                        f"  [{model_name}] epoch {epoch}/{total_epochs} step {step}/{n_batches} "
                        f"loss={loss_value:.5f} avg={running:.5f} grad_norm={grad_norm:.3f}"
                    )
            bar.close()

            model.eval()
            val_loss_total = 0.0
            val_count = 0
            val_predictions, val_targets, val_alpha, val_present = [], [], [], []
            with torch.no_grad():
                for x, m, y in validation_loader:
                    y_device = y.to(device)
                    prediction = model(x.to(device), m.to(device)).reshape_as(y_device)
                    val_loss_total += float(loss_fn(prediction, y_device).cpu()) * len(y)
                    val_count += len(y)
                    val_predictions.append(prediction.detach().cpu().numpy())
                    val_targets.append(y.numpy())
                    if getattr(model, "last_gate_alpha", None) is not None:
                        val_alpha.append(model.last_gate_alpha.cpu().numpy())
                        val_present.append(m.numpy()[:, model.mask_index.cpu().numpy()] > 0.5)
            train_loss = train_loss_total / train_count if train_count else float("nan")
            val_loss = val_loss_total / val_count if val_count else float("nan")
            if not math.isfinite(val_loss):
                raise FloatingPointError(
                    f"[{model_name}] non-finite validation loss after epoch {epoch} (device={device})."
                )
            val_pred = np.concatenate(val_predictions)
            val_true = np.concatenate(val_targets)
            val_mae = float(np.abs(val_pred - val_true).mean() * target_scale)
            val_r2 = _r2(val_true.astype(np.float64), val_pred.astype(np.float64))
            seconds = time.time() - epoch_started

            improved = val_loss < best_val - min_delta
            if improved:
                best_val, best_epoch, best_stage = val_loss, epoch, phase
                stale_epochs = 0
                _save_weights(model, checkpoint_dir / "model.safetensors")
                status = "best -> checkpoint saved"
            else:
                stale_epochs += 1
                status = f"no improvement {stale_epochs}/{patience}"
            lr_backbone = optimizer.param_groups[0]["lr"] if stage["backbone"] != "frozen" else 0.0
            history.append({
                "epoch": epoch,
                "phase": phase,
                "stage": stage_index,
                "train_huber": train_loss,
                "validation_huber": val_loss,
                "validation_mae": val_mae,
                "validation_r2": val_r2,
                "seconds": seconds,
            })
            _say(
                f"[{model_name}] epoch {epoch:>{epoch_width}}/{total_epochs} | {phase:<{phase_width}} | "
                f"train loss {train_loss:.4f}  val loss {val_loss:.4f} | "
                f"val MAE {val_mae:.3f}  R2 {val_r2:+.3f} | "
                f"lr backbone {lr_backbone:.1e} head {stage['head_lr']:.1e} | {seconds:5.1f}s | {status}"
            )
            if val_alpha:
                alpha, present = np.concatenate(val_alpha), np.concatenate(val_present)
                last_gate = {
                    name: {
                        "presence_rate": float(present[:, i].mean()),
                        "mean_weight_when_present": float(alpha[present[:, i], i].mean()) if present[:, i].any() else None,
                        "mean_weight_when_absent": float(alpha[~present[:, i], i].mean()) if (~present[:, i]).any() else None,
                    }
                    for i, name in enumerate(model.block_names)
                }
                _say(f"    gate weight when present (val): {_format_gate(last_gate)}")
            if not improved and stale_epochs >= patience:
                if shared_patience:
                    _say(
                        f"[{model_name}] early stopping: no validation improvement for {patience} epochs "
                        f"(best epoch {best_epoch}, val loss {best_val:.4f})."
                    )
                    stop_run = True
                else:
                    _say(
                        f"[{model_name}] stage '{phase}' stopped early after {patience} epochs without "
                        f"improvement (best epoch {best_epoch} in '{best_stage}', val loss {best_val:.4f})."
                    )
                break
        else:
            if shared_patience and not stop_run and stage_index == len(stages):
                _say(f"[{model_name}] reached the epoch limit ({total_epochs}); best epoch {best_epoch}.")
        if not stop_run and not shared_patience and best_epoch:
            if stage_index < len(stages):
                _say(f"[{model_name}] restoring the best checkpoint (epoch {best_epoch}) before the next stage ...")
                model.load_state_dict(load_file(str(checkpoint_dir / "model.safetensors"), device="cpu"))
                model.to(device)
            else:
                _say(f"[{model_name}] all stages finished; best epoch {best_epoch} (stage '{best_stage}').")

    if best_epoch == 0:
        raise RuntimeError("Training did not produce a valid best validation checkpoint.")

    _say(f"[{model_name}] restoring best checkpoint (epoch {best_epoch}) and evaluating ...")
    best_state = load_file(str(checkpoint_dir / "model.safetensors"), device="cpu")
    model.load_state_dict(best_state)
    model.to(device)
    model.eval()

    model_meta = {
        "model_name": model_name,
        "model_config": model_cfg,
        "backbone_config": model.backbone_config_dict(),
        "input_mode": "row",
        "sequence_length": int(model.sequence_length),
        "feature_names": split_manifest["feature_names"],
        "feature_groups_indices": feature_groups,
        "target_column": split_manifest["target_column"],
        "target_scaler": target_scaler,
        "split_manifest": split_manifest,
        "dropout": dropout,
        "package_version": "0.3.0",
    }
    _json_write(checkpoint_dir / "model_config.json", model_meta)
    _json_write(checkpoint_dir / "preprocessing.json", preprocessor)
    encoder_artifacts = Path(
        split_manifest["encoder_preprocessing"]["reducer_manifest"]
    ).parent
    shutil.copytree(
        encoder_artifacts,
        checkpoint_dir / "encoder_artifacts",
        dirs_exist_ok=True,
    )
    _json_write(
        checkpoint_dir / "training_summary.json",
        {
            "best_epoch": best_epoch,
            "best_stage": best_stage,
            "best_validation_huber_scaled": best_val,
            "history": history,
            "stages": stages,
            "shared_patience": shared_patience,
            "seed": int(training_cfg["seed"]),
            "device": str(device),
            "training_config": training_cfg,
        },
    )

    split_metrics: dict[str, Any] = {}
    for split_name in ("validation", "test"):
        prediction_scaled = _predict_scaled(
            model, arrays[split_name], batch_size=batch_size, device=device
        )
        y_true = arrays[split_name]["y_raw"].astype(np.float64)
        y_pred = prediction_scaled.astype(np.float64) * target_scale + target_mean
        table = pd.DataFrame(
            {
                "brand_id": arrays[split_name]["brand_id"],
                "input_week_start": arrays[split_name]["input_week_start"],
                "split_date": arrays[split_name]["split_date"],
                "target_period": arrays[split_name]["target_period"],
                "bmi_actual": y_true,
                "bmi_predicted": y_pred,
                "residual": y_pred - y_true,
                "target": split_manifest["target_column"],
                "model": model_name,
            }
        )
        table.to_csv(model_dir / f"{split_name}_predictions.csv", index=False)
        reporting = config.get("reporting", {})
        split_metrics[split_name] = export_evaluation(
            table, model_dir, split_name,
            float(reporting.get("change_threshold", 0.0)),
            high_momentum_threshold=(
                float(reporting["high_momentum_threshold"])
                if reporting.get("high_momentum_threshold") is not None else None
            ),
            top_fraction=float(reporting.get("top_fraction", 0.25)),
        )
        _say(format_metrics_line(model_name, split_name, split_metrics[split_name]))

    gates = {name: gate_summary(model, arrays[name], batch_size, device) for name in ("validation", "test")}
    if gates["test"]:
        _json_write(model_dir / "gate_summary.json", gates)
        _say(f"[{model_name}] gate weight when present (test): {_format_gate(gates['test'])}")

    result = {
        "model": model_name,
        "fusion": fusion,
        "base_model_id": model_cfg["model_id"],
        "base_revision": model_cfg.get("revision"),
        "pretrained": bool(getattr(model, "pretrained_weights", True)),
        "best_epoch": best_epoch,
        "validation": split_metrics["validation"],
        "test": split_metrics["test"],
        "split_counts": split_manifest["sample_counts"],
        "split_basis": split_manifest["split_basis"],
    }
    _json_write(model_dir / "metrics.json", result)
    return result


def format_metrics_line(name: str, split: str, metrics: dict[str, Any]) -> str:
    def fmt(key: str, spec: str = ".4f") -> str:
        value = metrics.get(key)
        return "n/a" if value is None or (isinstance(value, float) and not math.isfinite(value)) else format(value, spec)

    return (
        f"[{name}] {split:<10} MAE {fmt('mae')}  RMSE {fmt('rmse')}  R2 {fmt('r2')}  "
        f"Spearman {fmt('spearman')} | precision {fmt('precision')}  recall {fmt('recall')}  F1 {fmt('f1')}"
    )


def train_comparison(
    config: dict[str, Any],
    project_root: Path,
    models: tuple[str, ...] | list[str] | None = None,
    skip_prepare: bool = False,
    run_baselines_too: bool | None = None,
) -> list[dict[str, Any]]:
    """Train the selected models on the shared split and write the comparison table.

    ``models`` defaults to all of ``MODEL_NAMES``. ``skip_prepare`` reuses the existing
    ``outputs/shared`` arrays, which is how a model is added to an earlier run without
    retraining the others. The comparison table is merged by model name, so a subset run
    never deletes the rows of models trained earlier.
    """
    models = tuple(models) if models else MODEL_NAMES
    unknown = [name for name in models if name not in MODEL_NAMES]
    if unknown:
        raise ValueError(f"Unknown model(s) {unknown}; choose from {MODEL_NAMES}.")
    output_dir = (project_root / config["paths"]["output"]).resolve()
    if skip_prepare:
        if not (output_dir / "shared" / "split_manifest.json").is_file():
            raise FileNotFoundError(
                f"--skip-prepare needs existing shared arrays under {output_dir / 'shared'}; run prepare_data.py first."
            )
        _say(f"Reusing the shared arrays in {output_dir / 'shared'} (preparation skipped).")
    else:
        # Prepare once per invocation, then reuse these exact artifacts for every model.
        prepare_shared_dataset(config, project_root)
    results = []
    for index, model_name in enumerate(models, 1):
        _say(f"\n>>> Model {index}/{len(models)}: {model_name}")
        results.append(train_one_model(model_name, config, project_root, output_dir))
    if run_baselines_too is None:
        run_baselines_too = bool(config.get("baselines", {}).get("enabled", True))
    if run_baselines_too:
        from .baselines import run_baselines
        _banner("Baselines (training mean, Ridge) on the same samples")
        results.extend(run_baselines(output_dir, config))
    comparison_dir = output_dir / "comparison"
    comparison_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for result in results:
        row = {
            "model": result["model"],
            "fusion": result.get("fusion"),
            "base_model_id": result.get("base_model_id"),
            "base_revision": result.get("base_revision"),
            "best_epoch": result.get("best_epoch"),
            "train_samples": result["split_counts"]["train"],
            "validation_samples": result["split_counts"]["validation"],
            "test_samples": result["split_counts"]["test"],
            "split_basis": result["split_basis"],
        }
        for split in ("validation", "test"):
            for metric, value in result[split].items():
                row[f"{split}_{metric}"] = value
        rows.append(row)
    table = pd.DataFrame(rows)
    table_path = comparison_dir / "metrics.csv"
    if table_path.is_file():
        previous = pd.read_csv(table_path)
        table = pd.concat([previous[~previous["model"].isin(table["model"])], table], ignore_index=True)
    table.to_csv(table_path, index=False)
    _banner("Comparison (test split)")
    for result in results:
        _say(format_metrics_line(result["model"], "test", result["test"]))
    _say(f"\nSide-by-side metrics written to {table_path}")
    return results
