"""Explicit model profiles for research synthesis."""

import json
import os
from dataclasses import dataclass
from pathlib import Path

_CODEX_MODELS = {"astra-low": "gpt-6.3-astra", "terra-low": "gpt-6.1-terra"}
PROFILES = (*_CODEX_MODELS, "qwen-local")


@dataclass(frozen=True)
class ResearchModel:
    profile: str
    provider: str
    model: str
    effort: str | None = None

    @property
    def identity(self) -> str:
        return json.dumps(
            [self.profile, self.provider, self.model, self.effort],
            separators=(",", ":"),
        )


def resolve(profile: str | None) -> ResearchModel | None:
    """Leave the existing MLX and HTTP selection untouched without a profile."""
    if profile is None:
        return None
    if profile not in PROFILES:
        raise ValueError(f"Expected a research model profile from {PROFILES}")
    if profile in _CODEX_MODELS:
        return ResearchModel(profile, "codex", _CODEX_MODELS[profile], "low")

    directory = os.environ.get("GREPHOPPER_MLX_DIR")
    if not directory:
        raise ValueError("qwen-local requires GREPHOPPER_MLX_DIR")
    error = "GREPHOPPER_MLX_DIR must point to a local MLX directory with config.json"
    try:
        root = Path(directory).expanduser().resolve(strict=True)
        configured = (root / "config.json").is_file()
    except (OSError, RuntimeError) as exc:
        raise ValueError(error) from exc
    if not configured:
        raise ValueError(error)
    return ResearchModel(profile, "mlx", str(root))
