"""Ollama Cloud and local Ollama chat provider."""
from __future__ import annotations

from ..config import OLLAMA_CLOUD_MODEL, OLLAMA_LOCAL_MODEL
from .base import ProofreadFailed, Provider


class OllamaProvider(Provider):
    def __init__(self, cloud: bool, model: str, timeout: float, key: str = "", base_url: str = "") -> None:
        self.cloud = cloud
        super().__init__(model or (OLLAMA_CLOUD_MODEL if cloud else OLLAMA_LOCAL_MODEL), timeout, key, base_url or ("https://ollama.com" if cloud else "http://127.0.0.1:11434"))

    def probe(self) -> bool:
        if self.cloud:
            return bool(self.key)
        try:
            return self.client.get(f"{self.base_url}/api/version").status_code == 200
        except Exception:  # noqa: BLE001 - optional local service
            return False

    def request(self, messages: list[dict[str, str]], timeout: float | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.cloud else {}
        response = self.client.post(f"{self.base_url}/api/chat", headers=headers, json={"model": self.model, "messages": messages, "stream": False, "think": False, "options": {"temperature": 0}}, timeout=timeout)
        if response.status_code >= 400:
            raise ProofreadFailed(f"HTTP {response.status_code}")
        return str(response.json().get("message", {}).get("content", ""))
