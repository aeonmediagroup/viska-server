"""Blocking HTTP provider interface; calls belong to the IO executor."""
from __future__ import annotations

import httpx

from ..prompts import prompt, unwrap_dictation, wrap_dictation


class ProofreadFailed(Exception):
    pass


class ProofreadTimeout(ProofreadFailed):
    pass


class Provider:
    def __init__(self, model: str, timeout: float, key: str = "", base_url: str = "") -> None:
        self.model = model
        self.key = key
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 3)))

    def close(self) -> None:
        self.client.close()

    def probe(self) -> bool:
        return True

    def request(self, messages: list[dict[str, str]], timeout: float | None = None) -> str:
        raise NotImplementedError

    def proofread(self, text: str, language: str, client_prompt: str | None = None, allow_client: bool = True, timeout: float | None = None) -> tuple[str, str]:
        system, source = prompt(language, client_prompt, allow_client)
        messages = [{"role": "system", "content": system}, {"role": "user", "content": wrap_dictation(text)}]
        try:
            cleaned = unwrap_dictation(self.request(messages, timeout))
        except httpx.TimeoutException as exc:
            raise ProofreadTimeout() from exc
        except httpx.HTTPError as exc:
            raise ProofreadFailed(type(exc).__name__) from exc
        if not cleaned:
            raise ProofreadFailed("empty output")
        return cleaned, source
