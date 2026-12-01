"""Training-loop behaviour and terminal output, with a tiny stand-in backbone (no downloads)."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch
from torch import nn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from row_fixture import make_dataset, prepare  # noqa: E402

from brand_momentum_transfer import training  # noqa: E402
from brand_momentum_transfer.data import save_prepared_splits  # noqa: E402
from brand_momentum_transfer.models.common import TransferModelBase  # noqa: E402


class TinyBackbone(TransferModelBase):
    sequence_length = 4
    pretrained_weights = True
    poison_after_calls: int | None = None

    def __init__(self, feature_groups, model_config, dropout=0.2):
        super().__init__()
        width = sum(len(v) for v in feature_groups.values())
        self.pretrained = nn.Sequential(nn.Linear(width, 6))
        self.pretrained.config = SimpleNamespace(to_dict=lambda: {"tiny": True})
        self.regression_head = nn.Linear(6, 1)
        self.calls = 0

    def forward(self, x, mask=None):
        self.calls += 1
        out = self.regression_head(torch.relu(self.pretrained(x))).squeeze(-1)
        if self.poison_after_calls is not None and self.calls > self.poison_after_calls:
            out = out * float("nan")
        return out


def config(root: Path, **training_overrides) -> dict:
    cfg = {
        "paths": {"output": "out"},
        "training": {
            "seed": 1, "epochs": 4, "batch_size": 16, "patience": 3, "min_delta": 0.0,
            "freeze_pretrained_epochs": 1, "head_learning_rate": 0.01, "ttm_learning_rate": 0.001,
            "weight_decay": 0.0, "gradient_clip_norm": 1.0, "device": "cpu",
            "progress_bar": False, "log_every_n_batches": 2,
        },
        "models": {"ttm": {"model_id": "tiny/ttm", "revision": "r"}},
        "reporting": {},
    }
    cfg["training"].update(training_overrides)
    return cfg


class TrainingLoopTests(unittest.TestCase):
    def run_training(self, tmp: str, **overrides):
        root = Path(tmp)
        prep_config, prepared = prepare(root, make_dataset(n_weeks=40))
        save_prepared_splits(prepared, root / "out")
        cfg = config(root, **overrides)
        buffer = io.StringIO()
        with patch.object(training, "_make_model", lambda model_name, feature_groups, model_config, dropout: TinyBackbone(feature_groups, model_config, dropout)):
            with contextlib.redirect_stdout(buffer):
                result = training.train_one_model("ttm", cfg, root, root / "out")
        return result, buffer.getvalue(), root / "out"

    def test_terminal_reports_epochs_phases_steps_and_validation_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, output, _ = self.run_training(tmp)
        self.assertIn("Training TTM", output)
        self.assertIn("steps/epoch", output)
        self.assertIn("one early-stopping counter", output)
        self.assertIn("epoch 1/4 | head-only", output)       # frozen-backbone epoch is labelled
        self.assertIn("epoch 2/4 | fine-tune", output)       # then the backbone is trained
        self.assertRegex(output, r"epoch 1/4 step 2/\d+ loss=\d+\.\d+ avg=\d+\.\d+ grad_norm=")  # per iteration
        self.assertRegex(output, r"train loss \d+\.\d{4}\s+val loss \d+\.\d{4} \| val MAE")
        self.assertIn("best -> checkpoint saved", output)
        self.assertIn("restoring best checkpoint", output)
        self.assertRegex(output, r"\[ttm\] validation\s+MAE")
        self.assertRegex(output, r"\[ttm\] test\s+MAE")
        self.assertGreaterEqual(result["best_epoch"], 1)

    def test_artifacts_and_row_metadata_are_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, _, out = self.run_training(tmp)
            best = out / "models" / "ttm" / "best"
            meta = json.loads((best / "model_config.json").read_text())
            self.assertEqual(meta["input_mode"], "row")
            self.assertNotIn("context_length", meta)
            self.assertTrue((best / "model.safetensors").is_file())
            self.assertTrue((out / "models" / "ttm" / "test_predictions.csv").is_file())
            history = json.loads((best / "training_summary.json").read_text())["history"]
            self.assertEqual(history[0]["phase"], "head-only")
            self.assertEqual(history[1]["phase"], "fine-tune")
            self.assertTrue(all("validation_mae" in h and "seconds" in h for h in history))

    def test_frozen_backbone_is_not_updated_while_head_learns(self):
        with tempfile.TemporaryDirectory() as tmp:
            torch.manual_seed(0)
            before = None

            class Spy(TinyBackbone):
                def __init__(self, *a, **k):
                    super().__init__(*a, **k)
                    nonlocal before
                    before = self.pretrained[0].weight.detach().clone()

            root = Path(tmp)
            _, prepared = prepare(root, make_dataset(n_weeks=40))
            save_prepared_splits(prepared, root / "out")
            holder = {}

            def factory(model_name, feature_groups, model_config, dropout):
                holder["model"] = Spy(feature_groups, model_config, dropout)
                return holder["model"]

            cfg = config(root, epochs=2, freeze_pretrained_epochs=5)  # frozen for every epoch run
            with patch.object(training, "_make_model", factory), contextlib.redirect_stdout(io.StringIO()):
                training.train_one_model("ttm", cfg, root, root / "out")
            after = holder["model"].pretrained[0].weight.detach()
            self.assertTrue(torch.equal(before, after))

    def test_non_finite_loss_stops_with_a_clear_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            TinyBackbone.poison_after_calls = 3
            try:
                with self.assertRaisesRegex(FloatingPointError, "non-finite training loss at epoch 1, step"):
                    self.run_training(tmp)
            finally:
                TinyBackbone.poison_after_calls = None


if __name__ == "__main__":
    unittest.main()


class OrchestrationTests(unittest.TestCase):
    def fake_result(self, name):
        metrics = {"n": 5, "mae": 1.0, "rmse": 1.5, "r2": 0.1, "pearson": 0.2, "spearman": 0.3,
                   "precision": 0.5, "recall": 0.6, "f1": 0.55}
        return {"model": name, "base_model_id": "x", "base_revision": None, "best_epoch": 2,
                "validation": dict(metrics), "test": dict(metrics),
                "split_counts": {"train": 10, "validation": 3, "test": 5}, "split_basis": "week_start"}

    def test_comparison_runs_both_models_then_baselines_and_writes_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            cfg = {"paths": {"output": "out"}, "baselines": {"enabled": True}}

            def fake_train(name, config, project_root, output_dir):
                calls.append(name)
                return self.fake_result(name)

            buffer = io.StringIO()
            with patch.object(training, "prepare_shared_dataset", lambda c, r: None), \
                    patch.object(training, "train_one_model", fake_train), \
                    patch("brand_momentum_transfer.baselines.run_baselines",
                          lambda out, c: [self.fake_result("ridge")]), \
                    contextlib.redirect_stdout(buffer):
                results = training.train_comparison(cfg, root)
            self.assertEqual(calls, ["ttm", "chronos2", "moment"])
            self.assertEqual([r["model"] for r in results], ["ttm", "chronos2", "moment", "ridge"])
            table = (root / "out" / "comparison" / "metrics.csv").read_text()
            self.assertIn("test_precision", table)
            text = buffer.getvalue()
            self.assertIn("Model 1/3: ttm", text)
            self.assertIn("Comparison (test split)", text)

    def test_cli_flags_isolate_outputs_and_switch_off_pretraining(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("train_compare_cli", ROOT / "train_compare.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        captured = {}

        def fake(config, root, **kwargs):
            captured["config"] = config
            captured.update(kwargs)
            return []

        argv = ["train_compare.py", "--target", "bmi_raw", "--from-scratch", "--log-every-n-batches", "5"]
        with patch.object(module, "train_comparison", fake), patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(io.StringIO()):
            module.main()
        config = captured["config"]
        self.assertEqual(config["columns"]["target"], "bmi_raw")
        self.assertEqual(Path(config["paths"]["output"]).as_posix(), "outputs/bmi_raw/ablations/from_scratch")
        self.assertFalse(config["models"]["ttm"]["pretrained"])
        self.assertFalse(config["models"]["chronos2"]["pretrained"])
        self.assertFalse(config["models"]["ttm"]["freeze_pretrained"])
        self.assertFalse(config["models"]["chronos2"]["freeze_pretrained"])
        self.assertEqual(config["training"]["log_every_n_batches"], 5)
