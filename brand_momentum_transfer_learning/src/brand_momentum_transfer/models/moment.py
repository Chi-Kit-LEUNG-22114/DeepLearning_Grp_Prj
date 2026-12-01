from __future__ import annotations

import json

import torch
from torch import nn

from .common import ModalityAdapters, TransferModelBase, ordered_feature_groups

ENCODER_ONLY_UNUSED = "encoder.embed_tokens"  # T5 token embedding (33M params), never used by MOMENT


class MomentRegressionHead(nn.Module):
    """LayerNorm -> Linear(-> hidden) -> GELU -> Dropout -> Linear(-> 1)."""

    def __init__(self, input_width: int, hidden_width: int = 256, dropout: float = 0.1):
        super().__init__()
        self.hidden = nn.Sequential(
            nn.LayerNorm(input_width),
            nn.Linear(input_width, hidden_width),
            nn.GELU(),
            nn.Dropout(dropout),
        )
        self.out = nn.Linear(hidden_width, 1)
        # Start by predicting the training mean (0 in standardized units) instead of an
        # arbitrary large value; avoids a violent first epoch through the pretrained backbone.
        nn.init.zeros_(self.out.weight)
        nn.init.zeros_(self.out.bias)

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        return self.out(self.hidden(values)).squeeze(-1)


class GatedModalityFusion(nn.Module):
    """Mask-aware gated fusion that keeps every modality's own vector.

    For modality ``m`` with representation ``h_m`` and availability ``mask_m`` (1 = the
    brand-week has this modality, 0 = absent):

        alpha = softmax_m( g_m([LN(h_m); mask_m]) )   over the PRESENT modalities only
        z     = MLP([alpha_1 h_1; ...; alpha_M h_M; mask_1; ...; mask_M])

    A plain weighted sum would erase modality-specific information, so the weighted
    vectors are concatenated, not summed. Absent modalities get exactly zero weight and the
    masks are given to the MLP explicitly. If a row has no present modality at all, all are
    treated as present (never an empty softmax).

    ``gate_type``: ``softmax`` (default, weights compete and sum to 1 over present
    modalities), ``sigmoid`` (independent weights) or ``none`` (hard 0/1 mask only), so the
    contribution of each ingredient can be ablated. ``append_masks`` toggles the explicit
    mask inputs. The last gate layer is zero-initialised, so training starts from uniform
    weights over the present modalities.
    """

    def __init__(
        self,
        n_modalities: int,
        width: int,
        output_width: int = 256,
        gate_hidden_width: int = 32,
        dropout: float = 0.1,
        gate_type: str = "softmax",
        append_masks: bool = True,
    ):
        super().__init__()
        if gate_type not in {"softmax", "sigmoid", "none"}:
            raise ValueError(f"Unknown gate_type {gate_type!r}; use softmax, sigmoid or none.")
        self.n_modalities = int(n_modalities)
        self.gate_type = gate_type
        self.append_masks = bool(append_masks)
        self.gate_norm = nn.LayerNorm(width, elementwise_affine=False)
        self.gates = nn.ModuleList()
        for _ in range(self.n_modalities):
            gate = nn.Sequential(
                nn.Linear(width + 1, gate_hidden_width), nn.GELU(), nn.Linear(gate_hidden_width, 1)
            )
            nn.init.zeros_(gate[2].weight)
            nn.init.zeros_(gate[2].bias)
            self.gates.append(gate)
        in_width = self.n_modalities * width + (self.n_modalities if self.append_masks else 0)
        self.mlp = nn.Sequential(
            nn.LayerNorm(in_width), nn.Linear(in_width, output_width), nn.GELU(), nn.Dropout(dropout)
        )
        self.last_alpha: torch.Tensor | None = None

    def forward(self, per_modality: torch.Tensor, mask: torch.Tensor):
        # per_modality: [B, M, W]; mask: [B, M]
        mask = mask.to(per_modality.dtype)
        present = mask > 0.5
        present = present | ~present.any(dim=-1, keepdim=True)  # no empty softmax
        normed = self.gate_norm(per_modality)
        logits = torch.cat(
            [
                gate(torch.cat([normed[:, index], mask[:, index : index + 1]], dim=-1))
                for index, gate in enumerate(self.gates)
            ],
            dim=-1,
        )
        if self.gate_type == "softmax":
            alpha = torch.softmax(logits.masked_fill(~present, -1e4), dim=-1)
            alpha = alpha * present  # exactly zero for absent modalities
        elif self.gate_type == "sigmoid":
            alpha = torch.sigmoid(logits) * present
        else:
            alpha = present.to(per_modality.dtype)
        parts = [(per_modality * alpha.unsqueeze(-1)).flatten(start_dim=1)]
        if self.append_masks:
            parts.append(mask)
        self.last_alpha = alpha.detach()
        return self.mlp(torch.cat(parts, dim=-1)), alpha


class MomentMultimodalRegressor(TransferModelBase):
    """MOMENT-1-large (T5 encoder, 24 blocks, d_model 1024) reused for one brand-week row.

    A standardized feature row ``[batch, feature]`` is expanded by per-modality adapters
    into pseudo-series ``[batch, channels, sequence_length]`` (one channel per block).
    MOMENT is channel-independent: each channel is patched (8 steps), embedded and passed
    through the pretrained encoder, then mean-pooled over patches. Its RevIN
    normalisation erases each series' offset and scale, so those are returned to the
    head explicitly. The per-block vectors are fused with either

    * ``concat`` (default): flatten -> regression head, or
    * ``gated``: :class:`GatedModalityFusion` (needs the modality-availability mask).

    The pretrained encoder is inside the gradient path; training is staged by the trainer
    (adapters+head with the backbone frozen, then top blocks, then optionally everything).
    """

    def __init__(
        self,
        feature_groups: dict[str, list[int]],
        model_config: dict,
        dropout: float = 0.2,
    ):
        super().__init__()
        try:
            from momentfm.models.moment import MOMENT, MOMENTPipeline
        except ImportError as exc:
            raise ImportError(
                "MOMENT requires the momentfm package. Install it WITHOUT its pinned "
                "dependencies: `pip install --no-deps momentfm` (see requirements.txt)."
            ) from exc

        groups = ordered_feature_groups(feature_groups)
        self.sequence_length = int(model_config.get("sequence_length", 64))
        patch_len = 8
        if self.sequence_length % patch_len or not 2 * patch_len <= self.sequence_length <= 512:
            raise ValueError(
                f"sequence_length must be a multiple of {patch_len} between {2 * patch_len} and 512."
            )
        self.adapters = ModalityAdapters(
            groups,
            int(model_config.get("latent_channels_per_block", 1)),
            self.sequence_length,
            hidden_width=int(model_config.get("adapter_hidden_width", 64)),
            dropout=dropout,
        )
        self.block_names = list(groups)
        self.block_slices = dict(self.adapters.channel_slices)
        self.model_id = model_config["model_id"]
        self.pretrained_weights = bool(model_config.get("pretrained", True))
        self.fusion_mode = str(model_config.get("fusion", "concat"))
        if self.fusion_mode not in {"concat", "gated"}:
            raise ValueError(f"Unknown fusion {self.fusion_mode!r}; use concat or gated.")

        backbone_kwargs = {
            "task_name": "embedding",
            "enable_gradient_checkpointing": bool(model_config.get("gradient_checkpointing", False)),
        }
        backbone_config = model_config.get("backbone_config")
        if backbone_config:
            # Inference rebuilds the architecture from the saved config; all weights then
            # come from model.safetensors (no Hub request).
            config = dict(backbone_config)
            config["task_name"] = "embedding"
            self.pretrained = MOMENT(config, model_kwargs=backbone_kwargs)
            self.pretrained.head = nn.Identity()
        elif self.pretrained_weights:
            pipeline = MOMENTPipeline.from_pretrained(self.model_id, model_kwargs=backbone_kwargs)
            pipeline.init()
            self.pretrained = pipeline
        else:
            # Control experiment: identical architecture, random initialisation.
            from huggingface_hub import hf_hub_download

            with open(hf_hub_download(self.model_id, "config.json"), encoding="utf-8") as handle:
                config = json.load(handle)
            config["task_name"] = "embedding"
            self.pretrained = MOMENT(config, model_kwargs=backbone_kwargs)
            self.pretrained.head = nn.Identity()
        self.d_model = int(self.pretrained.config.d_model)

        # Per channel: pooled MOMENT embedding + RevIN loc + log(RevIN scale).
        self.representation_width = self.d_model + 2
        head_hidden = int(model_config.get("head_hidden_width", 256))
        head_dropout = float(model_config.get("head_dropout", 0.1))
        n_blocks = len(self.block_names)
        self.fusion = None
        if self.fusion_mode == "concat":
            self.regression_head = MomentRegressionHead(
                n_blocks * self.representation_width, head_hidden, head_dropout
            )
        else:
            mask_groups = list(model_config.get("mask_groups") or [])
            missing = [name for name in self.block_names if name not in mask_groups]
            if missing:
                raise ValueError(
                    "Gated fusion needs a modality mask for every block; missing "
                    f"{missing}. Re-run prepare_data.py to rebuild the shared arrays."
                )
            self.register_buffer(
                "mask_index",
                torch.as_tensor([mask_groups.index(name) for name in self.block_names], dtype=torch.long),
                persistent=False,
            )
            self.fusion = GatedModalityFusion(
                n_blocks,
                self.representation_width,
                output_width=head_hidden,
                gate_hidden_width=int(model_config.get("gate_hidden_width", 32)),
                dropout=head_dropout,
                gate_type=str(model_config.get("gate_type", "softmax")),
                append_masks=bool(model_config.get("append_masks", True)),
            )
            self.regression_head = nn.Linear(head_hidden, 1)
            nn.init.zeros_(self.regression_head.weight)  # start at the training mean, as in the concat head
            nn.init.zeros_(self.regression_head.bias)

    # ----- trainability -------------------------------------------------------------
    def set_pretrained_trainable(self, trainable: bool) -> None:
        for name, parameter in self.pretrained.named_parameters():
            parameter.requires_grad = bool(trainable) and not name.startswith(ENCODER_ONLY_UNUSED)

    def _unfreeze_last_blocks(self, count: int) -> None:
        encoder = self.pretrained.encoder
        blocks = list(encoder.block)
        if count > len(blocks):
            raise ValueError(f"unfreeze_last_blocks={count} exceeds the {len(blocks)} encoder blocks.")
        for module in [*blocks[-count:], encoder.final_layer_norm]:
            module.requires_grad_(True)
            module.train()

    def backbone_config_dict(self) -> dict:
        return json.loads(json.dumps(vars(self.pretrained.config), default=str))

    @property
    def last_gate_alpha(self) -> torch.Tensor | None:
        return None if self.fusion is None else self.fusion.last_alpha

    # ----- forward ------------------------------------------------------------------
    def block_representations(self, x: torch.Tensor) -> torch.Tensor:
        latent = self.adapters(x)  # [B, T, C]
        series = latent.transpose(1, 2).contiguous()  # [B, C, T]
        batch = series.shape[0]
        input_mask = torch.ones(batch, self.sequence_length, device=series.device, dtype=series.dtype)
        encoded = self.pretrained.embed(x_enc=series, input_mask=input_mask, reduction="none").embeddings
        pooled = encoded.mean(dim=2)  # mean over patches (all valid): [B, C, d_model]
        normalizer = self.pretrained.normalizer
        stats = torch.stack(
            [
                normalizer.mean.squeeze(-1),
                torch.log(normalizer.stdev.squeeze(-1).clamp_min(1e-6)),
            ],
            dim=-1,
        ).to(pooled.dtype)  # [B, C, 2]
        per_channel = torch.cat([pooled, stats], dim=-1)
        return torch.stack(
            [per_channel[:, start:end].mean(dim=1) for start, end in (self.block_slices[n] for n in self.block_names)],
            dim=1,
        )  # [B, n_blocks, d_model + 2]

    def forward(self, x: torch.Tensor, mask: torch.Tensor | None = None) -> torch.Tensor:
        blocks = self.block_representations(x)
        if self.fusion is None:
            return self.regression_head(blocks.flatten(start_dim=1))
        if mask is None or mask.ndim != 2 or mask.shape[1] == 0:
            raise ValueError("Gated fusion needs the [batch, n_mask_groups] modality-availability mask.")
        fused, _ = self.fusion(blocks, mask.index_select(1, self.mask_index))
        return self.regression_head(fused).squeeze(-1)
