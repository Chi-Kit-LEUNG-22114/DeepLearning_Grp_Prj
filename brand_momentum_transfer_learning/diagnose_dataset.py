#!/usr/bin/env python3
"""Pre-training data sanity report on the joint [y, x] dataset (no model is trained).

Run this before spending GPU time. It answers: how many usable rows are there, is the
label even predictable from what is known at the input cutoff, and what error must a
model beat on the real test dates?

    python diagnose_dataset.py --config config/default.yaml
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from brand_momentum_transfer.config import load_config  # noqa: E402
from brand_momentum_transfer.data import (  # noqa: E402
    _select_features, clean_rows, get_shared_split_plan, load_dataset,
)

TREND_PROBES = ("google_trends", "gt_diff_1", "gt_slope_4", "gt_mean_4")


def diagnose_target(frame: pd.DataFrame, target: str, train_end: pd.Timestamp, validation_end: pd.Timestamp) -> dict:
    rows = frame.loc[np.isfinite(frame[target].to_numpy(dtype=float))].sort_values(["brand_id", "week_start"]).copy()
    out = {"target": target, "rows": int(len(rows)), "brands": int(rows.brand_id.nunique())}
    if rows.empty:
        return out
    out["mean"], out["std"] = float(rows[target].mean()), float(rows[target].std())
    brand_means = rows.groupby("brand_id")[target].mean()
    within = rows.groupby("brand_id")[target].var().mean()
    out["between_brand_variance_share"] = float(brand_means.var() / (brand_means.var() + within))

    # The label of row t-1 is the target measured DURING week t (the input week).
    rows["during_input_week"] = rows.groupby("brand_id")[target].shift(1)
    rows["previous_week"] = rows.groupby("brand_id")["week_start"].shift(1)
    consecutive = rows[(rows.week_start - rows.previous_week).dt.days == 7].dropna(subset=["during_input_week"])
    out["lag1_label_autocorrelation"] = (
        float(consecutive[target].corr(consecutive["during_input_week"])) if len(consecutive) > 2 else None
    )
    probes = {}
    for column in TREND_PROBES:
        if column in rows:
            both = rows[[column, target]].dropna()
            ahead = float(both[column].corr(both[target])) if len(both) > 2 else None
            same = consecutive[["during_input_week", column]].dropna()
            same_corr = float(same["during_input_week"].corr(same[column])) if len(same) > 2 else None
            probes[column] = {"corr_with_label_next_week": ahead, "corr_with_target_during_input_week": same_corr}
    out["trend_correlations"] = probes

    train = rows[rows.week_start <= train_end]
    test = rows[rows.week_start > validation_end]
    if len(train) and len(test):
        brand_mean = test.brand_id.map(train.groupby("brand_id")[target].mean()).fillna(train[target].mean())
        persistence = test.dropna(subset=["during_input_week"])
        out["test_mae_to_beat"] = {
            "training_mean": float(np.abs(test[target] - train[target].mean()).mean()),
            "per_brand_training_mean": float(np.abs(test[target] - brand_mean).mean()),
            "persistence_previous_week_value": (
                float(np.abs(persistence[target] - persistence["during_input_week"]).mean()) if len(persistence) else None
            ),
        }
    return out


def verdict(report: dict) -> list[str]:
    notes = []
    auto = report.get("lag1_label_autocorrelation")
    ahead = [
        (abs(v["corr_with_label_next_week"]), name)
        for name, v in (report.get("trend_correlations") or {}).items()
        if v["corr_with_label_next_week"] is not None
    ]
    best_r, best_name = max(ahead) if ahead else (None, None)
    if auto is not None and abs(auto) < 0.3:
        extra = (
            f" The strongest single Trends input ({best_name}) has |r|={best_r:.2f} with the label, i.e. about "
            f"{100 * best_r ** 2:.0f}% of its variance."
            if best_r is not None else ""
        )
        notes.append(
            f"{report['target']}: weekly label autocorrelation is only {auto:.2f}; the one-step-ahead target is "
            f"close to noise, so expect test R2 near 0 for any model.{extra} Judge models against the baselines above."
        )
    if report.get("between_brand_variance_share", 1) < 0.05:
        notes.append(
            f"{report['target']}: brands share the same mean ({report['mean']:.1f}); the index is normalised per brand, "
            "so brand identity carries no signal."
        )
    return notes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default="config/default.yaml")
    args = parser.parse_args()
    config, root = load_config(PROJECT_ROOT / args.config)
    frame, manifest, path = load_dataset(config, root)
    features = _select_features(manifest, config["data"], frame)
    _, summary, _ = get_shared_split_plan(config, root)
    cleaned, cleaning = clean_rows(frame, features, list(manifest["y_columns"]), config["data"])
    print(f"Dataset: {path}\n  rows={len(frame)}  brands={frame.brand_id.nunique()}  weeks={frame.week_start.nunique()}  "
          f"inputs={len(features)}  rows kept by joint cleaning={cleaning['kept_rows']}")
    print(f"  split: train through {summary['train_end']} | validation through {summary['validation_end']} | "
          f"test through {summary['test_end']}")
    train_end, validation_end = pd.Timestamp(summary["train_end"]), pd.Timestamp(summary["validation_end"])
    for target in manifest["y_columns"]:
        report = diagnose_target(cleaned, target, train_end, validation_end)
        print(f"\n== {target}: {report['rows']} labelled rows, {report['brands']} brands, "
              f"mean {report.get('mean', float('nan')):.2f}, std {report.get('std', float('nan')):.2f}")
        if report["rows"] == 0:
            continue
        print(f"   between-brand variance share: {100 * report['between_brand_variance_share']:.1f}%")
        auto = report["lag1_label_autocorrelation"]
        print(f"   lag-1 label autocorrelation : {auto:.3f}" if auto is not None else "   lag-1 label autocorrelation : n/a")
        for column, values in report["trend_correlations"].items():
            ahead, same = values["corr_with_label_next_week"], values["corr_with_target_during_input_week"]
            print(f"   {column:<14} corr with label (next week) {ahead:+.3f} | with target during the input week "
                  f"{same:+.3f}" if ahead is not None and same is not None else f"   {column}: n/a")
        for name, value in (report.get("test_mae_to_beat") or {}).items():
            print(f"   test MAE  {name:<32} {value:.3f}" if value is not None else f"   test MAE  {name}: n/a")
        for note in verdict(report):
            print("   NOTE:", note)


if __name__ == "__main__":
    main()
