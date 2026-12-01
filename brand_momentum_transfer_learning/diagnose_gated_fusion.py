#!/usr/bin/env python3
"""Controlled synthetic check of the optional gated-fusion idea (no data, no pretrained model).

Uses the project's real GatedModalityFusion and MomentRegressionHead on a task whose answer is
known: label = sum of the signals of the modalities that are PRESENT. Absent modalities carry
junk. Scenarios A-D use random noise as junk; E-F use a FIXED CONSTANT, which is what an absent
block really is in this pipeline (the adapter applied to standardised zeros). Train and test can
differ in how often each modality is present.

Variants (same head width, optimiser and budget):
  concat        flatten -> MomentRegressionHead           (the default model)
  concat+masks  flatten + masks -> head                  (is it enough to be TOLD what is missing?)
  gated softmax / sigmoid / none   GatedModalityFusion -> Linear   (none = hard 0/1 mask, no learning)

    python diagnose_gated_fusion.py            # about 2 minutes on CPU
    python diagnose_gated_fusion.py --seeds 2  # quick look
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import torch
from torch import nn

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from brand_momentum_transfer.models.moment import GatedModalityFusion, MomentRegressionHead  # noqa: E402

WIDTH, MODALITIES, SAMPLES = 20, 5, 4000
COEF = np.array([1.5, 1.0, 0.8, 0.6, 0.5], dtype=np.float32)
SHARED = [0.5, 0.5, 0.5, 0.5, 1.0]
SHIFTED = [0.1, 0.1, 0.1, 0.1, 1.0]
RARE = [0.2, 0.05, 0.02, 0.2, 1.0]
SCENARIOS = {
    "A same presence train/test, absent = noise": (SHARED, SHARED, 1.0),
    "B presence shifts, absent = noise": (SHARED, SHIFTED, 1.0),
    "C shift + loud noise in absent slot": (SHARED, SHIFTED, 5.0),
    "D rare modalities (2-20% present), noise": (RARE, RARE, 1.0),
    "E rare modalities, absent = fixed constant": (RARE, RARE, 0.0),
    "F presence shifts, absent = fixed constant": (SHARED, SHIFTED, 0.0),
}


def make(rng, n, p_present, junk_scale):
    mask = (rng.random((n, MODALITIES)) < np.asarray(p_present)).astype(np.float32)
    mask[:, -1] = 1.0  # the last modality (like Trends) is always present
    signal = rng.normal(size=(n, MODALITIES)).astype(np.float32)
    y = (mask * signal * COEF).sum(1) + 0.3 * rng.normal(size=n)
    basis = np.random.default_rng(123).normal(size=(MODALITIES, WIDTH)).astype(np.float32)
    present = signal[:, :, None] * basis[None] + 0.2 * rng.normal(size=(n, MODALITIES, WIDTH)).astype(np.float32)
    if junk_scale == 0.0:
        constant = np.random.default_rng(7).normal(size=(MODALITIES, WIDTH)).astype(np.float32) * 2.0
        junk = np.broadcast_to(constant, (n, MODALITIES, WIDTH))
    else:
        junk = junk_scale * rng.normal(size=(n, MODALITIES, WIDTH)).astype(np.float32) + 2.0
    h = np.where(mask[:, :, None] > 0, present, junk)
    return torch.tensor(h), torch.tensor(mask), torch.tensor(y.astype(np.float32))


class Concat(nn.Module):
    def __init__(self, with_masks):
        super().__init__()
        self.with_masks = with_masks
        self.head = MomentRegressionHead(MODALITIES * WIDTH + (MODALITIES if with_masks else 0), 64, 0.0)

    def forward(self, h, m):
        return self.head(torch.cat([h.flatten(1)] + ([m] if self.with_masks else []), -1))


class Gated(nn.Module):
    def __init__(self, gate_type):
        super().__init__()
        self.fusion = GatedModalityFusion(MODALITIES, WIDTH, 64, 16, 0.0, gate_type=gate_type)
        self.out = nn.Linear(64, 1)

    def forward(self, h, m):
        return self.out(self.fusion(h, m)[0]).squeeze(-1)


VARIANTS = {
    "concat": lambda: Concat(False),
    "concat+masks": lambda: Concat(True),
    "gated softmax": lambda: Gated("softmax"),
    "gated sigmoid": lambda: Gated("sigmoid"),
    "mask only (none)": lambda: Gated("none"),
}


def fit(model, train, test, seed, epochs=60):
    torch.manual_seed(seed)
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-3, weight_decay=1e-4)
    (h_train, m_train, y_train), (h_test, m_test, y_test) = train, test
    for _ in range(epochs):
        model.train()
        order = torch.randperm(len(y_train))
        for start in range(0, len(y_train), 128):
            index = order[start:start + 128]
            loss = nn.functional.huber_loss(model(h_train[index], m_train[index]), y_train[index])
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
    model.eval()
    with torch.no_grad():
        return float(((model(h_test, m_test) - y_test) ** 2).mean())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", type=int, default=6)
    args = parser.parse_args()
    print(f"test MSE (lower is better; label variance ~4.4), mean +- std over {args.seeds} seeds\n")
    print(f"{'scenario':<46}" + "".join(f"{name:>22}" for name in VARIANTS))
    for name, (p_train, p_test, junk) in SCENARIOS.items():
        cells = []
        for build in VARIANTS.values():
            scores = []
            for seed in range(args.seeds):
                rng = np.random.default_rng(seed)
                train, test = make(rng, SAMPLES, p_train, junk), make(rng, SAMPLES, p_test, junk)
                scores.append(fit(build(), train, test, seed))
            cells.append(f"{np.mean(scores):7.3f} +- {np.std(scores):5.3f}")
        print(f"{name:<46}" + "".join(f"{cell:>22}" for cell in cells), flush=True)


if __name__ == "__main__":
    main()
