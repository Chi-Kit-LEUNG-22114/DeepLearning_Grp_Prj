"""One-week-ahead portfolio ranking on observed calendar weeks, using the existing split."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import torch
from sklearn.linear_model import Ridge
from torch import nn

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
from brand_momentum_transfer.data import load_saved_splits, transform_feature_table
from brand_momentum_transfer.evaluation import build_watchlist, evaluate_predictions, write_json
from brand_momentum_transfer.training import resolve_device, seed_everything

WEEK = pd.Timedelta(weeks=1)
LOOKBACK = 8


def lookup(frame, columns, weeks):
    """Align each requested offset by brand AND calendar date, including gaps."""
    brands, dates = frame.index.get_level_values(0), frame.index.get_level_values(1)
    result = []
    for offset in weeks:
        keys = pd.MultiIndex.from_arrays([brands, dates - offset * WEEK])
        result.append(frame[columns].reindex(keys).to_numpy(dtype=np.float32))
    return np.stack(result, axis=1)


def observed(values):
    return np.concatenate([np.nan_to_num(values), np.isfinite(values)], axis=-1)


class PortfolioGRU(nn.Module):
    def __init__(self, width):
        super().__init__()
        self.gru = nn.GRU(width, 16, batch_first=True)
        self.head = nn.Linear(16, 1)

    def forward(self, sequence):
        _, hidden = self.gru(sequence)
        return self.head(hidden[-1]).flatten()


def fit_gru(sequence, y, train, device):
    seed_everything(42)
    model = PortfolioGRU(sequence.shape[-1]).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.003)
    x = torch.from_numpy(sequence).to(device)
    targets = torch.tensor(y, dtype=torch.float32, device=device)
    indices = torch.tensor(np.flatnonzero(train), device=device)
    for _ in range(20):
        model.train()
        order = indices[torch.randperm(len(indices), device=device)]
        for batch in order.split(96):
            optimizer.zero_grad()
            loss = nn.functional.smooth_l1_loss(model(x[batch]), targets[batch])
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
    model.eval()
    with torch.inference_mode():
        return torch.cat([model(batch).cpu() for batch in x.split(256)]).numpy()


def granite_forecasts(panel, delay, device, checkpoint):
    """Reuse the frozen 52-week checkpoint separately on BMI and search histories."""
    from tsfm_public.models.tinytimemixer import TinyTimeMixerForPrediction

    options = {} if checkpoint else {"revision": "52-16-ft-r2.1"}
    model, loading = TinyTimeMixerForPrediction.from_pretrained(
        checkpoint or "ibm-granite/granite-timeseries-ttm-r2", output_loading_info=True, **options)
    if loading["missing_keys"] or loading["mismatched_keys"]:
        raise ValueError(f"Incomplete pretrained Granite weights: {loading}")
    if model.config.context_length != 52 or model.config.prediction_length <= delay:
        raise ValueError("Checkpoint does not support this context length or release delay.")
    model = model.to(device).eval()
    outputs = []
    for column, end in [("label", 1 + delay), ("google_trends", 0)]:
        window = lookup(panel, [column], range(end + 51, end - 1, -1))
        batches = []
        with torch.inference_mode():
            for start in range(0, len(window), 64):
                batch = window[start:start + 64]
                outputs_batch = model(
                    past_values=torch.from_numpy(np.nan_to_num(batch)).to(device),
                    past_observed_mask=torch.from_numpy(np.isfinite(batch)).to(device),
                    freq_token=torch.full((len(batch),), 9, device=device, dtype=torch.long),
                )
                batches.append(outputs_batch.prediction_outputs[:, :, 0].cpu().numpy())
        outputs.append(np.concatenate(batches))
    return outputs


def prepare_panel(path, dataset, target):
    arrays, manifest, prep, _ = load_saved_splits(path)
    names = prep["feature_names"]
    brands = set(arrays["train"]["brand_id"])
    data = pd.read_parquet(dataset)
    data = data[data.brand_id.isin(brands)].copy()
    data["week_start"] = pd.to_datetime(data.week_start)
    if not (pd.to_datetime(data.target_period) == data.week_start + WEEK).all():
        raise ValueError("Expected labels for the immediately following week.")
    x, ids, weeks = transform_feature_table(data, prep, "brand_id", "week_start")
    index = pd.MultiIndex.from_arrays([ids, pd.to_datetime(weeks)], names=["brand_id", "week_start"])
    panel = pd.DataFrame(x, index=index, columns=names)
    original = data.set_index(index.names).reindex(index)
    panel["label"] = original[target]
    panel["split"] = ""
    for split, batch in arrays.items():
        keys = pd.MultiIndex.from_arrays([batch["brand_id"], pd.to_datetime(batch["input_week_start"])])
        if not np.allclose(panel.loc[keys, names], batch["X"], atol=1e-5):
            raise ValueError("Current encoder output differs from saved split features.")
        if not np.allclose(original.loc[keys, target], batch["y_raw"], atol=1e-5):
            raise ValueError("Current labels differ from the saved split.")
        panel.loc[keys, "split"] = split
    # A missing Trends observation cannot establish an up-to-date search signal.
    panel.loc[original.google_trends.isna(), "google_trends"] = np.nan
    last_test = pd.Timestamp(manifest["test_end"])
    fresh = original[(original.index.get_level_values(1) > last_test) & original.google_trends.notna()]
    coverage = fresh.groupby(level=1).size()
    complete = coverage[coverage == len(brands)]
    if not complete.empty:
        panel.loc[(slice(None), complete.index.max()), "split"] = "forecast"
    return panel, original.google_trends


def run(target, device, destination, delay, use_granite, checkpoint):
    path = ROOT / "outputs"
    if target == "bmi_raw":
        path /= target
    panel, search_level = prepare_panel(path, ROOT.parent / "brand_momentum_encoder/output/dataset/brand_week_dataset.parquet", target)
    dates = panel.index.get_level_values("week_start")
    first_validation = dates[panel.split.eq("validation")].min()
    train = (panel.split.eq("train") & (dates + (1 + delay) * WEEK <= first_validation)).to_numpy()
    if not train.any():
        raise ValueError("No training outcomes are available by the first validation origin.")
    center, spread = panel.label[train].mean(), panel.label[train].std(ddof=0)
    scale = {"mean": float(center), "scale": float(spread) if spread > 0 else 1.0}
    panel["label"] = (panel.label - scale["mean"]) / scale["scale"]
    y = panel.label.to_numpy()
    # Row t's label summarizes t+1. At Sunday's close the newest completed
    # outcome is stored on row t-1; a release delay pushes every lag further back.
    history = lookup(panel, ["label"], [i + delay for i in [*range(1, 14), 26, 51, 52, 53]])
    lags = observed(history).reshape(len(panel), -1)
    search = [c for c in panel if c == "google_trends" or c.startswith("gt_")]
    social = [c for c in panel if "__mean__pca_" in c or c in
              ("post_count_log1p", "social_data_available", "comment_posts_available", "image_posts_available")]
    external = np.nan_to_num(panel[search + social].to_numpy(dtype=np.float32))

    def ridge(x):
        return Ridge(alpha=100).fit(x[train], y[train]).predict(x)

    preds = {
        "persistence": np.nan_to_num(history[:, 0, 0]),
        "history_ridge": ridge(lags),
        "external_ridge": ridge(external),
        "history_search_ridge": ridge(np.column_stack([lags, external[:, :len(search)]])),
        "multimodal_ridge": ridge(np.column_stack([lags, external])),
    }
    # Each step represents a real week, including its search and pretrained
    # social features, completed BMI and year-ago BMI for the forecast week.
    sequence = np.concatenate([
        observed(lookup(panel, ["label"], range(LOOKBACK + delay, delay, -1))),
        observed(lookup(panel, ["label"], range(51 + LOOKBACK + delay, 51 + delay, -1))),
        np.nan_to_num(lookup(panel, search + social, range(LOOKBACK - 1, -1, -1))),
    ], axis=2)
    preds["multimodal_gru"] = fit_gru(sequence, y, train, device)
    if use_granite:
        bmi_forecast, search_forecast = granite_forecasts(panel, delay, device, checkpoint)
        preds["calendar_granite"] = bmi_forecast[:, delay]
        preds["multimodal_granite_ridge"] = ridge(
            np.column_stack([lags, external, bmi_forecast, search_forecast]))
    table = panel.reset_index()[["brand_id", "week_start", "split"]].rename(columns={"week_start": "input_week_start"})
    table["target_period"] = table.input_week_start + WEEK
    table["bmi_actual"] = y * scale["scale"] + scale["mean"]
    for name, standardized in preds.items():
        table[name] = standardized * scale["scale"] + scale["mean"]
    first_test = dates[panel.split.eq("test")].min()
    available = table.input_week_start + (1 + delay) * WEEK <= first_test
    selection_rows = table.split.eq("validation") & available
    rows = []
    metrics_to_save = ("n", "date_count", "mae", "rmse", "r2", "mean_date_spearman", "mean_precision_at_k")
    selection_scores = {}
    for split in ("validation", "test"):
        for name in preds:
            subset = table.loc[table.split.eq(split)].copy()
            subset["bmi_predicted"] = subset[name]
            metrics, _, _ = evaluate_predictions(subset)
            rows.append({"model": name, "split": split, **{k: metrics[k] for k in metrics_to_save}})
            if split == "validation":
                eligible = subset.loc[selection_rows.reindex(subset.index)]
                if len(eligible) != len(subset):
                    metrics, _, _ = evaluate_predictions(eligible)
                if np.isfinite(metrics["mean_date_spearman"]):
                    selection_scores[name] = (metrics["mean_date_spearman"], -metrics["mae"])
        if split == "validation":
            if not selection_scores:
                raise ValueError("No validation ranking was available at the first test origin.")
            selected = max(selection_scores, key=selection_scores.get)

    # Verify the selected portfolio against future SEARCH growth separately.
    # This score is computed after selection. Each brand has its own search scale.
    trend = search_level.to_frame("interest")
    change = lookup(trend, ["interest"], [-1])[:, 0, 0] - search_level.to_numpy()
    change = pd.Series(change, index=panel.index)
    volatility = change[train].groupby(level="brand_id").std()
    unit = panel.index.get_level_values("brand_id").map(volatility).to_numpy()
    table["future_search_change"] = change.to_numpy() / np.where(unit > 0, unit, np.nan)
    search_scores = []
    for split in ("validation", "test"):
        subset = table.loc[table.split.eq(split)].dropna(subset=["future_search_change"])
        for date, group in subset.groupby("input_week_start"):
            ranks = group[[selected, "future_search_change"]].rank()
            search_scores.append(dict(split=split, input_week_start=date, brands=len(group),
                                      spearman=ranks.corr().iloc[0, 1]))
    destination.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(search_scores).to_csv(destination / "search_verification.csv", index=False)
    scores = pd.DataFrame(rows)
    scores.to_csv(destination / "metrics.csv", index=False)
    forecasts = table.loc[table.split.isin(["validation", "test", "forecast"]),
                          ["brand_id", "input_week_start", "target_period", "split", "bmi_actual", selected]].rename(
                              columns={selected: "bmi_predicted"})
    forecasts.to_csv(destination / "predictions.csv", index=False)
    watchlist = build_watchlist(forecasts.drop(columns="bmi_actual"))
    last_period = pd.Timestamp(watchlist.input_week_start.iloc[0])
    latest = history[dates == last_period, 0, 0] * scale["scale"] + scale["mean"]
    latest_by_brand = pd.Series(latest, index=panel.index.get_level_values(0)[dates == last_period])
    watchlist["latest_available_bmi"] = watchlist.brand_id.map(latest_by_brand)
    watchlist["forecast_minus_latest_bmi"] = watchlist.bmi_predicted - watchlist.latest_available_bmi
    watchlist.to_csv(destination / "watchlist.csv", index=False)
    write_json(destination / "run.json", dict(target=target, selected=selected, device=str(device),
               selection="maximum validation mean weekly Spearman; MAE breaks ties",
               release_delay_weeks=delay, training_rows=int(train.sum()),
               selection_weeks=int(table.loc[selection_rows, "input_week_start"].nunique()),
               granite_revision="52-16-ft-r2.1" if use_granite else None,
               seed=42, forecast_rows=int(table.split.eq("forecast").sum())))
    print(target, selected, scores.to_string(index=False), sep="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=["bmi", "bmi_raw"], default="bmi_raw")
    parser.add_argument("--device", choices=["auto", "cpu", "mps", "cuda"], default="cpu")
    parser.add_argument("--skip-granite", action="store_true", help="Run the smaller offline comparison")
    parser.add_argument("--granite-checkpoint", type=Path, help="Local copy of the 52-16-ft-r2.1 revision")
    parser.add_argument("--release-delay-weeks", type=int, default=0)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/calendar")
    args = parser.parse_args()
    if args.release_delay_weeks < 0:
        parser.error("release delay must be non-negative")
    torch.set_num_threads(2)
    run(args.target, resolve_device(args.device),
        args.output / args.target / (f"delay_{args.release_delay_weeks}" + ("_light" if args.skip_granite else "")),
        args.release_delay_weeks, not args.skip_granite, args.granite_checkpoint)
