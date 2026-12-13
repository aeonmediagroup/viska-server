"""Proofreading provider factory."""
from ..config import OPENROUTER_BASE_URL, OPENROUTER_MODEL, Settings
from .base import ProofreadFailed, ProofreadTimeout, Provider
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatibleProvider


def build(settings: Settings) -> Provider:
    p = settings.proofread
    if p["provider"] == "openrouter":
        # OPENROUTER_API_KEY first; the generic OpenAI-compatible key is the fallback.
        key = settings.openrouter_api_key or settings.openai_api_key
        return OpenAICompatibleProvider(p["model"] or OPENROUTER_MODEL, p["timeout_seconds"], key, p["base_url"] or OPENROUTER_BASE_URL, p["openrouter_provider"], openrouter=True)
    if p["provider"] == "openai_compatible":
        return OpenAICompatibleProvider(p["model"], p["timeout_seconds"], settings.openai_api_key, p["base_url"], p["openrouter_provider"])
    return OllamaProvider(p["provider"] == "ollama_cloud", p["model"], p["timeout_seconds"], settings.ollama_api_key, p["base_url"])


__all__ = ["ProofreadFailed", "ProofreadTimeout", "Provider", "build"]
