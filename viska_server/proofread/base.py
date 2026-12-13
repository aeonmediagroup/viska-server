"""Blocking HTTP provider interface; calls belong to the IO executor."""
from __future__ import annotations

import re

import httpx

from ..prompts import prompt, unwrap_dictation, wrap_dictation

# Three dots after a word (not after "/" as in a path) and before a space or the end.
_ELLIPSIS = re.compile(r"(?<=[\w\"”’)])[ \t]*(?:\.{3,}|…)(?=\s|$)")
# Three dots right after other punctuation add nothing: "Klart?..." is "Klart?".
_PUNCT_ELLIPSIS = re.compile(r"(?<=[.?!:;,])(?:\.{3,}|…)(?=\s|$)")


def tidy_ellipses(text: str) -> str:
    """Replace hesitation dots a model left in Intuitive output with real punctuation.

    The prompt forbids three dots, but small models still copy them from the
    recognizer. Before a capital letter or at the end they become a period; before a
    lowercase word the sentence simply continues. Synced in spirit from Viska Desktop.
    """

    def fix(match: re.Match[str]) -> str:
        rest = text[match.end():].lstrip()
        return "" if rest and not rest[0].isupper() else "."

    text = _PUNCT_ELLIPSIS.sub("", text)
    return _ELLIPSIS.sub(fix, text)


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
        if source == "default":  # only the bundled prompt; a server or client prompt is the owner's wording
            cleaned = tidy_ellipses(cleaned)
        return cleaned, source
