from __future__ import annotations

import torch
from torch import nn

from .common import ModalityAdapters, ScalarRegressionHead, TransferModelBase, ordered_feature_groups


class Chronos2MultimodalRegressor(TransferModelBase):
    """Chronos-2 encoder reused as a feature-mixing encoder for one brand-week row.

    Input is a single standardized feature vector ``[batch, feature]``. Modality
    adapters expand each block into ``latent_channels_per_block`` pseudo-series of
    ``sequence_length`` steps. Chronos-2 treats the series of one sample as related
    variates (group attention), and a new scalar head regresses the label from the
    final contextual token plus the instance-normalization statistics. There is no
    weekly history.
    """

    def __init__(
        self,
        feature_groups: dict[str, list[int]],
        model_config: dict,
        dropout: float = 0.2,
    ):
        super().__init__()
        try:
            from chronos import Chronos2Pipeline
            from chronos.chronos2 import Chronos2CoreConfig, Chronos2Model
        except ImportError as exc:
            raise ImportError(
                "Chronos-2 requires chronos-forecasting>=2.2.0."
            ) from exc

        groups = ordered_feature_groups(feature_groups)
        latent_per_block = int(model_config.get("latent_channels_per_block", 2))
        # Chronos-2 patches inputs in steps of 16, so use a multiple of 16.
        self.sequence_length = int(model_config.get("sequence_length", 32))
        self.adapters = ModalityAdapters(
            groups,
            latent_per_block,
            self.sequence_length,
            hidden_width=int(model_config.get("adapter_hidden_width", 64)),
            dropout=dropout,
        )
        self.block_names = list(groups)
        self.block_slices = dict(self.adapters.channel_slices)
        self.num_output_patches = int(model_config.get("num_output_patches", 1))
        self.model_id = model_config["model_id"]
        self.pretrained_weights = bool(model_config.get("pretrained", True))

        backbone_config = model_config.get("backbone_config")
        if backbone_config:
            config = Chronos2CoreConfig.from_dict(backbone_config)
            self.pretrained = Chronos2Model(config)
            self._pipeline = None
        elif self.pretrained_weights:
            # Keep the library's public pipeline for model loading and use its
            # differentiable core encoder for the custom regression task.
            self._pipeline = Chronos2Pipeline.from_pretrained(
                self.model_id, device_map="cpu"
            )
            self.pretrained = self._pipeline.model
        else:
            # Control experiment: identical architecture, random initialization.
            self.pretrained = Chronos2Model(Chronos2CoreConfig.from_pretrained(self.model_id))
            self._pipeline = None
        hidden_width = int(self.pretrained.config.d_model)
        # Per block: pooled contextual token (d_model) + loc + log(scale). The
        # instance normalization removes each pseudo-series' offset and amplitude, so
        # they are given back to the head explicitly.
        self.regression_head = ScalarRegressionHead(
            len(groups) * (hidden_width + 2), hidden_width=192, dropout=dropout
        )

    def forward(self, x: torch.Tensor, mask: torch.Tensor | None = None) -> torch.Tensor:
        latent = self.adapters(x)  # [B, sequence_length, variates]
        batch_size, sequence_length, num_variates = latent.shape
        context = latent.transpose(1, 2).reshape(
            batch_size * num_variates, sequence_length
        )
        group_ids = torch.arange(
            batch_size, device=context.device, dtype=torch.long
        ).repeat_interleave(num_variates)
        encoder_output, loc_scale, _, _ = self.pretrained.encode(
            context=context,
            group_ids=group_ids,
            num_output_patches=self.num_output_patches,
        )
        # encode() appends a future query token after the optional register token;
        # the final token is the contextual representation used for the label.
        query = encoder_output.last_hidden_state[:, -1, :].reshape(
            batch_size, num_variates, -1
        )
        loc, scale = loc_scale
        stats = torch.stack(
            [
                loc.reshape(batch_size, num_variates).to(query.dtype),
                torch.log(scale.reshape(batch_size, num_variates).clamp_min(1e-6)).to(query.dtype),
            ],
            dim=-1,
        )  # [B, variates, 2]
        per_variate = torch.cat([query, stats], dim=-1)
        block_representations = []
        for name in self.block_names:
            start, end = self.block_slices[name]
            block_representations.append(per_variate[:, start:end].mean(dim=1))
        return self.regression_head(torch.cat(block_representations, dim=-1))
