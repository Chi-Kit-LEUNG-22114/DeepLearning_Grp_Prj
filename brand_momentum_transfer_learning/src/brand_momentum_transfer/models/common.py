from __future__ import annotations

from collections import OrderedDict

import torch
from torch import nn


class ModalityAdapters(nn.Module):
    """Turn one brand-week feature vector into a short multichannel pseudo-series.

    The pretrained backbones expect ``[batch, time, channels]``, but a sample here is
    a single feature row (no weekly history). Each named feature block (Trends,
    BGE comments, CLIP images, ...) gets its own small learned network that maps the
    block's values to ``latent_channels_per_block`` sequences of ``sequence_length``
    steps. The "time" axis is therefore learned, not calendar time: the pretrained
    backbone is reused as a feature-mixing encoder whose input structure was swapped.
    """

    def __init__(
        self,
        feature_groups: dict[str, list[int]],
        latent_channels_per_block: int,
        sequence_length: int,
        hidden_width: int = 64,
        dropout: float = 0.1,
    ):
        super().__init__()
        if not feature_groups:
            raise ValueError("At least one feature group is required.")
        if latent_channels_per_block < 1:
            raise ValueError("latent_channels_per_block must be positive.")
        if sequence_length < 2:
            raise ValueError("sequence_length must be at least 2.")
        self.group_names = list(feature_groups)
        self.latent_channels = int(latent_channels_per_block)
        self.sequence_length = int(sequence_length)
        self.group_indices = {
            name: torch.as_tensor(indices, dtype=torch.long)
            for name, indices in feature_groups.items()
        }
        self.adapters = nn.ModuleDict()
        self.channel_slices: dict[str, tuple[int, int]] = {}
        cursor = 0
        for name, indices in feature_groups.items():
            if not indices:
                continue
            self.adapters[name] = nn.Sequential(
                nn.Linear(len(indices), hidden_width),
                nn.GELU(),
                nn.Dropout(dropout),
                nn.Linear(hidden_width, self.latent_channels * self.sequence_length),
            )
            self.channel_slices[name] = (cursor, cursor + self.latent_channels)
            cursor += self.latent_channels
        self.output_channels = cursor
        if self.output_channels == 0:
            raise ValueError("No non-empty feature groups were supplied.")

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: [batch, feature]  ->  [batch, sequence_length, channels]
        if x.ndim != 2:
            raise ValueError(f"Expected [batch, feature] input, got shape {tuple(x.shape)}.")
        batch = x.shape[0]
        outputs = []
        for name in self.group_names:
            if name not in self.adapters:
                continue
            indices = self.group_indices[name].to(x.device)
            block = x.index_select(dim=-1, index=indices)
            sequence = self.adapters[name](block).view(
                batch, self.latent_channels, self.sequence_length
            )
            outputs.append(sequence.transpose(1, 2))
        return torch.cat(outputs, dim=-1)


class ScalarRegressionHead(nn.Module):
    def __init__(self, input_width: int, hidden_width: int = 128, dropout: float = 0.2):
        super().__init__()
        self.layers = nn.Sequential(
            nn.LayerNorm(input_width),
            nn.Linear(input_width, hidden_width),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_width, hidden_width // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_width // 2, 1),
        )

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        return self.layers(values).squeeze(-1)


class TransferModelBase(nn.Module):
    """Shared transfer-learning plumbing: which parameters are pretrained, and how much of
    the pretrained backbone is trainable right now.

    ``forward(x, mask=None)``: ``x`` is a standardized ``[batch, feature]`` row, ``mask`` the
    optional ``[batch, n_mask_groups]`` modality-availability matrix (only the gated-fusion
    variant uses it).
    """

    def set_pretrained_trainable(self, trainable: bool) -> None:
        for parameter in self.pretrained.parameters():
            parameter.requires_grad = trainable

    def apply_backbone_mode(self, mode: str, last_blocks: int | None = None) -> None:
        """Set backbone trainability and dropout state. Call after ``model.train()``.

        ``frozen``: no backbone parameter is trained (and its dropout is off).
        ``all``: the whole backbone is trained.
        ``last_blocks``: only the top ``last_blocks`` transformer blocks (backbones that
        support it override ``_unfreeze_last_blocks``).
        """
        if mode == "frozen":
            self.set_pretrained_trainable(False)
            self.pretrained.eval()
        elif mode == "all":
            self.set_pretrained_trainable(True)
            self.pretrained.train()
        elif mode == "last_blocks":
            if not last_blocks or last_blocks < 1:
                raise ValueError("backbone mode 'last_blocks' needs unfreeze_last_blocks >= 1.")
            self.set_pretrained_trainable(False)
            self.pretrained.eval()
            self._unfreeze_last_blocks(int(last_blocks))
        else:
            raise ValueError(f"Unknown backbone mode {mode!r}; use frozen, last_blocks or all.")

    def _unfreeze_last_blocks(self, count: int) -> None:
        raise ValueError(f"{type(self).__name__} does not support partial backbone unfreezing.")

    def backbone_config_dict(self) -> dict:
        return self.pretrained.config.to_dict()

    def pretrained_parameters(self):
        return self.pretrained.parameters()

    def head_parameters(self):
        pretrained_ids = {id(parameter) for parameter in self.pretrained.parameters()}
        return (
            parameter
            for parameter in self.parameters()
            if id(parameter) not in pretrained_ids
        )

    def trainable_parameter_count(self) -> int:
        return int(sum(p.numel() for p in self.parameters() if p.requires_grad))


def ordered_feature_groups(groups: dict[str, list[int]]) -> dict[str, list[int]]:
    # Stable ordering makes adapter channels and checkpoints reproducible.
    preferred = (
        "search_trends",
        "comments_bge",
        "images_clip",
        "titles_bge",
        "titles_clip",
        "captions_bge",
        "captions_clip",
        "tags_bge",
        "numeric_context",
        "availability_quality",
    )
    ordered = OrderedDict()
    for name in preferred:
        if groups.get(name):
            ordered[name] = list(groups[name])
    for name in sorted(set(groups) - set(ordered)):
        if groups[name]:
            ordered[name] = list(groups[name])
    return dict(ordered)
