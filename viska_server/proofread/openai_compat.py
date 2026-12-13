"""OpenAI-compatible chat completion provider, also used for OpenRouter."""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from .base import ProofreadFailed, Provider

log = logging.getLogger(__name__)

# OpenRouter's answer when no endpoint of the model satisfies the request's data policy.
_NO_ZDR_ENDPOINT = "no endpoints found matching your data policy"


def _is_openrouter(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


class OpenAICompatibleProvider(Provider):
    def __init__(self, model: str, timeout: float, key: str = "", base_url: str = "", openrouter_provider: str = "", openrouter: bool = False) -> None:
        super().__init__(model, timeout, key, base_url)
        self.openrouter = openrouter or _is_openrouter(self.base_url)
        self.openrouter_provider = openrouter_provider if self.openrouter else ""

    def probe(self) -> bool:
        return bool(self.key) if self.openrouter else True

    def body(self, messages: list[dict[str, str]]) -> dict[str, object]:
        body: dict[str, object] = {"model": self.model, "messages": messages, "temperature": 0}
        if self.openrouter:
            routing: dict[str, object] = {"zdr": True}  # only route to zero-data-retention endpoints
            if self.openrouter_provider:
                routing |= {"only": [self.openrouter_provider], "allow_fallbacks": False}
            body["provider"] = routing
        return body

    def url(self) -> str:
        # A base URL that already ends in /v1 (OpenRouter's documented one) must not get a second /v1.
        return f"{self.base_url}/chat/completions" if urlparse(self.base_url).path.endswith("/v1") else f"{self.base_url}/v1/chat/completions"

    def request(self, messages: list[dict[str, str]], timeout: float | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        response = self.client.post(self.url(), headers=headers, json=self.body(messages), timeout=timeout)
        if response.status_code >= 400:
            if self.openrouter and response.status_code in (400, 404) and _NO_ZDR_ENDPOINT in response.text.lower():
                # Neither the key nor any text is logged; the slug is configuration.
                where = f" at provider {self.openrouter_provider}" if self.openrouter_provider else ""
                log.warning("proofread_no_zdr_endpoint: OpenRouter has no zero-data-retention endpoint for this model%s; the raw transcript is used", where)
            raise ProofreadFailed(f"HTTP {response.status_code}")
        return str(response.json()["choices"][0]["message"]["content"])
