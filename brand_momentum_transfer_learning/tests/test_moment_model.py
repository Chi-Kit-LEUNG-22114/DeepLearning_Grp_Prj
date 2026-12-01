"""MOMENT wrapper, gated fusion and the staged schedule, using a stand-in `momentfm` (no download)."""
from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import torch
from torch import nn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "src"))
from row_fixture import make_dataset, prepare  # noqa: E402

from brand_momentum_transfer import training  # noqa: E402
from brand_momentum_transfer.data import save_prepared_splits  # noqa: E402
from brand_momentum_transfer.models.moment import (  # noqa: E402
    GatedModalityFusion, MomentMultimodalRegressor, MomentRegressionHead,
)

D_MODEL = 16


class FakeEncoder(nn.Module):
    def __init__(self, n_blocks=4):
        super().__init__()
        self.embed_tokens = nn.Embedding(10, D_MODEL)  # unused, like T5's token table
        self.block = nn.ModuleList([nn.Linear(D_MODEL, D_MODEL) for _ in range(n_blocks)])
        self.final_layer_norm = nn.LayerNorm(D_MODEL)


class FakeMoment(nn.Module):
    """Same surface MomentMultimodalRegressor uses from momentfm.models.moment.MOMENT."""

    def __init__(self, config=None, **kwargs):
        super().__init__()
        self.config = types.SimpleNamespace(**{**(config if isinstance(config, dict) else {}), "d_model": D_MODEL})
        self.normalizer = types.SimpleNamespace(mean=None, stdev=None)
        self.patch_embedding = nn.Linear(8, D_MODEL)
        self.encoder = FakeEncoder()
        self.head = nn.Identity()
        self.config.to_dict = lambda: {"d_model": D_MODEL}

    def init(self):
        return self

    def embed(self, x_enc, input_mask=None, reduction="none"):
        mean = x_enc.mean(dim=-1, keepdim=True).detach()
        stdev = x_enc.std(dim=-1, keepdim=True).detach() + 1e-5
        self.normalizer.mean, self.normalizer.stdev = mean, stdev
        patches = ((x_enc - mean) / stdev).unfold(-1, 8, 8)  # [B, C, P, 8]
        hidden = self.patch_embedding(patches)
        for block in self.encoder.block:
            hidden = torch.relu(block(hidden))
        hidden = self.encoder.final_layer_norm(hidden)
        return types.SimpleNamespace(embeddings=hidden)

    @classmethod
    def from_pretrained(cls, model_id, model_kwargs=None):
        return cls()


@contextlib.contextmanager
def fake_momentfm():
    """Install only the three fake module keys (patch.dict(sys.modules) would also drop
    modules torch imports lazily inside the block, which then fail to re-register)."""
    fakes = _fake_modules()
    previous = {key: sys.modules.get(key) for key in fakes}
    sys.modules.update(fakes)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def _fake_modules():
    package = types.ModuleType("momentfm")
    models = types.ModuleType("momentfm.models")
    moment = types.ModuleType("momentfm.models.moment")
    moment.MOMENT = FakeMoment
    moment.MOMENTPipeline = FakeMoment
    package.models, models.moment = models, moment
    return {"momentfm": package, "momentfm.models": models, "momentfm.models.moment": moment}


GROUPS = {"search_trends": [0, 1, 2], "titles_bge": [3, 4], "availability_quality": [5]}
CONFIG = {"model_id": "AutonLab/MOMENT-1-large", "sequence_length": 16, "mask_groups": list(GROUPS)}


def build(**overrides):
    with fake_momentfm():
        return MomentMultimodalRegressor(GROUPS, {**CONFIG, **overrides}, dropout=0.0)


def make_head_live(model):
    """The output layer starts at zero (predict the mean); give it weights so gradients and
    input sensitivity can be checked."""
    with torch.no_grad():
        for layer in (model.regression_head.out if hasattr(model.regression_head, "out") else model.regression_head,):
            layer.weight.normal_(0, 0.5)
    return model


class GatedFusionTests(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(0)
        self.fusion = GatedModalityFusion(4, 6, output_width=8, gate_hidden_width=5, dropout=0.0).eval()
        self.values = torch.randn(3, 4, 6)

    def test_absent_modalities_get_exactly_zero_weight_and_present_ones_sum_to_one(self):
        mask = torch.tensor([[1, 1, 0, 1], [1, 0, 0, 0], [0, 1, 1, 1.0]])
        _, alpha = self.fusion(self.values, mask)
        self.assertTrue(torch.all(alpha[mask == 0] == 0))
        torch.testing.assert_close(alpha.sum(dim=-1), torch.ones(3))

    def test_training_starts_from_uniform_weights_over_present_modalities(self):
        mask = torch.tensor([[1, 1, 0, 1.0]] * 3)
        _, alpha = self.fusion(self.values, mask)
        torch.testing.assert_close(alpha[:, [0, 1, 3]], torch.full((3, 3), 1 / 3))

    def test_junk_in_an_absent_modality_cannot_change_the_output(self):
        mask = torch.tensor([[1, 1, 0, 1.0]] * 3)
        first, _ = self.fusion(self.values, mask)
        changed = self.values.clone()
        changed[:, 2] = 1000 * torch.randn(3, 6)
        second, _ = self.fusion(changed, mask)
        torch.testing.assert_close(first, second)

    def test_a_row_with_no_modality_falls_back_to_all_present_not_nan(self):
        out, alpha = self.fusion(self.values, torch.zeros(3, 4))
        self.assertTrue(torch.isfinite(out).all() and torch.isfinite(alpha).all())
        torch.testing.assert_close(alpha.sum(dim=-1), torch.ones(3))

    def test_modality_vectors_are_kept_separate_not_summed(self):
        self.assertEqual(self.fusion.mlp[1].in_features, 4 * 6 + 4)  # concat of 4 vectors + 4 masks

    def test_gradients_reach_the_gates_and_the_modality_vectors(self):
        values = self.values.clone().requires_grad_(True)
        fusion = GatedModalityFusion(4, 6, output_width=8, gate_hidden_width=5, dropout=0.0)
        with torch.no_grad():
            fusion.gates[0][2].weight.normal_(0, 0.1)  # undo the zero init so the gate has a gradient path
        out, _ = fusion(values, torch.ones(3, 4))
        out.square().sum().backward()
        self.assertGreater(values.grad.abs().sum().item(), 0)
        self.assertGreater(fusion.gates[0][0].weight.grad.abs().sum().item(), 0)

    def test_gate_variants_and_validation(self):
        mask = torch.tensor([[1, 1, 0, 1.0]] * 3)
        for gate_type in ("softmax", "sigmoid", "none"):
            fusion = GatedModalityFusion(4, 6, 8, 5, 0.0, gate_type=gate_type, append_masks=False).eval()
            out, alpha = fusion(self.values, mask)
            self.assertEqual(out.shape, (3, 8))
            self.assertTrue(torch.all(alpha[:, 2] == 0))
        with self.assertRaises(ValueError):
            GatedModalityFusion(4, 6, gate_type="tanh")


class MomentModelTests(unittest.TestCase):
    def test_concat_forward_head_width_and_trainability_modes(self):
        model = build()
        self.assertEqual(model.adapters.output_channels, 3)
        self.assertEqual(model.regression_head.hidden[0].normalized_shape[0], 3 * (D_MODEL + 2))
        out = model(torch.randn(5, 6))
        self.assertEqual(out.shape, (5,))
        out.sum().backward()
        self.assertTrue(any(p.grad is not None for p in model.regression_head.parameters()))

        model.apply_backbone_mode("frozen")
        self.assertFalse(any(p.requires_grad for p in model.pretrained.parameters()))
        self.assertFalse(model.pretrained.training)

        model.apply_backbone_mode("last_blocks", 2)
        blocks = model.pretrained.encoder.block
        self.assertFalse(any(p.requires_grad for p in blocks[0].parameters()))
        self.assertTrue(all(p.requires_grad for b in blocks[-2:] for p in b.parameters()))
        self.assertTrue(all(p.requires_grad for p in model.pretrained.encoder.final_layer_norm.parameters()))
        self.assertFalse(any(p.requires_grad for p in model.pretrained.patch_embedding.parameters()))

        model.apply_backbone_mode("all")
        self.assertTrue(all(p.requires_grad for p in model.pretrained.patch_embedding.parameters()))
        self.assertFalse(any(p.requires_grad for p in model.pretrained.encoder.embed_tokens.parameters()))
        with self.assertRaises(ValueError):
            model.apply_backbone_mode("last_blocks", 99)
        with self.assertRaises(ValueError):
            model.apply_backbone_mode("sideways")

    def test_unfrozen_top_blocks_receive_gradients_and_frozen_ones_do_not(self):
        model = make_head_live(build())
        model.train()
        model.apply_backbone_mode("last_blocks", 1)
        model(torch.randn(4, 6)).sum().backward()
        blocks = model.pretrained.encoder.block
        self.assertTrue(blocks[-1].weight.grad is not None and blocks[-1].weight.grad.abs().sum() > 0)
        self.assertIsNone(blocks[0].weight.grad)
        self.assertGreater(model.adapters.adapters["search_trends"][0].weight.grad.abs().sum().item(), 0)

    def test_rows_with_different_inputs_give_different_outputs(self):
        model = make_head_live(build()).eval()
        x = torch.randn(3, 6)
        self.assertFalse(torch.allclose(model(x), model(x + 1.0)))

    def test_gated_mode_needs_the_mask_and_uses_it(self):
        model = build(fusion="gated").eval()
        x = torch.randn(4, 6)
        with self.assertRaisesRegex(ValueError, "mask"):
            model(x)
        with self.assertRaisesRegex(ValueError, "mask"):
            model(x, torch.zeros(4, 0))
        masks = torch.tensor([[1, 1, 1.0]] * 2 + [[1, 0, 1.0]] * 2)
        self.assertEqual(model(x, masks).shape, (4,))  # one value per sample in both fusion modes
        alpha = model.last_gate_alpha
        self.assertTrue(torch.all(alpha[2:, 1] == 0))
        self.assertTrue(torch.all(alpha[:2, 1] > 0))

    def test_mask_columns_are_matched_to_blocks_by_name_not_position(self):
        model = build(fusion="gated", mask_groups=["availability_quality", "titles_bge", "search_trends"])
        self.assertEqual(model.mask_index.tolist(), [2, 1, 0])  # block order is search, titles, availability

    def test_gated_requires_mask_metadata_for_every_block(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            build(fusion="gated", mask_groups=["search_trends"])

    def test_bad_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            build(fusion="average")
        for length in (12, 8, 520):
            with self.assertRaises(ValueError):
                build(sequence_length=length)

    def test_state_dict_round_trips_through_a_rebuilt_model(self):
        model = build().eval()
        rebuilt = build(backbone_config={"d_model": D_MODEL}).eval()
        rebuilt.load_state_dict(model.state_dict())
        x = torch.randn(3, 6)
        torch.testing.assert_close(model(x), rebuilt(x))

    def test_both_fusion_modes_start_by_predicting_the_training_mean(self):
        for fusion in ("concat", "gated"):
            model = build(fusion=fusion).eval()
            out = model(torch.randn(6, 6), torch.ones(6, 3))
            torch.testing.assert_close(out, torch.zeros(6))

    def test_head_matches_the_specified_architecture(self):
        head = MomentRegressionHead(32, 256, 0.1)
        kinds = [type(m).__name__ for m in head.hidden] + [type(head.out).__name__]
        self.assertEqual(kinds, ["LayerNorm", "Linear", "GELU", "Dropout", "Linear"])
        self.assertEqual(head.hidden[1].out_features, 256)
        self.assertEqual(head.out.out_features, 1)
        self.assertEqual(head(torch.randn(4, 32)).shape, (4,))


class ScheduleTests(unittest.TestCase):
    training_cfg = {"epochs": 10, "patience": 7, "freeze_pretrained_epochs": 3, "head_learning_rate": 1e-3,
                    "ttm_learning_rate": 1e-5, "chronos2_learning_rate": 3e-6}

    def test_legacy_models_keep_two_phases_with_one_patience_counter(self):
        plan = training.build_schedule("ttm", self.training_cfg, {})
        self.assertTrue(plan["shared_patience"])
        self.assertEqual([(s["name"], s["epochs"], s["backbone"]) for s in plan["stages"]],
                         [("head-only", 3, "frozen"), ("fine-tune", 7, "all")])
        self.assertEqual(plan["stages"][1]["backbone_lr"], 1e-5)

    def test_frozen_for_all_epochs_when_requested(self):
        plan = training.build_schedule("chronos2", self.training_cfg, {"freeze_pretrained": True})
        self.assertEqual([(s["name"], s["epochs"]) for s in plan["stages"]], [("head-only", 10)])

    def test_staged_model_gets_per_stage_settings(self):
        cfg = {"stages": [
            {"name": "a", "epochs": 4, "backbone": "frozen", "head_lr": 1e-3, "patience": 2},
            {"name": "b", "epochs": 0, "backbone": "all"},
            {"name": "c", "epochs": 3, "backbone": "last_blocks", "unfreeze_last_blocks": 4, "backbone_lr": 1e-5},
        ]}
        plan = training.build_schedule("moment", self.training_cfg, cfg)
        self.assertFalse(plan["shared_patience"])
        self.assertEqual([s["name"] for s in plan["stages"]], ["a", "c"])  # zero-epoch stage is skipped
        self.assertEqual(plan["stages"][0]["patience"], 2)
        self.assertEqual(plan["stages"][1]["patience"], 7)  # inherited
        self.assertEqual(plan["stages"][1]["unfreeze_last_blocks"], 4)
        with self.assertRaises(ValueError):
            training.build_schedule("moment", self.training_cfg, {"stages": [{"epochs": 1, "backbone": "x"}]})
        with self.assertRaises(ValueError):
            training.build_schedule("moment", self.training_cfg, {"stages": [{"epochs": 0}]})

    def test_batch_size_is_per_model_with_legacy_fallbacks(self):
        cfg = {"batch_size": 8, "chronos2_batch_size": 2}
        self.assertEqual(training._model_batch_size("ttm", cfg, {}), 8)
        self.assertEqual(training._model_batch_size("chronos2", cfg, {}), 2)
        self.assertEqual(training._model_batch_size("moment", cfg, {"batch_size": 4}), 4)


class StagedTrainingTests(unittest.TestCase):
    def run_moment(self, tmp, fusion="concat", stages=None, epochs_overrides=None):
        root = Path(tmp)
        _, prepared = prepare(root, make_dataset(n_weeks=40))
        save_prepared_splits(prepared, root / "out")
        cfg = {
            "paths": {"output": "out"},
            "training": {"seed": 1, "epochs": 99, "batch_size": 16, "patience": 99, "min_delta": 0.0,
                         "freeze_pretrained_epochs": 0, "head_learning_rate": 0.01, "weight_decay": 0.0,
                         "gradient_clip_norm": 1.0, "device": "cpu", "progress_bar": False,
                         "log_every_n_batches": 0},
            "models": {"moment": {
                "model_id": "fake/moment", "sequence_length": 16, "batch_size": 16, "fusion": fusion,
                "stages": stages or [
                    {"name": "adapter_head", "epochs": 2, "patience": 2, "backbone": "frozen", "head_lr": 0.01},
                    {"name": "top_blocks", "epochs": 2, "patience": 2, "backbone": "last_blocks",
                     "unfreeze_last_blocks": 2, "backbone_lr": 1e-3, "head_lr": 0.003},
                    {"name": "full_finetune", "epochs": 1, "patience": 2, "backbone": "all",
                     "backbone_lr": 1e-4, "head_lr": 0.001},
                ]}},
            "reporting": {},
        }
        buffer = io.StringIO()
        with fake_momentfm(), contextlib.redirect_stdout(buffer):
            result = training.train_one_model("moment", cfg, root, root / "out")
        return result, buffer.getvalue(), root / "out"

    def test_three_stages_run_in_order_with_their_own_trainable_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, output, out = self.run_moment(tmp)
            history = self.history(out)
        for needle in ("stage 1/3 'adapter_head': backbone frozen", "stage 2/3 'top_blocks': top 2 backbone blocks",
                       "stage 3/3 'full_finetune': whole backbone trainable", "early stopping is per stage",
                       "restoring the best checkpoint", "all stages finished"):
            self.assertIn(needle, output)
        self.assertEqual([h["phase"] for h in history], ["adapter_head"] * 2 + ["top_blocks"] * 2 + ["full_finetune"])
        self.assertEqual([h["epoch"] for h in history], [1, 2, 3, 4, 5])
        trainable = [int(line.split(": ")[1].split("M")[0].replace(".", "")) for line in output.splitlines() if "starts:" in line]
        self.assertEqual(len(trainable), 3)

    def history(self, out):
        import json
        return json.loads((out / "models" / "moment" / "best" / "training_summary.json").read_text())["history"]

    def test_gated_fusion_trains_and_reports_gate_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, output, out = self.run_moment(tmp, fusion="gated")
            self.assertIn("fusion=gated", output)
            self.assertIn("gate weight when present (val)", output)
            self.assertIn("gate weight when present (test)", output)
            summary = __import__("json").loads((out / "models" / "moment" / "gate_summary.json").read_text())
            titles = summary["test"]["titles_bge"]
            self.assertEqual(titles["mean_weight_when_absent"], 0.0)
            self.assertGreater(titles["mean_weight_when_present"], 0.0)
            self.assertAlmostEqual(titles["presence_rate"], 0.5, delta=0.1)
            self.assertEqual(result["fusion"], "gated")

    def test_a_stage_that_never_improves_stops_early_without_ending_the_run(self):
        stages = [
            {"name": "s1", "epochs": 8, "patience": 1, "backbone": "frozen", "head_lr": 0.0},  # lr 0: cannot improve
            {"name": "s2", "epochs": 1, "patience": 1, "backbone": "all", "backbone_lr": 1e-4, "head_lr": 0.001},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            _, output, out = self.run_moment(tmp, stages=stages)
            self.assertIn("stage 's1' stopped early", output)
            history = self.history(out)
            self.assertEqual([h["phase"] for h in history], ["s1", "s1", "s2"])  # s1 cut short, s2 still ran


if __name__ == "__main__":
    unittest.main()
