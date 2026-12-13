"""The vendored protocol, model list and prompts remain traceable."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from viska_server.catalog import catalog

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "viska_server/vendor"
DESKTOP = ROOT.parent / "desktop"


def test_vendor_hashes():
    source = json.loads((VENDOR / "SOURCE.json").read_text())
    for name, checksum in source["sha256"].items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == checksum, "run scripts/sync-shared.sh"
    assert (ROOT / "docs/HOST_PROTOCOL.md").read_bytes() == (VENDOR / "HOST_PROTOCOL.md").read_bytes()


def test_desktop_contract():
    if not (DESKTOP / "src/viska").is_dir():  # a sibling "desktop" folder without the sources does not count
        return
    for name in ("sv", "en"):
        assert (DESKTOP / f"src/viska/core/proofread/prompts/{name}.json").read_bytes() == (VENDOR / f"prompts/{name}.json").read_bytes(), "run scripts/sync-shared.sh"
    assert (DESKTOP / "src/viska/data/hallucinations.json").read_bytes() == (VENDOR / "hallucinations.json").read_bytes(), "run scripts/sync-shared.sh"
    assert (DESKTOP / "docs/HOST_PROTOCOL.md").read_bytes() == (VENDOR / "HOST_PROTOCOL.md").read_bytes(), "run scripts/sync-shared.sh"
    source = json.loads((DESKTOP / "src/viska/data/models.json").read_text())
    expected = {m["id"]: m for m in source["models"] if m.get("engine") == "fasterwhisper" and str(m.get("format", "")).startswith("ct2")}
    assert catalog() == expected, "run scripts/sync-shared.sh"
