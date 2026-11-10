"""OpenAI-compatible chat completion provider."""
from __future__ import annotations

from .base import ProofreadFailed, Provider


class OpenAICompatibleProvider(Provider):
    def request(self, messages: list[dict[str, str]], timeout: float | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        response = self.client.post(f"{self.base_url}/v1/chat/completions", headers=headers, json={"model": self.model, "messages": messages, "temperature": 0}, timeout=timeout)
        if response.status_code >= 400:
            raise ProofreadFailed(f"HTTP {response.status_code}")
        return str(response.json()["choices"][0]["message"]["content"])
