"""Ogg Opus WebSocket compatibility checks."""
# ruff: noqa: SIM117
from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import replace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_core import TOKEN, FakeEngine, FakeProvider

from viska_server.app import create_app
from viska_server.scheduler import Scheduler

pytest_plugins = ["test_core"]

HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def opus_audio():
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg unavailable")
    command = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
               "sine=frequency=440:duration=2", "-ac", "1", "-ar", "16000",
               "-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "pipe:1"]
    output = subprocess.run(command, capture_output=True, check=False)
    if output.returncode:
        pytest.skip("ffmpeg libopus encoder unavailable")
    return output.stdout


def test_health_opus_availability(settings, installed_models, monkeypatch):
    import viska_server.app as module
    original = shutil.which
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)
        assert client.get("/health").json()["features"] == ["client_prompt", "progressive", "opus", "meetings", "diarize"]
        monkeypatch.setattr(module.shutil, "which", lambda name: None)
        assert client.get("/health").json()["features"] == ["client_prompt", "progressive", "meetings", "diarize"]
    monkeypatch.setattr(module.shutil, "which", original)


def test_opus_stream(settings, installed_models, opus_audio):
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
            ws.send_json({"type": "start", "codec": "opus", "lang": "sv"})
            assert ws.receive_json()["codec"] == "opus"
            for offset in range(0, len(opus_audio), 700):
                ws.send_bytes(opus_audio[offset:offset + 700])
            ws.send_json({"type": "end"})
            result = ws.receive_json()
            assert result["type"] == "result", result
            assert abs(int(result["raw"].split()[-1]) - 32000) <= 2000


def test_opus_progressive(settings, installed_models, opus_audio, monkeypatch):
    def fake_push(self, audio):
        self.unprocessed = np.concatenate((self.unprocessed, audio))
        segments = []
        while len(self.unprocessed) >= 16000:
            segment, self.unprocessed = self.unprocessed[:16000], self.unprocessed[16000:]
            segments.append((segment, False))
        return segments

    monkeypatch.setattr("viska_server.app.Segmenter.push", fake_push)
    config = replace(settings, server=settings.server | {"progressive": True})
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
            ws.send_json({"type": "start", "codec": "opus", "progressive": True})
            assert ws.receive_json()["progressive"] is True
            for offset in range(0, len(opus_audio), 700):
                ws.send_bytes(opus_audio[offset:offset + 700])
            ws.send_json({"type": "end"})
            messages = []
            while True:
                message = ws.receive_json()
                messages.append(message)
                if message["type"] in ("result", "error"):
                    break
            assert messages[-1]["type"] == "result", messages
            assert any(message["type"] == "partial" for message in messages)


def test_unsupported_codec(settings, installed_models, monkeypatch):
    import viska_server.app as module
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        for codec in ("unexpected", "opus"):
            if codec == "opus":
                monkeypatch.setattr(module.shutil, "which", lambda name: None)
            with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
                ws.send_json({"type": "start", "codec": codec})
                assert ws.receive_json() == {"type": "error", "code": "bad_request", "message": "unsupported codec"}


def test_opus_invalid_audio(settings, installed_models, opus_audio):
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
            ws.send_json({"type": "start", "codec": "opus"})
            ws.receive_json()
            ws.send_bytes(b"not an ogg stream" * 200)
            ws.send_json({"type": "end"})
            assert ws.receive_json() == {"type": "error", "code": "bad_request", "message": "invalid audio"}


def test_opus_compressed_limit(settings, installed_models, opus_audio):
    config = replace(settings, limits=settings.limits | {"max_audio_seconds": 1})
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
            ws.send_json({"type": "start", "codec": "opus"})
            ws.receive_json()
            ws.send_bytes(b"x" * 16001)
            assert ws.receive_json()["code"] == "too_long"


def test_opus_cleanup(settings, installed_models, opus_audio, monkeypatch):
    from viska_server.opusstream import OpusStreamDecoder
    closed = []
    original = OpusStreamDecoder.close

    def spy(self):
        closed.append(self)
        original(self)

    monkeypatch.setattr(OpusStreamDecoder, "close", spy)
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        for cancel in (True, False):
            with client.websocket_connect("/v1/dictate", headers=HEADERS) as ws:
                ws.send_json({"type": "start", "codec": "opus"})
                ws.receive_json()
                ws.send_bytes(opus_audio[:700])
                if cancel:
                    ws.send_json({"type": "cancel"})
        deadline = time.monotonic() + 2
        while len(closed) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(closed) == 2
        while any(decoder.process.returncode is None for decoder in closed) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert all(decoder.process.returncode is not None for decoder in closed)
