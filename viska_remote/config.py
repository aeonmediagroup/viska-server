"""Settings, read from environment variables (see deploy/env.example)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# The exact CT2 weights Viska's model catalogue ships for KB-Whisper Large
# (viska/data/models.json, id "kb-whisper-large-ct2").
DEFAULT_MODEL = "KBLab/kb-whisper-large"
DEFAULT_MODEL_REVISIONS = {
    "KBLab/kb-whisper-large": "d5d5984b4d8f7c4847a8ea203f1976285fb28300",
}


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    token: str
    ollama_api_key: str = ""
    model: str = DEFAULT_MODEL
    model_revision: str | None = None
    model_dir: str | None = None
    device: str = "auto"  # auto | cuda | cpu
    compute_type: str = ""  # "" = pick by device
    host: str = "127.0.0.1"
    port: int = 8765
    proofread_model: str = "deepseek-v4.1-flash"
    proofread_timeout: float = 4.0
    max_audio_seconds: float = 600.0
    idle_timeout: float = 30.0

    def resolved_compute_type(self, device: str) -> str:
        if self.compute_type:
            return self.compute_type
        return "int8_float16" if device == "cuda" else "int8"

    @property
    def model_name(self) -> str:
        """Short name for /health, e.g. 'kb-whisper-large'."""
        return self.model.rstrip("/").rsplit("/", 1)[-1]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        e = os.environ if env is None else env
        token = e.get("VISKA_REMOTE_TOKEN", "").strip()
        if len(token) < 16:
            raise ConfigError("VISKA_REMOTE_TOKEN must be set (at least 16 characters).")
        device = e.get("DEVICE", "auto").strip().lower() or "auto"
        if device not in ("auto", "cuda", "cpu"):
            raise ConfigError("DEVICE must be auto, cuda or cpu.")
        model = e.get("MODEL", "").strip() or DEFAULT_MODEL
        revision = e.get("MODEL_REVISION", "").strip() or DEFAULT_MODEL_REVISIONS.get(model)
        if Path(model).exists():
            revision = None
        try:
            port = int(e.get("PORT", "8765"))
            timeout = float(e.get("PROOFREAD_TIMEOUT", "4.0"))
        except ValueError as exc:
            raise ConfigError(f"Invalid numeric setting: {exc}") from exc
        return cls(
            token=token,
            ollama_api_key=e.get("OLLAMA_API_KEY", "").strip(),
            model=model,
            model_revision=revision,
            model_dir=e.get("MODEL_DIR", "").strip() or None,
            device=device,
            compute_type=e.get("COMPUTE_TYPE", "").strip(),
            host=e.get("HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=port,
            proofread_model=e.get("PROOFREAD_MODEL", "").strip() or "deepseek-v4.1-flash",
            proofread_timeout=timeout,
        )
