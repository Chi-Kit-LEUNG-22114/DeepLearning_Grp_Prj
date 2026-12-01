from __future__ import annotations

import torch
from torch import nn

from .common import ModalityAdapters, ScalarRegressionHead, TransferModelBase, ordered_feature_groups


class TTMMultimodalRegressor(TransferModelBase):
    """TTM r2.1 backbone reused as a feature-mixing encoder for one brand-week row.

    Input is a single standardized feature vector ``[batch, feature]``. Modality
    adapters expand each feature block into a short learned pseudo-series
    ``[batch, sequence_length, channels]``; the pretrained TTM mixer processes it and
    a new scalar head regresses the label. There is no weekly history.
    """

    def __init__(
        self,
        feature_groups: dict[str, list[int]],
        model_config: dict,
        dropout: float = 0.2,
    ):
        super().__init__()
        try:
            from tsfm_public.models.tinytimemixer import (
                TinyTimeMixerConfig,
                TinyTimeMixerForPrediction,
            )
        except ImportError as exc:
            raise ImportError(
                "TTM requires granite-tsfm. Install the project requirements first."
            ) from exc

        groups = ordered_feature_groups(feature_groups)
        latent_per_block = int(model_config.get("latent_channels_per_block", 1))
        # The r2.1 52-16 checkpoint was pretrained with a 52-step context, so the
        # pseudo-series length defaults to (and should stay at) 52.
        self.sequence_length = int(model_config.get("sequence_length", 52))
        self.adapters = ModalityAdapters(
            groups,
            latent_per_block,
            self.sequence_length,
            hidden_width=int(model_config.get("adapter_hidden_width", 64)),
            dropout=dropout,
        )
        self.block_names = list(groups)
        self.block_slices = dict(self.adapters.channel_slices)
        self.prediction_length = int(model_config.get("prediction_length", 16))
        self.frequency_token = int(model_config.get("frequency_token", 9))
        self.model_id = model_config["model_id"]
        self.revision = model_config["revision"]
        self.pretrained_weights = bool(model_config.get("pretrained", True))

        backbone_config = model_config.get("backbone_config")
        shape_overrides = dict(
            context_length=self.sequence_length,
            prediction_length=self.prediction_length,
            num_input_channels=self.adapters.output_channels,
        )
        if backbone_config:
            # Inference rebuilds the architecture from the saved config; every weight
            # then comes from model.safetensors, with no Hub request.
            config = TinyTimeMixerConfig.from_dict(backbone_config)
            self.pretrained = TinyTimeMixerForPrediction(config)
        elif self.pretrained_weights:
            self.pretrained = TinyTimeMixerForPrediction.from_pretrained(
                self.model_id,
                revision=self.revision,
                ignore_mismatched_sizes=True,
                **shape_overrides,
            )
        else:
            # Control experiment: identical architecture, random initialization.
            config = TinyTimeMixerConfig.from_pretrained(
                self.model_id, revision=self.revision, **shape_overrides
            )
            self.pretrained = TinyTimeMixerForPrediction(config)
        self.pretrained.config.num_input_channels = self.adapters.output_channels
        self.pretrained.config.prediction_length = self.prediction_length
        self.pretrained.config.context_length = self.sequence_length

        # Backbone hidden states are [batch, channels, patches, d_model].
        hidden_width = int(self.pretrained.config.d_model)
        representation_width = (
            self.adapters.output_channels * hidden_width
            + self.adapters.output_channels * self.prediction_length
        )
        self.regression_head = ScalarRegressionHead(
            representation_width, hidden_width=128, dropout=dropout
        )

    def forward(self, x: torch.Tensor, mask: torch.Tensor | None = None) -> torch.Tensor:
        latent = self.adapters(x)  # [B, sequence_length, channels]
        freq_token = torch.full(
            (latent.shape[0],),
            self.frequency_token,
            dtype=torch.long,
            device=latent.device,
        )
        output = self.pretrained(
            past_values=latent,
            freq_token=freq_token,
            return_dict=True,
        )
        forecast = output.prediction_outputs
        backbone = output.backbone_hidden_state
        if forecast is None or backbone is None:
            raise RuntimeError(
                "TTM did not return prediction_outputs and backbone_hidden_state; "
                "check the installed granite-tsfm version."
            )
        # The forecast is inverse-scaled by TTM's per-channel loc/scale, so it still
        # carries the amplitude that the backbone's input normalization removes.
        hidden_summary = backbone.mean(dim=2).flatten(start_dim=1)
        forecast_summary = forecast.flatten(start_dim=1)
        return self.regression_head(
            torch.cat([hidden_summary, forecast_summary], dim=-1)
        )
