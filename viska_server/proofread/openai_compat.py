"""OpenAI-compatible chat completion provider."""
from __future__ import annotations

from urllib.parse import urlparse

from .base import ProofreadFailed, Provider


def _is_openrouter(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


class OpenAICompatibleProvider(Provider):
    def request(self, messages: list[dict[str, str]], timeout: float | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        body: dict[str, object] = {"model": self.model, "messages": messages, "temperature": 0}
        if _is_openrouter(self.base_url):
            body["provider"] = {"zdr": True}  # only route to zero-data-retention providers
        response = self.client.post(f"{self.base_url}/v1/chat/completions", headers=headers, json=body, timeout=timeout)
        if response.status_code >= 400:
            raise ProofreadFailed(f"HTTP {response.status_code}")
        return str(response.json()["choices"][0]["message"]["content"])
