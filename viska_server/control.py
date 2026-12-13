"""Local JSON-line administrative control with Linux peer credentials."""
from __future__ import annotations

import asyncio
import json
import os
import resource
import socket
import struct
import sys
import time
from typing import Any

import numpy as np

from . import __version__
from .asr import SAMPLE_RATE, resolve_device
from .catalog import catalog, installed
from .config import RUN, Settings, proofread_model, root_path, uses_openrouter
from .scheduler import NotReady


class Control:
    def __init__(self, scheduler: Any, stats: Any = None, proof_status: Any = None):
        self.scheduler = scheduler
        self.stats = stats
        self.proof_status = proof_status
        self.sessions = 0
        self.draining = False
        self.started = time.monotonic()
        self.server: asyncio.AbstractServer | None = None

    def status(self) -> dict[str, Any]:
        settings: Settings = self.scheduler.settings
        now = time.monotonic()
        profile = root_path("/etc/viska-server/install.env")
        try:
            rocm = "ACCEL=rocm" in profile.read_text().splitlines()
        except OSError:
            rocm = False
        device = resolve_device(settings.device)
        if device == "cuda" and (settings.device == "rocm" or rocm):
            device = "rocm"
        compute = "int8" if device == "cpu" else "int8_float16"
        if settings.compute_type != "auto":
            compute = settings.compute_type
        for resident in self.scheduler.models.values():
            if resident.state == "gpu" and resident.engine is not None:
                compute = getattr(resident.engine, "compute_type", compute)
                break
        known = catalog()
        ids = set(settings.languages.values()) | {settings.memory["home_model"]} | set(self.scheduler.models)
        ids |= {model_id for model_id in known if installed(model_id)}
        models = {}
        for model_id in sorted(ids - {""}):
            resident = self.scheduler.models.get(model_id)
            present = model_id in known and installed(model_id)
            state = {"cpu_parked": "ram", "unloaded": "disk"}.get(resident.state, resident.state) if resident else "disk"
            models[model_id] = {
                "state": state if present else "missing",
                "vram_mb": resident.measured_vram_mb if resident and resident.state == "gpu" else None,
                "leases": resident.leases if resident else 0,
                "idle_seconds": max(0, int(now - resident.last_use)) if resident and resident.last_use else None,
                "home": model_id == settings.memory["home_model"],
            }
        languages = {lang: {"model": settings.model_for(lang), "installed": installed(settings.model_for(lang)) if settings.model_for(lang) else False} for lang in settings.languages}
        languages["auto"] = {"model": settings.model_for(None), "installed": installed(settings.model_for(None)) if settings.model_for(None) else False}
        languages["other"] = dict(languages["auto"])
        proof = self.proof_status() if self.proof_status else {"available": False, "reason": "unreachable"}
        proof.update({"provider": settings.proofread["provider"], "model": proofread_model(settings.proofread), "timeout_seconds": settings.proofread["timeout_seconds"], "max_timeout_seconds": settings.proofread["max_timeout_seconds"]})
        if uses_openrouter(settings.proofread):
            proof["openrouter_provider"] = settings.proofread["openrouter_provider"]
        updates: dict[str, Any] = {"mode": settings.updates["mode"], "last_check": None, "result": None}
        try:
            state = json.loads(root_path("/var/lib/viska-server/updater-status.json").read_text())
            updates["last_check"] = state.get("last_check")
            updates["result"] = state.get("result")
        except (OSError, ValueError, TypeError):
            pass
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return {"version": __version__, "uptime": int(now - self.started), "sessions": self.sessions,
                "sessions_total": self.stats.sessions_total if self.stats else 0,
                "queue_depth": len(self.scheduler._waiting), "device": device, "compute_type": compute,
                "vram": {"total_mb": self.scheduler.total_mb(), "free_mb": self.scheduler.free_mb(), "process_mb": self.scheduler._nvml_process()},
                "gpu_budget_mb": settings.memory["gpu_budget_mb"], "reserve_mb": settings.memory["reserve_mb"],
                "rss_mb": round(rss / (1024 if sys.platform == "linux" else 1048576)), "models": models,
                "languages": languages, "proofread": proof,
                "limits": {"max_audio_seconds": settings.max_audio_seconds, "idle_timeout_seconds": settings.idle_timeout, "progressive": settings.server["progressive"]},
                "errors_total": self.stats.errors_total if self.stats else 0,
                "recent_errors": list(self.stats.recent_errors) if self.stats else [], "updates": updates}

    async def selftest(self) -> dict[str, Any]:
        settings: Settings = self.scheduler.settings
        home = settings.memory["home_model"]
        model_id = home or settings.model_for(None)
        language = next((lang for lang, mid in settings.languages.items() if lang != "auto" and mid == model_id), None)
        if not model_id:
            raise NotReady("model_not_installed")
        audio = (np.sin(2 * np.pi * 440 * np.arange(2 * SAMPLE_RATE) / SAMPLE_RATE) * 0.01).astype(np.float32)
        queued = time.monotonic()
        async with self.scheduler.infer(model_id) as engine:
            loaded = time.monotonic()
            after_load = self.scheduler._nvml_process()
            self.scheduler.job_audio_seconds = 2.0
            try:
                await self.scheduler._call(engine.transcribe, audio, language, "", False)
            finally:
                self.scheduler.job_audio_seconds = 0
            inferred = time.monotonic()
            status = self.status()
            return {"ok": True, "model": model_id, "device": status["device"],
                    "compute_type": getattr(engine, "compute_type", status["compute_type"]),
                    "load_seconds": round(loaded - queued, 3), "inference_seconds": round(inferred - loaded, 3),
                    "vram_after_load_mb": after_load}

    async def start(self) -> None:
        path = root_path(RUN) / "control.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(self._handle, path=str(path))
        path.chmod(0o660)

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        (root_path(RUN) / "control.sock").unlink(missing_ok=True)

    def authorized(self, sock: socket.socket) -> bool:
        if sys.platform != "linux":
            return True
        _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid in (0, os.getuid())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sock = writer.get_extra_info("socket")
            if sock is None or not self.authorized(sock):
                return
            line = await asyncio.wait_for(reader.readline(), 5)
            req = json.loads(line)
            cmd = req.get("cmd")
            if cmd == "status":
                answer = self.status()
            elif cmd == "selftest":
                if self.draining or self.sessions >= self.scheduler.settings.server["max_sessions"]:
                    answer = {"ok": False, "error": "busy", "error_class": "NotReady"}
                    if self.stats:
                        self.stats.record_error("not_ready")
                else:
                    self.sessions += 1
                    if self.stats:
                        self.stats.sessions_total += 1
                    try:
                        answer = await self.selftest()
                    except Exception as exc:  # noqa: BLE001 - diagnostic control boundary
                        root_cause = exc.__cause__ or exc
                        answer = {"ok": False, "error": str(root_cause)[:160], "error_class": type(root_cause).__name__}
                        if self.stats:
                            self.stats.record_error("selftest_failed")
                    finally:
                        self.sessions -= 1
            elif cmd == "resume":
                self.draining = False
                answer = {"ok": True}
            elif cmd == "drain":
                self.draining = True
                deadline = time.monotonic() + max(0, min(int(req.get("timeout", 600)), 600))
                while (self.sessions or self.scheduler._waiting or self.scheduler._active) and time.monotonic() < deadline:
                    await asyncio.sleep(0.1)
                answer = {"ok": not (self.sessions or self.scheduler._waiting or self.scheduler._active)}
                if not answer["ok"]:
                    answer["active"] = self.sessions
            else:
                answer = {"ok": False, "error": "unknown command"}
            writer.write((json.dumps(answer) + "\n").encode())
            await writer.drain()
        except (ValueError, OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()


async def request(command: dict[str, Any]) -> dict[str, Any]:
    reader, writer = await asyncio.open_unix_connection(str(root_path(RUN) / "control.sock"))
    try:
        writer.write((json.dumps(command) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        if not line:
            raise ConnectionError("service closed control connection")
        return json.loads(line)
    finally:
        writer.close()
        await writer.wait_closed()
