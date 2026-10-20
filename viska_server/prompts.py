"""Bundled, server-override, and client-override proofreading instructions."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .config import root_path

_TAG = re.compile(r"</?dictation>", re.IGNORECASE)


def prompt(language: str, client: str | None = None, allow_client: bool = True) -> tuple[str, str]:
    lang = language if language in ("sv", "en") else "en"
    data = json.loads((Path(__file__).parent / "vendor/prompts" / f"{lang}.json").read_text(encoding="utf-8"))
    source = "default"
    system = data["intuitive"]
    override = root_path(f"/etc/viska-server/prompts/{lang}.txt")
    if override.is_file() and override.read_text(encoding="utf-8").strip():
        system, source = override.read_text(encoding="utf-8").strip(), "server"
    if client and allow_client:
        system, source = client, "client"
    return f"{system}\n\n{data['frame']}", source


def wrap_dictation(text: str) -> str:
    return f"<dictation>\n{text}\n</dictation>"


def unwrap_dictation(text: str) -> str:
    return _TAG.sub("", text).strip()
