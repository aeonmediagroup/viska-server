"""Minimal vendored copy of Viska 0.6.0's proofreading prompt handling.

Source: viska/core/proofread/base.py (prompts, frame, <dictation> wrapping,
echo stripping). Used only when the ``viska`` package is not importable.
Prompts under prompts/ are byte-identical copies of Viska's.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

LEVELS = ("grammar", "intuitive")
PROMPTS_DIR = Path(__file__).parent / "prompts"
DICTATION_OPEN = "<dictation>"
DICTATION_CLOSE = "</dictation>"
_ECHOED_TAGS = re.compile(r"</?dictation>", re.IGNORECASE)


def _prompt_data(language: str) -> dict:
    lang = language if language in ("en", "sv") else "en"
    return json.loads((PROMPTS_DIR / f"{lang}.json").read_text(encoding="utf-8"))


def load_prompt(level: str, language: str) -> str:
    if level not in LEVELS:
        raise ValueError(f"unknown level: {level}")
    prompt = _prompt_data(language).get(level)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("bundled prompts are invalid")
    return prompt


def load_frame(language: str) -> str:
    frame = _prompt_data(language).get("frame")
    return frame if isinstance(frame, str) else ""


def wrap_dictation(text: str) -> str:
    return f"{DICTATION_OPEN}\n{text}\n{DICTATION_CLOSE}"


def unwrap_dictation(text: str) -> str:
    return _ECHOED_TAGS.sub("", text).strip()
