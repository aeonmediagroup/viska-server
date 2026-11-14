"""Transcript clean-up mirrored from Viska (viska/core/engines/base.py).

Non-speech annotations are stripped and known subtitle/outro hallucinations
are dropped when they form whole leading/trailing segments or a whole
first/last sentence of one.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

_NON_SPEECH = re.compile(
    r"""
    \[[^\]]*\]        # [MUSIC], [_BEG_], [BLANK_AUDIO]
    | \([^)]*\)       # (applause), (skratt)
    | <\|[^|>]*\|>    # <|nospeech|>, <|sv|> control tokens
    | [♪♫]+           # music notes
    """,
    re.VERBOSE,
)
_EDGE_PUNCTUATION = " \t\n.,!?…:;\"'«»”“-–—"
_HALLUCINATIONS = Path(__file__).parent / "vendor" / "hallucinations.json"


def strip_non_speech(text: str) -> str:
    cleaned = _NON_SPEECH.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip()


@lru_cache(maxsize=1)
def _patterns() -> tuple[re.Pattern[str], ...]:
    try:
        entries = json.loads(_HALLUCINATIONS.read_text(encoding="utf-8")).get("patterns", [])
    except (OSError, ValueError):
        return ()
    return tuple(re.compile(entry, re.IGNORECASE) for entry in entries)


def _is_hallucination(text: str) -> bool:
    stripped = strip_non_speech(text).strip(_EDGE_PUNCTUATION)
    return bool(stripped) and any(p.fullmatch(stripped) for p in _patterns())


def _is_junk(text: str) -> bool:
    return not strip_non_speech(text).strip(_EDGE_PUNCTUATION) or _is_hallucination(text)


_SENTENCE_BREAK = re.compile(r"(?<=[.!?…])\s+")


def _strip_edge_sentences(text: str, *, leading: bool) -> str:
    parts = _SENTENCE_BREAK.split(text.strip())
    if len(parts) < 2:
        return text
    index = 0 if leading else -1
    changed = False
    while len(parts) > 1 and _is_hallucination(parts[index]):
        parts.pop(index)
        changed = True
    return " ".join(parts) if changed else text


def join_segments(texts: list[str]) -> str:
    """Drop edge hallucinations, join, and strip non-speech (like Viska)."""
    start, end = 0, len(texts)
    while start < end and _is_junk(texts[start]):
        start += 1
    while end > start and _is_junk(texts[end - 1]):
        end -= 1
    kept = list(texts[start:end])
    if kept:
        kept[0] = _strip_edge_sentences(kept[0], leading=True)
        kept[-1] = _strip_edge_sentences(kept[-1], leading=False)
    return strip_non_speech(" ".join(kept))
