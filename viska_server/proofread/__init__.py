"""Proofreading provider factory."""
from ..config import Settings
from .base import ProofreadFailed, ProofreadTimeout, Provider
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatibleProvider


def build(settings: Settings) -> Provider:
    p = settings.proofread
    if p["provider"] == "openai_compatible":
        return OpenAICompatibleProvider(p["model"], p["timeout_seconds"], settings.openai_api_key, p["base_url"])
    return OllamaProvider(p["provider"] == "ollama_cloud", p["model"], p["timeout_seconds"], settings.ollama_api_key, p["base_url"])


__all__ = ["ProofreadFailed", "ProofreadTimeout", "Provider", "build"]
