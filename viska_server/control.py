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

from . import __version__
from .config import RUN, root_path


class Control:
    def __init__(self, scheduler: Any):
        self.scheduler = scheduler
        self.sessions = 0
        self.draining = False
        self.started = time.monotonic()
        self.server: asyncio.AbstractServer | None = None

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
                free = self.scheduler.free_mb()
                process_vram = self.scheduler._nvml_process()
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                answer = {"version": __version__, "uptime": int(time.monotonic() - self.started), "sessions": self.sessions, "queue_depth": len(self.scheduler._waiting), "device": self.scheduler.settings.device, "vram": {"free_mb": free, "process_mb": process_vram}, "rss_mb": round(rss / (1024 if sys.platform == "linux" else 1048576)), "models": {k: {"state": v.state, "footprint": v.footprint, "last_use": v.last_use} for k, v in self.scheduler.models.items()}}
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
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()
