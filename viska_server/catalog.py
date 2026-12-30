"""Bundled CT2 model catalog and verified atomic installation."""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .config import STATE, root_path

CATALOG_PATH = Path(__file__).parent / "vendor/models.json"


def catalog() -> dict[str, dict[str, Any]]:
    return {m["id"]: m for m in json.loads(CATALOG_PATH.read_text(encoding="utf-8"))["models"]}


def model_path(model_id: str) -> Path:
    if model_id not in catalog():
        raise ValueError("unknown model id")
    return root_path(STATE) / "models" / model_id


def installed(model_id: str) -> bool:
    spec = catalog()[model_id]
    directory = model_path(model_id)
    return all((directory / f["name"]).is_file() and (directory / f["name"]).stat().st_size == f["size_bytes"] for f in spec["files"])


def verify(model_id: str) -> bool:
    spec = catalog()[model_id]
    if not installed(model_id):
        return False
    return all(hashlib.sha256((model_path(model_id) / f["name"]).read_bytes()).hexdigest() == f["sha256"] for f in spec["files"])


def install(model_id: str) -> Path:
    spec = catalog().get(model_id)
    if spec is None:
        raise ValueError(f"Unknown model ID {model_id!r}. Run viska-server models list.")
    target = model_path(model_id)
    if verify(model_id):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{model_id}-", dir=target.parent))
    try:
        with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(120, connect=15)) as client:
            for item in spec["files"]:
                name = item["name"]
                if Path(name).name != name:
                    raise ValueError("unsafe catalog filename")
                digest = hashlib.sha256()
                size = 0
                with client.stream("GET", item["url"]) as response:
                    response.raise_for_status()
                    with (temporary / name).open("wb") as output:
                        for chunk in response.iter_bytes(1024 * 1024):
                            size += len(chunk)
                            if size > item["size_bytes"]:
                                raise ValueError("model file exceeds catalog size")
                            digest.update(chunk)
                            output.write(chunk)
                if size != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                    raise ValueError("model file size or sha256 mismatch")
        if os.geteuid() == 0:
            uid = pwd.getpwnam("viska-server").pw_uid
            gid = pwd.getpwnam("viska-server").pw_gid
            os.chown(temporary, uid, gid)
            for file in temporary.iterdir():
                os.chown(file, uid, gid)
        if target.exists():
            old = target.with_name(f".{model_id}-old")
            if old.exists():
                shutil.rmtree(old)
            target.rename(old)
            try:
                temporary.rename(target)
            except BaseException:
                old.rename(target)
                raise
            shutil.rmtree(old)
        else:
            temporary.rename(target)
        return target
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
