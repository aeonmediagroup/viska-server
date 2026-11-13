"""Incremental Ogg Opus decoding for WebSocket dictation."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable


class OpusStreamDecoder:
    def __init__(self, process: asyncio.subprocess.Process, callback: Callable[[bytes], Awaitable[bool]]):
        self.process = process
        self.callback = callback
        self.accepted = True
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls, callback: Callable[[bytes], Awaitable[bool]]) -> OpusStreamDecoder:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", "-probesize", "32", "-analyzeduration", "0",
            "-fflags", "nobuffer", "-f", "ogg", "-i", "pipe:0", "-f", "s16le",
            "-ac", "1", "-ar", "16000", "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return cls(process, callback)

    async def _read(self) -> None:
        assert self.process.stdout is not None
        pending = b""
        while chunk := await self.process.stdout.read(6400):
            data = pending + chunk
            even = len(data) & ~1
            pending = data[even:]
            if even and not await self.callback(data[:even]):
                self.accepted = False
                self.close()
                return

    async def write(self, data: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(data)
        await self.process.stdin.drain()

    async def finish(self, timeout: float) -> bool:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            await asyncio.wait_for(asyncio.gather(self.reader, self.process.wait()), timeout)
        except asyncio.TimeoutError:
            self.close()
            return False
        return self.accepted and self.process.returncode == 0

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
