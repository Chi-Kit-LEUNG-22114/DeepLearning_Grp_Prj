from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def load_config(path: str | Path) -> tuple[dict[str, Any], Path]:
    config_path = Path(path).expanduser().resolve()
    with config_path.open("r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError(f"Configuration must be a YAML mapping: {config_path}")
    return config, config_path.parent.parent


def resolve_path(project_root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (project_root / path).resolve()


TARGET_CHOICES = ("bmi", "bmi_raw")


def apply_target(config: dict[str, Any], target: str | None) -> dict[str, Any]:
    """Select the supervised target and isolate non-default targets' outputs.

    The default target (bmi) keeps the configured output root. Any other target
    writes under <output>/<target>/ so checkpoints, splits, and reports for bmi
    and bmi_raw never overwrite each other. Both models compared within one
    target still share that target's exact split and preprocessing artifacts.
    """
    if target is None:
        return config
    if target not in TARGET_CHOICES:
        raise ValueError(f"Unknown target {target!r}; choose from {TARGET_CHOICES}.")
    config["columns"]["target"] = target
    default_target = "bmi"
    if target != default_target:
        config["paths"]["output"] = str(Path(config["paths"]["output"]) / target)
    return config
