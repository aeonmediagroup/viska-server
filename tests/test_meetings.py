"""Meeting API exercises fake ASR/diarization; never fetch model files."""
import io
import time
import wave
from dataclasses import replace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from viska_server.app import create_app
from viska_server.config import ConfigError, Settings
from viska_server.diarize import Turn, assign_speakers, merge_consecutive, to_srt, to_text, to_vtt

TOKEN = "z" * 40
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeScheduler:
    def __init__(self):
        self.calls = 0

    async def warm_home(self):
        pass

    async def reap(self):
        pass

    async def transcribe_segments(self, _model, audio, _language, _session):
        self.calls += 1
        return [(0.1, min(0.5, len(audio) / 16000), "Hello")]

    def close(self):
        pass


class FakeProvider:
    def probe(self):
        return False

    def close(self):
        pass


def wav():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setframerate(16000)
        stream.setsampwidth(2)
        stream.setnchannels(1)
        stream.writeframes(np.zeros(16000, dtype="<i2").tobytes())
    return output.getvalue()


def poll(client, identifier):
    for _ in range(100):
        result = client.get(f"/v1/meetings/{identifier}", headers=HEADERS).json()
        if result["status"] in ("done", "error", "cancelled"):
            return result
        time.sleep(.02)
    pytest.fail("meeting did not complete")


def test_speaker_assignment_and_formats():
    turns = [Turn(0, 1, 1), Turn(1, 3, 2)]
    segments = assign_speakers([(0, 1.5, "first"), (2, 2.4, "second"), (4, 5, "last")], turns)
    assert [segment[2] for segment in segments] == [1, 2, 2]
    assert merge_consecutive(segments) == [(0, 1.5, 1, "first"), (2, 5, 2, "second last")]
    assert assign_speakers([(0, 1, "none")], [])[0][2] == 1
    assert to_text(segments, "Talare").startswith("[00:00:00] Talare 1: first")
    assert "00:00:00,000 --> 00:00:01,500\nTalare 1: first" in to_srt(segments, "Talare")
    assert to_vtt(segments, "Talare").startswith("WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nTalare 1: first")


def test_lifecycle_auth_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    monkeypatch.setattr("viska_server.app.installed", lambda _: True)
    monkeypatch.setattr("viska_server.app.run_diarize", lambda *_args, **_kwargs: [Turn(0, 1, 1)])
    settings = Settings(token=TOKEN)
    scheduler = FakeScheduler()
    with TestClient(create_app(settings, scheduler, FakeProvider(), control_socket=False)) as client:
        assert client.get("/health").json()["features"][-2:] == ["meetings", "diarize"]
        assert client.post("/v1/meetings", content=wav()).status_code == 401
        assert client.get("/v1/meetings/x").status_code == 401
        assert client.delete("/v1/meetings/x").status_code == 401
        for fields in ({"num_speakers": "11"}, {"diarize": "invalid"}, {"language": "!!"}):
            assert client.post("/v1/meetings", headers=HEADERS, params=fields, content=wav()).status_code == 400
        response = client.post("/v1/meetings", headers=HEADERS, params={"language": "en"}, content=wav())
        assert response.status_code == 202
        identifier = response.json()["id"]
        result = poll(client, identifier)
        assert result["status"] == "done", result
        assert result["result"]["segments"][0]["speaker"] == 1
        assert result["result"]["text"].startswith("[00:00:00] Speaker 1:")
        assert scheduler.calls == 1
        assert not list((tmp_path / "var/lib/viska-server/meetings").iterdir())
        assert client.delete(f"/v1/meetings/{identifier}", headers=HEADERS).status_code == 204
        assert client.get(f"/v1/meetings/{identifier}", headers=HEADERS).status_code == 404


def test_cancel_and_failure_cleanup(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    monkeypatch.setattr("viska_server.app.installed", lambda _: True)
    started = threading.Event()
    release = threading.Event()

    def blocked(*_args, **_kwargs):
        started.set()
        release.wait(3)
        return [Turn(0, 1, 1)]

    monkeypatch.setattr("viska_server.app.run_diarize", blocked)
    settings = Settings(token=TOKEN, meetings=Settings().meetings | {"max_jobs": 1, "max_upload_mb": 1})
    with TestClient(create_app(settings, FakeScheduler(), FakeProvider(), control_socket=False)) as client:
        response = client.post("/v1/meetings", headers=HEADERS, content=wav())
        identifier = response.json()["id"]
        assert started.wait(3)
        assert client.post("/v1/meetings", headers=HEADERS, content=wav()).status_code == 429
        release.set()
        assert client.delete(f"/v1/meetings/{identifier}", headers=HEADERS).status_code == 204
        assert not list((tmp_path / "var/lib/viska-server/meetings").iterdir())
        invalid = client.post("/v1/meetings", headers=HEADERS, content=b"invalid")
        assert poll(client, invalid.json()["id"])["status"] == "error"
        assert not list((tmp_path / "var/lib/viska-server/meetings").iterdir())
        assert client.post("/v1/meetings", headers=HEADERS,
                           content=b"x" * 1048577).status_code == 413


def test_config_meetings(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    secrets = tmp_path / "etc/viska-server/secrets.env"
    secrets.parent.mkdir(parents=True)
    secrets.write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    config = secrets.with_name("config.toml")
    config.write_text("schema = 1\n")
    assert Settings.load().meetings == Settings().meetings
    for invalid in ("max_jobs = 0", 'enabled = "yes"', "max_seconds = -1"):
        config.write_text(f"schema = 1\n[meetings]\n{invalid}\n")
        with pytest.raises(ConfigError):
            Settings.load()
    settings = replace(Settings(token=TOKEN), meetings=Settings().meetings | {"enabled": False})
    with TestClient(create_app(settings, FakeScheduler(), FakeProvider(), control_socket=False)) as client:
        assert "meetings" not in client.get("/health").json()["features"]
        assert client.post("/v1/meetings", headers=HEADERS, content=wav()).status_code == 503


@pytest.mark.skipif(not __import__("pathlib").Path("/path/to/builds/diarize-eval/models/installed/pyannote-segmentation-3.0.onnx").exists(), reason="real models not installed")
def test_real_diarization_smoke():
    from pathlib import Path

    from viska_server.diarize import diarize

    assert diarize(np.zeros(16000, dtype=np.float32), None, threads=2,
                   models_dir=Path("/path/to/builds/diarize-eval/models/installed")) == []
