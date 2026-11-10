"""Exercise HTTP and WS session cleanup without a GPU or cloud account."""
from __future__ import annotations

import gc
import os
import threading
import tracemalloc

import numpy as np
from fastapi.testclient import TestClient
from test_core import TOKEN, FakeEngine, FakeProvider

from viska_server.app import create_app
from viska_server.config import Settings
from viska_server.scheduler import Scheduler


def test_soak(monkeypatch):
    n = int(os.environ.get("SOAK_N", "2000"))
    monkeypatch.setattr("viska_server.app.installed", lambda _key: True)
    monkeypatch.setattr("viska_server.scheduler.installed", lambda _key: True)
    config = Settings(token=TOKEN)
    schedule = Scheduler(config, factory=FakeEngine)
    monkeypatch.setattr("viska_server.app.decode_audio", lambda data, limit: np.zeros(160, dtype=np.float32))
    with TestClient(create_app(config, schedule, FakeProvider(), control_socket=False)) as client:
        headers = {"Authorization": f"Bearer {TOKEN}"}
        audio = np.zeros(160, dtype="<i2").tobytes()
        gc.collect()
        threads_before = threading.active_count()
        tracemalloc.start()
        before = tracemalloc.take_snapshot()
        for _ in range(n):
            with client.websocket_connect("/v1/dictate", headers=headers) as ws:
                ws.send_json({"type": "start", "lang": "sv"})
                assert ws.receive_json()["type"] == "ready"
                ws.send_bytes(audio)
                ws.send_json({"type": "end"})
                assert ws.receive_json()["type"] == "result"
        for _ in range(n):
            result = client.post("/v1/audio/transcriptions", headers=headers, files={"file": ("tiny.wav", audio, "audio/wav")})
            assert result.status_code == 200
        gc.collect()
        grown = sum(stat.size_diff for stat in tracemalloc.take_snapshot().compare_to(before, "filename"))
        tracemalloc.stop()
        assert grown < 20 * 1024 * 1024
        assert abs(threading.active_count() - threads_before) <= 2
