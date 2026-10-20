"""Intuitive proofreading through Ollama Cloud, mirroring Viska's provider.

Prompt frame, <dictation> wrapping and output clean-up come from Viska's own
code when it is importable (deployed next to /opt/viska/venv); otherwise from
the vendored copy in vendor/viska_proofread. Wire format matches Viska's
OllamaCloudProofreader: POST https://ollama.com/api/chat, Bearer key,
think=false, temperature 0 (non-streaming here, since we return one result).
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Protocol

import httpx

log = logging.getLogger("viska_remote.proofread")

OLLAMA_CLOUD_URL = "https://ollama.com/api/chat"


def _load_prompt_impl():
    try:
        # Package __init__ pulls in provider modules (httpx only); it must not
        # drag in Qt. The controller (Qt) is a separate module we never import.
        from viska.core.proofread import base

        if any(name.startswith(("PySide6", "PyQt")) for name in sys.modules):
            raise ImportError("Qt got imported")
        return base, "viska"
    except Exception:  # noqa: BLE001 - ImportError or anything odd in a foreign install
        from .vendor import viska_proofread as vendored

        return vendored, "vendored"


_impl, PROMPT_SOURCE = _load_prompt_impl()


class ProofreadTimeout(Exception):
    pass


class ProofreadFailed(Exception):
    pass


class Proofreader(Protocol):
    available: bool

    async def proofread(self, text: str, language: str, timeout: float) -> str: ...


def build_messages(text: str, language: str, level: str = "intuitive") -> list[dict[str, str]]:
    """Exactly Viska's assembly: level prompt + frame, dictation wrapped in tags."""
    system = _impl.load_prompt(level, language)
    frame = _impl.load_frame(language)
    if frame:
        system = f"{system}\n\n{frame}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": _impl.wrap_dictation(text)},
    ]


class OllamaCloudProofreader:
    def __init__(self, api_key: str, model: str = "deepseek-v4.1-flash",
                 url: str = OLLAMA_CLOUD_URL,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._key = api_key
        self._model = model
        self._url = url
        self._client = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(10.0, connect=3.0)
        )

    @property
    def available(self) -> bool:
        return bool(self._key)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(self, text: str, language: str, timeout: float) -> str:
        body = {
            "model": self._model,
            "messages": build_messages(text, language),
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
        }
        response = await self._client.post(
            self._url,
            json=body,
            headers={"Authorization": f"Bearer {self._key}"},
            timeout=httpx.Timeout(timeout, connect=min(timeout, 3.0)),
        )
        if response.status_code >= 400:
            # Status only: response bodies could echo the dictated text.
            raise ProofreadFailed(f"HTTP {response.status_code}")
        data = response.json()
        if data.get("error"):
            raise ProofreadFailed("upstream error")
        content = (data.get("message") or {}).get("content", "")
        cleaned = _impl.unwrap_dictation(str(content).strip())
        if not cleaned:
            raise ProofreadFailed("empty response")
        return cleaned

    async def proofread(self, text: str, language: str, timeout: float) -> str:
        """Return proofread text; raises ProofreadTimeout / ProofreadFailed."""
        if not self.available:
            raise ProofreadFailed("no api key")
        try:
            return await asyncio.wait_for(self._request(text, language, timeout), timeout)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise ProofreadTimeout() from exc
        except ProofreadFailed:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ProofreadFailed(type(exc).__name__) from exc
