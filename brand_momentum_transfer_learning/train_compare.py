#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from brand_momentum_transfer.config import TARGET_CHOICES, apply_target, load_config  # noqa: E402
from brand_momentum_transfer.training import MODEL_NAMES, train_comparison  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Train TTM, Chronos-2 and MOMENT on the same saved 70:10:20 split."
    )
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--target", choices=TARGET_CHOICES,
                        help="Supervised target column (default: bmi). bmi_raw outputs are isolated under outputs/bmi_raw/.")
    parser.add_argument("--feature-set", choices=["multimodal", "search_only", "social_only"],
                        help="Run an isolated ablation under outputs/ablations/<feature-set>/.")
    parser.add_argument("--models", nargs="+", choices=MODEL_NAMES,
                        help=f"Models to train (default: all of {', '.join(MODEL_NAMES)}). Use `--models moment "
                             "--skip-prepare` to add MOMENT to an existing run without retraining the others.")
    parser.add_argument("--skip-prepare", action="store_true",
                        help="Reuse the existing outputs/shared arrays instead of re-running prepare_data.")
    parser.add_argument("--no-baselines", action="store_true", help="Do not (re)fit the training-mean/Ridge baselines.")
    parser.add_argument("--fusion", choices=["concat", "gated"],
                        help="MOMENT only. 'gated' = optional mask-aware gated fusion; trains MOMENT alone, "
                             "isolated under outputs/[bmi_raw/]ablations/moment_gated_fusion/.")
    parser.add_argument("--from-scratch", action="store_true",
                        help="Control experiment: same architecture, random initialization instead of the "
                             "pretrained weights. Outputs go under outputs/ablations/from_scratch/.")
    parser.add_argument("--log-every-n-batches", type=int,
                        help="Also print a plain-text line every N training steps (default: config; 0 = progress bar only).")
    args = parser.parse_args()
    config, project_root = load_config(PROJECT_ROOT / args.config)
    apply_target(config, args.target)
    if args.log_every_n_batches is not None:
        config["training"]["log_every_n_batches"] = args.log_every_n_batches
    models = args.models
    if args.fusion == "gated":
        config["models"]["moment"]["fusion"] = "gated"
        config["paths"]["output"] = str(Path(config["paths"]["output"]) / "ablations" / "moment_gated_fusion")
        if models is None:
            models = ["moment"]
        elif set(models) != {"moment"}:
            parser.error("--fusion gated only applies to MOMENT; use --models moment.")
    if args.from_scratch:
        for name in MODEL_NAMES:
            config["models"][name]["pretrained"] = False
            # A scratch comparison must train the random backbone too; do not
            # inherit the pretrained Chronos adapter-only freeze setting.
            config["models"][name]["freeze_pretrained"] = False
        config["paths"]["output"] = str(Path(config["paths"]["output"]) / "ablations" / "from_scratch")
    if args.feature_set:
        config["data"]["feature_set"] = args.feature_set
        config["paths"]["output"] = str(
            Path(config["paths"]["output"]) / "ablations" / args.feature_set
        )
    results = train_comparison(
        config, project_root, models=models, skip_prepare=args.skip_prepare,
        run_baselines_too=False if args.no_baselines else None,
    )
    print("\nFinal summary")
    for result in results:
        print(
            f"  {result['model']:<14} validation MAE={result['validation']['mae']:.4f}  "
            f"test MAE={result['test']['mae']:.4f}  best_epoch={result.get('best_epoch', 'n/a')}"
        )


if __name__ == "__main__":
    main()
