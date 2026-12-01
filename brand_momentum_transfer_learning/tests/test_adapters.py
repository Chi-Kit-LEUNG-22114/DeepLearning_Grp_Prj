from __future__ import annotations

import sys
import unittest
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from brand_momentum_transfer.models.common import ModalityAdapters, ordered_feature_groups


class AdapterTests(unittest.TestCase):
    def test_row_input_becomes_a_multichannel_pseudo_series(self):
        groups = {"text": [0, 1, 2], "image": [3, 4], "flags": [5]}
        adapter = ModalityAdapters(groups, latent_channels_per_block=2, sequence_length=8, dropout=0).eval()
        out = adapter(torch.randn(5, 6))
        self.assertEqual(tuple(out.shape), (5, 8, 6))  # [batch, sequence_length, 3 blocks x 2 channels]
        self.assertEqual(adapter.output_channels, 6)
        self.assertEqual(adapter.channel_slices["image"], (2, 4))

    def test_history_windows_are_rejected(self):
        adapter = ModalityAdapters({"text": [0, 1]}, 1, 8, dropout=0)
        with self.assertRaises(ValueError):
            adapter(torch.randn(2, 52, 2))  # the old [batch, weeks, features] layout

    def test_each_block_only_sees_its_own_features(self):
        adapter = ModalityAdapters({"a": [0, 1], "b": [2]}, 1, 6, dropout=0).eval()
        base = torch.randn(1, 3)
        changed = base.clone()
        changed[0, 2] += 5.0  # perturb block "b" only
        first, second = adapter(base), adapter(changed)
        torch.testing.assert_close(first[..., 0], second[..., 0])  # block "a" channel unchanged
        self.assertGreater((first[..., 1] - second[..., 1]).abs().max().item(), 0)

    def test_signal_and_gradients_flow_to_inputs_and_weights(self):
        adapter = ModalityAdapters({"text": [0, 1]}, 1, 4, dropout=0).eval()
        values = torch.tensor([[1.0, 2.0], [0.0, 0.0]], requires_grad=True)
        result = adapter(values)
        self.assertFalse(torch.allclose(result[0], result[1]))
        result.square().sum().backward()
        self.assertGreater(values.grad.abs().sum().item(), 0)
        first_layer = adapter.adapters["text"][0]
        self.assertGreater(first_layer.weight.grad.abs().sum().item(), 0)

    def test_adapter_state_reload_preserves_outputs(self):
        torch.manual_seed(42)
        first = ModalityAdapters({"text": [0, 1], "image": [2]}, 1, 6, dropout=0).eval()
        second = ModalityAdapters({"text": [0, 1], "image": [2]}, 1, 6, dropout=0).eval()
        second.load_state_dict(first.state_dict())
        values = torch.randn(2, 3)
        torch.testing.assert_close(first(values), second(values))

    def test_invalid_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            ModalityAdapters({"text": [0]}, 0, 8)
        with self.assertRaises(ValueError):
            ModalityAdapters({"text": [0]}, 1, 1)
        with self.assertRaises(ValueError):
            ModalityAdapters({}, 1, 8)

    def test_group_ordering_is_stable_and_complete(self):
        ordered = ordered_feature_groups({"zzz": [9], "numeric_context": [1], "search_trends": [0]})
        self.assertEqual(list(ordered), ["search_trends", "numeric_context", "zzz"])


if __name__ == "__main__":
    unittest.main()
