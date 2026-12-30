"""No GPU or external provider is needed for core contract checks."""
from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from viska_server import __version__
from viska_server.app import create_app
from viska_server.config import ConfigError, Settings
from viska_server.control import Control, request
from viska_server.progressive import Segmenter
from viska_server.prompts import prompt, wrap_dictation
from viska_server.scheduler import NotReady, Scheduler
from viska_server.sdnotify import notify

TOKEN = "a" * 40


class FakeEngine:
    def __init__(self, path: str, device: str, compute: str, index: int):
        self.loaded = True
        self.calls = 0

    def transcribe(self, audio, lang, initial_prompt=""):
        self.calls += 1
        return f"words {len(audio)}"

    def park(self):
        self.loaded = False

    def restore(self):
        self.loaded = True

    def unload(self):
        self.loaded = False


class FakeProvider:
    def __init__(self):
        self.calls = []

    def probe(self):
        return True

    def proofread(self, text, language, client_prompt, allow_client, timeout=None):
        self.calls.append((text, language, client_prompt))
        return "Corrected", "client" if client_prompt else "default"

    def close(self):
        pass


@pytest.fixture
def installed_models(monkeypatch):
    monkeypatch.setattr("viska_server.app.installed", lambda _key: True)
    monkeypatch.setattr("viska_server.scheduler.installed", lambda _key: True)


@pytest.fixture
def settings():
    return Settings(token=TOKEN, languages={"sv": "kb-whisper-medium-ct2", "en": "whisper-medium-en-ct2", "auto": ""})


@pytest.fixture
def client(settings, installed_models):
    scheduler = Scheduler(settings, factory=FakeEngine)
    provider = FakeProvider()
    with TestClient(create_app(settings, scheduler, provider, control_socket=False)) as http:
        http.fake = provider
        yield http


def test_health_and_auth(client):
    data = client.get("/health").json()
    assert (data["product"], data["version"], data["ready"]) == ("viska-server", __version__, True)
    assert data["max_audio_seconds"] == 600
    assert data["max_prompt_chars"] == 16000
    assert client.get("/v1/models").status_code == 401
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    for _ in range(11):
        client.get("/v1/models", headers={"Authorization": "Bearer invalid"})
    assert client.get("/v1/models", headers={"Authorization": "Bearer invalid"}).status_code == 429


def test_ws_messages(client):
    with client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        ws.send_json({"type": "start", "lang": "sv", "proofread": "intuitive", "prompt": "custom"})
        assert ws.receive_json() == {"type": "ready", "progressive": False, "max_audio_seconds": 600, "codec": "pcm16"}
        ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
        ws.send_json({"type": "end"})
        result = ws.receive_json()
        assert result["text"] == "Corrected" and result["prompt_source"] == "client"
    for first in ({"type": "end"}, {"type": "start", "lang": "invalid@@"}):
        with client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json(first)
            assert ws.receive_json()["code"] == "bad_request"


def test_prompts_frame(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    assert prompt("sv", "custom")[1] == "client"
    assert "<dictation>" in prompt("sv", "custom")[0]
    assert wrap_dictation("hi").startswith("<dictation>")
    path = tmp_path / "etc/viska-server/prompts/sv.txt"
    path.parent.mkdir(parents=True)
    path.write_text("own")
    assert prompt("sv", "custom", False)[1] == "server"


def test_config_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    path = tmp_path / "etc/viska-server"
    path.mkdir(parents=True)
    (path / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    (path / "config.toml").write_text("schema = 1\n[server]\nport = 8765\n")
    assert Settings.load().token == TOKEN
    assert Settings.load().memory["keep_home_on_gpu"] is True
    (path / "config.toml").write_text('schema = 1\n[memory]\nkeep_home_on_gpu = "false"\n')
    with pytest.raises(ConfigError, match="memory.keep_home_on_gpu"):
        Settings.load()
    (path / "config.toml").write_text("schema = 1\n[server]\nport = -1\n")
    with pytest.raises(ConfigError):
        Settings.load()


@pytest.mark.asyncio
async def test_scheduler_park_restore(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"keep_home_on_gpu": False})
    schedule = Scheduler(config, factory=FakeEngine)
    home = settings.model_for("sv")
    away = settings.model_for("en")
    try:
        async with schedule.infer(home) as engine:
            assert engine.loaded
        await schedule.ensure(away)
        assert schedule.models[home].state == "cpu_parked"
        await schedule.ensure(home)
        assert schedule.models[home].state == "gpu"
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_control(monkeypatch, settings):
    from tempfile import mkdtemp
    path = Path(mkdtemp(prefix="vs-", dir="/tmp"))  # short AF_UNIX path on macOS and Linux
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(path))
    schedule = Scheduler(settings, factory=FakeEngine)
    socket = Control(schedule)
    await socket.start()
    try:
        assert (await request({"cmd": "status"}))["version"] == __version__
        assert (await request({"cmd": "drain", "timeout": 0}))["ok"]
        assert socket.draining
        assert (await request({"cmd": "resume"}))["ok"]
    finally:
        await socket.stop()
        schedule.close()


def test_status_text_and_json_with_fake_scheduler(settings, installed_models, monkeypatch, capsys):
    import json
    from unittest.mock import patch

    from viska_server.cli import main

    scheduler = Scheduler(settings, factory=FakeEngine, free_mb=lambda: 2048)
    control = Control(scheduler)
    control.stats = __import__("viska_server.stats", fromlist=["Stats"]).Stats()
    control.stats.sessions_total = 3
    control.stats.record_error("bad_request")
    control.sessions = 1
    control.proof_status = lambda: {"available": False, "reason": "no_api_key"}
    monkeypatch.setattr(scheduler, "total_mb", lambda: 4096)
    monkeypatch.setattr(scheduler, "_nvml_process", lambda: 128)
    async def fake_request(_request):
        return control.status()

    with patch("viska_server.cli.request", side_effect=fake_request):
        assert main(["status"]) == 0
        text = capsys.readouterr().out
        assert all(title in text for title in ("Runtime", "Models", "GPU memory", "Languages", "Proofreading", "Limits", "Recent errors", "Updates"))
        assert "1 active / 3 total" in text and "(home)" in text and "sudo viska-server keys set ollama" in text
        assert main(["status", "--json"]) == 0
        data = json.loads(capsys.readouterr().out)
        expected = control.status()
        for volatile in ("rss_mb", "uptime"):  # peak RSS and uptime may move between the two calls
            data.pop(volatile)
            expected.pop(volatile)
        assert data == expected
        assert data["languages"]["auto"]["model"] == settings.model_for(None)
        assert data["languages"]["other"] == data["languages"]["auto"]
        assert data["recent_errors"][0]["code"] == "bad_request"
        assert data["recent_errors"][0]["time"].endswith("+00:00")
        assert data["vram"]["total_mb"] == 4096
    scheduler.close()


@pytest.mark.asyncio
async def test_selftest_uses_scheduler_lease(settings, installed_models, monkeypatch):
    class SelftestEngine(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt="", vad_filter=True):
            assert len(audio) == 32000 and not vad_filter
            assert audio.std() > 0.001
            return super().transcribe(audio, lang, initial_prompt)

    scheduler = Scheduler(settings, factory=SelftestEngine)
    control = Control(scheduler)
    monkeypatch.setattr(scheduler, "_nvml_process", lambda: 44)
    try:
        result = await control.selftest()
        assert result["ok"] and result["model"] == settings.memory["home_model"]
        assert result["vram_after_load_mb"] == 44
        assert scheduler.jobs_total == 1
        assert scheduler.models[result["model"]].leases == 0
        assert scheduler.models[result["model"]].engine.calls == 1
    finally:
        scheduler.close()


def test_cli_selftest_success_failure_and_stopped(monkeypatch, capsys):
    from viska_server.cli import main

    async def success(_command):
        return {"ok": True, "model": "home", "device": "cpu", "compute_type": "int8", "load_seconds": 0.1, "inference_seconds": 0.2, "vram_after_load_mb": None}

    monkeypatch.setattr("viska_server.cli.request", success)
    assert main(["selftest"]) == 0
    assert "OK" in capsys.readouterr().out

    async def failure(_command):
        return {"ok": False, "error_class": "RuntimeError", "error": "CUDA library missing"}

    monkeypatch.setattr("viska_server.cli.request", failure)
    assert main(["selftest"]) == 1
    assert "sudo viska-server doctor" in capsys.readouterr().err

    async def stopped(_command):
        raise FileNotFoundError("socket")

    monkeypatch.setattr("viska_server.cli.request", stopped)
    assert main(["selftest"]) == 2
    assert "not running" in capsys.readouterr().err


def test_segment_exact_samples():
    segmenter = Segmenter(lambda _: [{"start": 0, "end": 15 * 16000}, {"start": 16 * 16000, "end": 18 * 16000}])
    segments = segmenter.push(np.zeros(18 * 16000, dtype=np.float32))
    assert len(segments) == 1
    assert sum(len(s) for s, _ in segments) + len(segmenter.tail()) == 18 * 16000


def test_sdnotify_without_systemd(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert not notify("READY=1")

@pytest.mark.asyncio
async def test_reload_keeps_inflight_snapshot(settings, installed_models):
    from dataclasses import replace

    from viska_server.proofread import build
    schedule = Scheduler(settings, factory=FakeEngine)
    with TestClient(create_app(settings, schedule, FakeProvider(), control_socket=False)) as client:
        swapped = replace(settings, server=settings.server | {"progressive": True}, proofread=settings.proofread | {"enabled": False})
        original = build
        import viska_server.app as module
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(module, "build", lambda _: FakeProvider())
            await client.app.state.reload(swapped)
        assert client.get("/health").json()["features"] == ["client_prompt", "progressive"] + (["opus"] if shutil.which("ffmpeg") else []) + ["meetings", "diarize"]
        assert client.get("/health").json()["proofread_reason"] == "disabled"
    assert original is build


def test_health_lists_client_prompt_only_when_allowed(settings, installed_models):
    from dataclasses import replace

    closed = replace(settings, proofread=settings.proofread | {"allow_client_prompt": False})
    with TestClient(create_app(closed, Scheduler(closed, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        assert "client_prompt" not in client.get("/health").json()["features"]
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        assert "client_prompt" in client.get("/health").json()["features"]


def test_catalog_has_verified_ct2_records():
    from viska_server.catalog import catalog
    records = catalog()
    assert records
    assert all(spec["engine"] == "fasterwhisper" and spec["files"] for spec in records.values())
    assert all(len(part["sha256"]) == 64 and part["size_bytes"] > 0 for spec in records.values() for part in spec["files"])

@pytest.mark.asyncio
async def test_scheduler_oversized_still_loads(settings, installed_models):
    schedule = Scheduler(settings, factory=FakeEngine, free_mb=lambda: 10000)
    try:
        assert await schedule.ensure(settings.model_for("sv"))
        assert schedule.models[settings.model_for("sv")].state == "gpu"
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_scheduler_oom_retries_once(settings, installed_models):
    class Retry(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt=""):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("CUDA out of memory")
            return "recovered"
    schedule = Scheduler(settings, factory=Retry)
    try:
        text = await schedule.transcribe(settings.model_for("sv"), np.zeros(16000, dtype=np.float32), "sv")
        assert text == "recovered"
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_scheduler_fatal_exit_hook(settings, installed_models):
    codes = []
    class Fatal(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt=""):
            raise RuntimeError("CUDA_ERROR_LAUNCH_FAILED")
    schedule = Scheduler(settings, factory=Fatal, exit_hook=codes.append)
    try:
        with pytest.raises(RuntimeError):
            await schedule.transcribe(settings.model_for("sv"), np.zeros(16000, dtype=np.float32), "sv")
        assert codes == [70]
    finally:
        schedule.close()


@pytest.mark.asyncio
async def test_scheduler_active_lease_blocks_eviction(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"keep_home_on_gpu": False})
    schedule = Scheduler(config, factory=FakeEngine)
    home, away = settings.model_for("sv"), settings.model_for("en")
    try:
        async with schedule.infer(home):
            with pytest.raises(NotReady):
                await schedule.ensure(away)
            assert schedule.models[home].state == "gpu"
    finally:
        schedule.close()


def test_cli_config_set_preserves_comments(tmp_path, monkeypatch, capsys):
    from viska_server.cli import main
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    config = directory / "config.toml"
    config.write_text("schema = 1\n[server]\n# Keep this comment\nport = 8765\n")
    assert main(["config", "set", "server.port", "9876"]) == 0
    assert "# Keep this comment" in config.read_text()
    assert Settings.load().server["port"] == 9876



@pytest.fixture
def cli_config(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    config = directory / "config.toml"
    config.write_text('schema = 1\n[server]\nport = 8765\n[languages]\nsv = "kb-whisper-medium-ct2"\n')
    return config


@pytest.mark.parametrize(("args", "expected"), [
    (["models", "install", "no-such-model"], "no-such-model"),
    (["models", "use", "sv", "no-such-model"], "no-such-model"),
    (["models", "install"], "model ID"),
    (["config", "get", "nope"], "SECTION.KEY"),
    (["config", "get", "server.nope"], "server.nope"),
    (["config", "get", "nope.port"], "nope.port"),
    (["config", "set", "server.progresive", "false"], "server.progresive"),
    (["config", "set", "server.lan.nope", "true"], "server.lan.nope"),
])
def test_cli_invalid_configuration_or_model_arguments(cli_config, capsys, args, expected):
    from viska_server.cli import main

    before = cli_config.read_bytes()
    assert main(args) != 0
    captured = capsys.readouterr()
    assert expected in captured.err
    assert len(captured.err.splitlines()) == 1
    assert not captured.out
    if args[0] == "models":
        assert "viska-server models list" in captured.err
    assert cli_config.read_bytes() == before


def test_cli_config_accepts_language_and_lan_keys(cli_config, capsys):
    from viska_server.cli import main

    assert main(["config", "set", "languages.fr", "whisper-medium-en-ct2"]) == 0
    assert Settings.load().languages["fr"] == "whisper-medium-en-ct2"
    assert main(["config", "set", "server.lan.port", "9876"]) == 0
    assert Settings.load().lan["port"] == 9876
    capsys.readouterr()
    assert main(["config", "get", "server.lan.port"]) == 0
    assert capsys.readouterr().out.strip() == "9876"


def test_cli_config_load_retains_unknown_keys(cli_config, caplog):
    cli_config.write_text("schema = 1\n[server]\nport = 8765\nlegacy = true\n")
    assert Settings.load().server["legacy"] is True
    assert "unknown_config_key" in caplog.text


def test_cli_prompt_edit_and_token_rotate(tmp_path, monkeypatch):
    from viska_server.cli import main
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    monkeypatch.setattr("viska_server.cli.edit", lambda path: path.write_text("edited prompt"))
    assert main(["prompt", "edit", "sv"]) == 0
    assert (directory / "prompts/sv.txt").read_text() == "edited prompt"
    assert main(["token", "rotate"]) == 0
    assert Settings(token=TOKEN).token != __import__("viska_server.config", fromlist=["read_secrets"]).read_secrets()["VISKA_SERVER_TOKEN"]


def test_cli_pair_outputs_encoded_link(tmp_path, monkeypatch, capsys):
    from viska_server.cli import main
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    (directory / "config.toml").write_text('schema = 1\n[server]\npublic_url = "https://my-host.example:8443"\n')
    assert main(["pair"]) == 0
    assert "viska-voice://pair?url=https%3A%2F%2Fmy-host.example%3A8443&token=" in capsys.readouterr().out


def test_http_upload_and_prompt(client, monkeypatch):
    monkeypatch.setattr("viska_server.app.decode_audio", lambda _data, _limit: np.zeros(16000, dtype=np.float32))
    response = client.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, files={"file": ("a.wav", b"test", "audio/wav")}, data={"language": "sv", "proofread": "intuitive", "prompt": "follow style"})
    assert response.json() == {"text": "Corrected", "raw": "words 16000"}
    assert client.fake.calls[-1][-1] == "follow style"


@pytest.mark.parametrize("response_format", ["json", "text", "verbose_json"])
def test_openai_response_formats(client, monkeypatch, response_format):
    monkeypatch.setattr("viska_server.app.decode_audio", lambda _data, _limit: np.zeros(32000, dtype=np.float32))
    result = client.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, files={"file": ("tone.wav", b"test", "audio/wav")}, data={"language": "en", "model": "whisper-1", "response_format": response_format, "temperature": "0.3"})
    assert result.status_code == 200
    if response_format == "json":
        assert result.json() == {"text": "words 32000"}
    elif response_format == "text":
        assert result.text == "words 32000"
        assert result.headers["content-type"].startswith("text/plain")
    else:
        assert result.json() == {"task": "transcribe", "language": "en", "duration": 2.0, "text": "words 32000"}
    assert "whisper-medium-en-ct2" in client.app.state.scheduler.models


def test_openai_prompt_reaches_engine_and_is_limited(client, monkeypatch):
    seen = []
    monkeypatch.setattr("viska_server.app.decode_audio", lambda _data, _limit: np.zeros(16000, dtype=np.float32))
    engine = client.app.state.scheduler.models["kb-whisper-medium-ct2"].engine
    original = engine.transcribe

    def capture(audio, lang, initial_prompt=""):
        seen.append(initial_prompt)
        return original(audio, lang, initial_prompt)

    engine.transcribe = capture
    def upload(prompt):
        return client.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, files={"file": ("a.wav", b"test")}, data={"prompt": prompt})

    assert upload("x" * 600).status_code == 200
    assert seen[-1] == "x" * 600
    # A longer recogniser prompt keeps its tail, as OpenAI does, instead of failing.
    assert upload("y" + "x" * 600).status_code == 200
    assert seen == ["x" * 600, "x" * 600]


def test_http_upload_size_enforced(client, monkeypatch):
    monkeypatch.setattr("viska_server.app.decode_audio", lambda _data, _limit: np.zeros(16000, dtype=np.float32))
    response = client.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, files={"file": ("a.wav", b"x" * 400, "audio/wav")}, data={"prompt": "x" * 16001})
    assert response.status_code == 400


def test_progressive_lang_override_retranscribes_whole(monkeypatch, settings, installed_models):
    from dataclasses import replace
    config = replace(settings, server=settings.server | {"progressive": True})
    schedule = Scheduler(config, factory=FakeEngine)
    with (
        TestClient(create_app(config, schedule, FakeProvider(), control_socket=False)) as client,
        client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws,
    ):
            ws.send_json({"type": "start", "lang": "sv", "progressive": True})
            assert ws.receive_json() == {"type": "ready", "progressive": True, "max_audio_seconds": 600, "codec": "pcm16"}
            ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end", "lang": "en"})
            result = ws.receive_json()
            assert result["type"] == "result" and result["raw"] == "words 16000"
    assert "whisper-medium-en-ct2" in schedule.models


def test_progressive_segment_order_and_reset():
    from viska_server.progressive import Segmenter
    calls = 0
    def vad(audio):
        nonlocal calls
        calls += 1
        return [{"start": 0, "end": 15 * 16000}, {"start": 19 * 16000, "end": 26 * 16000}]
    segmenter = Segmenter(vad)
    first = segmenter.push(np.zeros(30 * 16000, dtype=np.float32))
    assert first and first[0][1]
    assert sum(len(part) for part, _ in first) + len(segmenter.tail()) == 30 * 16000
    assert calls

@pytest.mark.asyncio
async def test_upload_rejects_unauthenticated_body_without_reading(settings, installed_models):
    """The ASGI receive callback must not run before the 401 response."""
    from dataclasses import replace
    config = replace(settings, limits=settings.limits | {"max_upload_mb": 1})
    app = create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)
    touched = False

    async def receive():
        nonlocal touched
        touched = True
        return {"type": "http.request", "body": b"x" * 1024, "more_body": False}

    sent = []

    async def send(message):
        sent.append(message)

    await app({"type": "http", "asgi": {"version": "3.0"}, "method": "POST", "path": "/v1/audio/transcriptions", "raw_path": b"/v1/audio/transcriptions", "query_string": b"", "headers": [(b"content-type", b"multipart/form-data; boundary=abc")], "client": ("127.0.0.1", 50000), "server": ("localhost", 8765), "scheme": "http", "root_path": ""}, receive, send)
    assert sent[0]["status"] == 401 and not touched
    app.state.scheduler.close()


@pytest.mark.asyncio
async def test_upload_chunked_body_limit(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, limits=settings.limits | {"max_upload_mb": 1})
    app = create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)
    messages = iter([{"type": "http.request", "body": b"x" * 700_000, "more_body": True}, {"type": "http.request", "body": b"x" * 700_000, "more_body": False}])
    sent = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    await app({"type": "http", "asgi": {"version": "3.0"}, "method": "POST", "path": "/v1/audio/transcriptions", "raw_path": b"/v1/audio/transcriptions", "query_string": b"", "headers": [(b"authorization", f"Bearer {TOKEN}".encode()), (b"content-type", b"multipart/form-data; boundary=abc")], "client": ("127.0.0.1", 50000), "server": ("localhost", 8765), "scheme": "http", "root_path": ""}, receive, send)
    assert sent[0]["status"] == 413
    app.state.scheduler.close()


def test_upload_content_length_rejected_without_decode(client, monkeypatch):
    monkeypatch.setattr("viska_server.app.decode_audio", lambda _data, _limit: pytest.fail("decode must not run"))
    from dataclasses import replace
    swapped = replace(client.app.state.scheduler.settings, limits=client.app.state.scheduler.settings.limits | {"max_upload_mb": 1})
    import viska_server.app as module
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "build", lambda _: FakeProvider())
        client.portal.call(client.app.state.reload, swapped)
    result = client.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, content=b"x" * (1024 * 1024 + 1))
    assert result.status_code == 413

@pytest.mark.asyncio
async def test_budget_evicts_nonhome_lru_before_home(settings, installed_models, monkeypatch):
    """Distinct resident models are unloaded oldest-first; home is parked last."""
    from dataclasses import replace
    ids = list(__import__("viska_server.catalog", fromlist=["catalog"]).catalog())[:4]
    home, first, second, next_model = ids
    config = replace(settings, memory=settings.memory | {"home_model": home, "gpu_budget_mb": 0, "keep_home_on_gpu": False})
    unloaded = []

    class Tracking(FakeEngine):
        def __init__(self, path, device, compute, index):
            super().__init__(path, device, compute, index)
            self.name = Path(path).name

        def unload(self):
            unloaded.append(self.name)
            super().unload()

    sched = Scheduler(config, factory=Tracking, free_mb=lambda: 10000)
    monkeypatch.setattr(sched, "_footprint", lambda _: 100)
    try:
        for mid in (home, first, second):
            await sched.ensure(mid)
        sched.settings = replace(config, memory=config.memory | {"gpu_budget_mb": 330})
        await sched.ensure(next_model)
        assert unloaded == [first]
        assert sched.models[home].state == "gpu"
        sched.settings = replace(config, memory=config.memory | {"gpu_budget_mb": 190})
        await sched.ensure(first)
        assert unloaded[:2] == [first, second]
        assert sched.models[home].state == "cpu_parked"
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_reaper_does_not_evict_nonhome_if_home_resident(settings, installed_models, monkeypatch):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0, "return_home_after_minutes": 0, "unload_after_minutes": 100})
    sched = Scheduler(config, factory=FakeEngine)
    try:
        home, other = config.model_for("sv"), config.model_for("en")
        await sched.ensure(home)
        await sched.ensure(other)
        sched.last_non_home -= 1000
        await sched.reap()
        assert sched.models[home].state == sched.models[other].state == "gpu"
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_reaper_never_unloads_held_lease(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0, "unload_after_minutes": 0})
    sched = Scheduler(config, factory=FakeEngine)
    other = config.model_for("en")
    try:
        async with sched.infer(other):
            await sched.reap()
            assert sched.models[other].state == "gpu"
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_park_failure_reloads_from_disk(settings, installed_models):
    home = settings.model_for("sv")
    other = settings.model_for("en")
    created = []

    class BrokenPark(FakeEngine):
        def __init__(self, *args):
            super().__init__(*args)
            created.append(self)

        def restore(self):
            raise RuntimeError("parked state mismatch")

    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"keep_home_on_gpu": False})
    sched = Scheduler(config, factory=BrokenPark)
    try:
        await sched.ensure(home)
        await sched.ensure(other)
        assert sched.models[home].state == "cpu_parked"
        await sched.ensure(home)
        assert len(created) == 3
        assert not created[0].loaded and sched.models[home].engine is created[-1]
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_oversize_warning(settings, installed_models, caplog, monkeypatch):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"gpu_budget_mb": 10})
    sched = Scheduler(config, factory=FakeEngine, free_mb=lambda: 2000)
    monkeypatch.setattr(sched, "_footprint", lambda _: 100)
    try:
        await sched.ensure(config.model_for("sv"))
        assert "model_exceeds_budget" in caplog.text
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_peak_excludes_other_resident_footprints(settings, installed_models, monkeypatch, tmp_path):
    from dataclasses import replace
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    config = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0})
    sched = Scheduler(config, factory=FakeEngine)
    monkeypatch.setattr(sched, "_footprint", lambda _: 100)
    monkeypatch.setattr(sched, "_nvml_process", lambda: 250)
    home, other = config.model_for("sv"), config.model_for("en")
    try:
        await sched.ensure(home)
        await sched.ensure(other)
        sched.models[home].footprint = 100
        sched.models[other].footprint = 100
        await sched.transcribe(other, np.zeros(16000, dtype=np.float32), "en")
        assert sched.models[other].footprint == 150  # 250 process total minus 100 home
    finally:
        sched.close()

@pytest.mark.asyncio
async def test_session_round_robin_with_six_jobs(settings, installed_models, monkeypatch):
    from dataclasses import replace
    config = replace(settings, memory=settings.memory | {"gpu_budget_mb": 0})
    sched = Scheduler(config, factory=FakeEngine)
    model = config.model_for("sv")
    a, b = object(), object()
    order = []

    async def job(label, session):
        async with sched.infer(model, session):
            order.append(label)

    try:
        async with sched.infer(model, object()):
            jobs = [__import__("asyncio").create_task(job(label, session)) for label, session in (("a", a), ("a", a), ("a", a), ("b", b), ("b", b), ("b", b))]
            await __import__("asyncio").sleep(0)
            assert len(sched._waiting) == 6
        await __import__("asyncio").gather(*jobs)
        assert order == ["a", "b", "a", "b", "a", "b"]
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_return_home_after_timer(settings, installed_models):
    from dataclasses import replace
    from time import monotonic
    config = replace(settings, memory=settings.memory | {"return_home_after_minutes": 10, "unload_after_minutes": 100, "keep_home_on_gpu": False})
    sched = Scheduler(config, factory=FakeEngine)
    home, other = config.model_for("sv"), config.model_for("en")
    try:
        await sched.ensure(home)
        await sched.ensure(other)
        assert sched.models[home].state == "cpu_parked"
        await sched.reap()
        assert sched.models[home].state == "cpu_parked"
        sched.last_non_home = monotonic() - 11 * 60
        await sched.reap()
        assert sched.models[home].state == "gpu"
        assert sched.models[other].state == "unloaded"
    finally:
        sched.close()


@pytest.mark.asyncio
async def test_warmup_disables_vad(settings, installed_models):
    class Warm(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt="", vad_filter=True):
            assert not vad_filter and audio.std() > 0.001
            return "ready"
    sched = Scheduler(settings, factory=Warm)
    try:
        await sched.warm_home()
        assert sched.models[settings.model_for("sv")].state == "gpu"
    finally:
        sched.close()


def test_prompt_priority_and_health_cache(settings, installed_models, monkeypatch, tmp_path):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    path = tmp_path / "etc/viska-server/prompts/sv.txt"
    path.parent.mkdir(parents=True)
    path.write_text("server instruction")
    assert prompt("sv", "client instruction")[1] == "client"
    assert prompt("sv", "client instruction", False)[1] == "server"
    path.unlink()
    assert prompt("sv", "client instruction", False)[1] == "default"

    class Count(FakeProvider):
        def __init__(self):
            super().__init__()
            self.probes = 0

        def probe(self):
            self.probes += 1
            return True

    provider = Count()
    with TestClient(create_app(settings, Scheduler(settings, factory=FakeEngine), provider, control_socket=False)) as client:
        startup = provider.probes
        assert startup == 1
        assert client.get("/health").json()["proofread"]
        assert client.get("/health").json()["proofread"]
        assert provider.probes == startup


def test_ws_rejects_overlong_prompt_and_cancel(client):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with client.websocket_connect("/v1/dictate", headers=headers) as ws:
        ws.send_json({"type": "start", "prompt": "x" * 16001})
        assert ws.receive_json()["code"] == "bad_request"
    with client.websocket_connect("/v1/dictate", headers=headers) as ws:
        ws.send_json({"type": "start", "lang": "sv"})
        assert ws.receive_json()["progressive"] is False
        ws.send_json({"type": "cancel"})
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_progressive_partial_sequence_and_io_executor(settings, installed_models, monkeypatch):
    from dataclasses import replace
    from threading import current_thread
    config = replace(settings, server=settings.server | {"progressive": True}, memory=settings.memory | {"gpu_budget_mb": 0})
    names = []

    def fake_push(self, audio):
        names.append(current_thread().name)
        self.unprocessed = np.concatenate((self.unprocessed, audio))
        segments = []
        while len(self.unprocessed) >= 16_000:
            segment, self.unprocessed = self.unprocessed[:16_000], self.unprocessed[16_000:]
            segments.append((segment, False))
        return segments

    monkeypatch.setattr("viska_server.app.Segmenter.push", fake_push)
    with (
        TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as client,
        client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws,
    ):
            ws.send_json({"type": "start", "lang": "sv", "progressive": True})
            assert ws.receive_json()["progressive"] is True
            ws.send_bytes(np.zeros(4 * 16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end"})
            messages = []
            while True:
                message = ws.receive_json()
                messages.append(message)
                if message["type"] == "result":
                    break
            partials = [message for message in messages if message["type"] == "partial"]
            assert [message["seq"] for message in partials] == [1, 2, 3, 4]
            assert messages[-1]["raw"] == "words 16000 " * 3 + "words 16000"
    assert names and all("viska-io" in name for name in names)


def test_progressive_proofreads_once_with_the_whole_transcript(settings, installed_models, monkeypatch):
    # Segments are transcribed while the user speaks, but proofreading must see the
    # whole dictation at once: the intuitive prompt relies on the larger context.
    from dataclasses import replace
    config = replace(settings, server=settings.server | {"progressive": True}, memory=settings.memory | {"gpu_budget_mb": 0})

    def fake_push(self, audio):
        self.unprocessed = np.concatenate((self.unprocessed, audio))
        segments = []
        while len(self.unprocessed) >= 16_000:
            segment, self.unprocessed = self.unprocessed[:16_000], self.unprocessed[16_000:]
            segments.append((segment, False))
        return segments

    monkeypatch.setattr("viska_server.app.Segmenter.push", fake_push)
    provider = FakeProvider()
    with (
        TestClient(create_app(config, Scheduler(config, factory=FakeEngine), provider, control_socket=False)) as client,
        client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws,
    ):
            ws.send_json({"type": "start", "lang": "sv", "proofread": "intuitive", "progressive": True})
            assert ws.receive_json()["progressive"] is True
            ws.send_bytes(np.zeros(4 * 16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end"})
            messages = [ws.receive_json()]
            while messages[-1]["type"] != "result":
                messages.append(ws.receive_json())
    whole = "words 16000 " * 3 + "words 16000"
    assert sum(message["type"] == "partial" for message in messages) == 4
    assert [text for text, _, _ in provider.calls] == [whole]
    assert messages[-1]["raw"] == whole
    assert messages[-1]["proofread_applied"] is True


def test_progressive_denied_when_server_disabled(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, server=settings.server | {"progressive": False})
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as client, \
            client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
        ws.send_json({"type": "start", "progressive": True})
        assert ws.receive_json()["progressive"] is False
        ws.send_json({"type": "cancel"})


def test_progressive_is_on_by_default():
    assert Settings().server["progressive"] is True


def test_progressive_cancel_discards_queued_segments(settings, installed_models, monkeypatch):
    from dataclasses import replace
    from threading import Event
    config = replace(settings, server=settings.server | {"progressive": True}, memory=settings.memory | {"gpu_budget_mb": 0})
    barrier = Event()

    def fake_push(self, audio):
        self.unprocessed = np.empty(0, dtype=np.float32)
        return [(np.zeros(16000, dtype=np.float32), False)]

    class Slow(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt=""):
            barrier.wait(timeout=0.1)
            return super().transcribe(audio, lang, initial_prompt)

    monkeypatch.setattr("viska_server.app.Segmenter.push", fake_push)
    schedule = Scheduler(config, factory=Slow)
    with TestClient(create_app(config, schedule, FakeProvider(), control_socket=False)) as client:
        with client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json({"type": "start", "progressive": True})
            ws.receive_json()
            ws.send_bytes(np.zeros(2 * 16000, dtype="<i2").tobytes())
            ws.send_json({"type": "cancel"})
        barrier.set()
    assert schedule.jobs_total <= 2  # startup warm-up plus at most one segment


def test_sighup_invalid_config_keeps_active_snapshot(settings, installed_models, monkeypatch, tmp_path, caplog):
    """Serve's signal callback validates the replacement before swapping state."""
    import signal
    from unittest.mock import patch

    from viska_server import cli
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    config_path = directory / "config.toml"
    config_path.write_text("schema = 1\n[server]\nport = 8765\n")
    callbacks = {}
    app = create_app(settings, Scheduler(settings, factory=FakeEngine), FakeProvider(), control_socket=False)
    monkeypatch.setattr("viska_server.app.build", lambda _: FakeProvider())
    with patch.object(signal, "signal", side_effect=lambda signum, handler: callbacks.setdefault(signum, handler)), patch("uvicorn.run", side_effect=lambda *args, **kwargs: None), patch("viska_server.app.create_app", return_value=app):
        cli.serve()
    assert signal.SIGHUP in callbacks
    with TestClient(app) as client:
        config_path.write_text("schema = 1\n[server]\nport = -1\n")
        callbacks[signal.SIGHUP](signal.SIGHUP, None)
        client.portal.call(__import__("asyncio").sleep, 0.1)
        assert client.get("/health").json()["model"] == settings.model_for(None)
        assert app.state.scheduler.settings is settings
    assert "config_reload_failed" in caplog.text


def test_proofread_has_wall_clock_deadline(settings, installed_models, monkeypatch):
    import time
    from dataclasses import replace
    config = replace(settings, proofread=settings.proofread | {"timeout_seconds": 0.1}, memory=settings.memory | {"gpu_budget_mb": 0})
    finished = __import__("threading").Event()

    class Slow(FakeProvider):
        def proofread(self, text, language, client_prompt, allow_client, timeout=None):
            time.sleep(1.4)
            finished.set()
            return "late", "default"

    provider = Slow()
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), provider, control_socket=False)) as client:
        started = time.monotonic()
        with client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json({"type": "start", "proofread": "intuitive"})
            ws.receive_json()
            ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end"})
            result = ws.receive_json()
        elapsed = time.monotonic() - started
        assert result["warning"] == "proofread_timeout" and not result["proofread_applied"]
        assert elapsed < 1.35
    assert finished.is_set()


def test_short_audio_limit_is_reported(settings, installed_models):
    from dataclasses import replace
    config = replace(settings, limits=settings.limits | {"max_audio_seconds": 1})
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as client:
        assert client.get("/health").json()["max_audio_seconds"] == 1
        with client.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json({"type": "start", "lang": "sv"})
            assert ws.receive_json()["max_audio_seconds"] == 1
            ws.send_bytes(bytes(32002))
            assert ws.receive_json() == {"type": "error", "code": "too_long", "message": "audio exceeds limit", "max_audio_seconds": 1}


def test_proofread_deadline_scales_with_text(settings, installed_models):
    import time
    from dataclasses import replace

    config = replace(settings, proofread=settings.proofread | {"timeout_seconds": 0.05, "max_timeout_seconds": 2.0})

    class Slow(FakeProvider):
        def proofread(self, text, language, client_prompt, allow_client, timeout=None):
            self.calls.append(timeout)
            time.sleep(0.15)
            return "Corrected", "default"

    provider = Slow()
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), provider, control_socket=False)) as http:
        with http.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json({"type": "start", "proofread": "intuitive"})
            ws.receive_json()
            ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end"})
            result = ws.receive_json()
            assert result["warning"] is None
        assert provider.calls == [pytest.approx(0.05 + len(result["raw"]) / 60)]
    assert min(0.1, 0.05 + 600 / 60) == 0.1


def test_upload_pcm_limit(settings, installed_models):
    import io
    import wave
    from dataclasses import replace

    config = replace(settings, limits=settings.limits | {"max_audio_seconds": 1})
    output = io.BytesIO()
    with wave.open(output, "wb") as wave_file:
        wave_file.setnchannels(1)
        wave_file.setsampwidth(2)
        wave_file.setframerate(16000)
        wave_file.writeframes(bytes(32000 * 2))
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)) as http:
        response = http.post("/v1/audio/transcriptions", headers={"Authorization": f"Bearer {TOKEN}"}, files={"file": ("test.wav", output.getvalue(), "audio/wav")})
        assert response.status_code == 413
        assert response.json() == {"error": "too_long"}


def test_proxy_uses_last_forwarded_address(settings, installed_models):
    from starlette.requests import Request
    config = settings
    app = create_app(config, Scheduler(config, factory=FakeEngine), FakeProvider(), control_socket=False)
    with TestClient(app) as http:
        endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/v1/models")
        headers = [(b"x-forwarded-for", b"1.2.3.4, 9.9.9.9"), (b"authorization", b"Bearer invalid")]
        for peer in ("127.0.0.1", "8.8.8.8"):
            scope = {"type": "http", "method": "GET", "path": "/v1/models", "headers": headers, "client": (peer, 1234)}
            http.portal.call(endpoint, Request(scope))
        # Throttle keys are accessible through repeated requests from the same forged peer.
        for _ in range(11):
            scope = {"type": "http", "method": "GET", "path": "/v1/models", "headers": headers, "client": ("127.0.0.1", 1234)}
            response = http.portal.call(endpoint, Request(scope))
        assert response.status_code == 429
        scope["client"] = ("8.8.8.8", 1234)
        assert http.portal.call(endpoint, Request(scope)).status_code == 401


@pytest.mark.asyncio
async def test_failed_model_load_unloads_partial_engine(settings, installed_models, monkeypatch):
    from unittest.mock import patch

    from viska_server.scheduler import Resident

    class Broken(FakeEngine):
        def restore(self):
            raise RuntimeError("restore failed")

        def unload(self):
            self.loaded = False
            raise RuntimeError("unload failed")

    schedule = Scheduler(settings, factory=FakeEngine)
    model = settings.model_for("sv")
    engine = Broken("", "cpu", "int8", 0)
    schedule.models[model] = Resident(engine=engine, state="cpu_parked")
    with patch.object(schedule, "_fatal"), pytest.raises(NotReady, match="model load failed"):
        await schedule.ensure(model)
    assert not engine.loaded
    assert schedule.models[model].engine is None
    schedule.close()


def test_cli_update_check_and_effective_models(settings, monkeypatch, capsys):
    from subprocess import CompletedProcess
    from unittest.mock import patch

    from viska_server import cli
    monkeypatch.setattr(cli, "root_required", lambda: None)
    with patch.object(cli.subprocess, "run", return_value=CompletedProcess([], 10, "Update available: 0.2.3\n", "")):
        assert cli.main(["update", "--check"]) == 0
    assert "Update available: 0.2.3" in capsys.readouterr().out
    with patch.object(cli, "Settings") as mock_settings, patch.object(cli, "installed", return_value=True):
        mock_settings.load.return_value = settings
        assert cli.main(["models", "list"]) == 0
    output = capsys.readouterr().out
    assert "auto: kb-whisper-medium-ct2\tinstalled\thome" in output


def test_proofread_timeout_keeps_the_provider_usable(settings, installed_models):
    """A timed-out proofread must not close the shared HTTP client (0.2.3 review)."""
    import time
    from dataclasses import replace

    import httpx

    from viska_server.proofread.base import Provider

    config = replace(settings, proofread=settings.proofread | {"timeout_seconds": 0.05, "max_timeout_seconds": 0.05})

    class FlakyProvider(Provider):
        def __init__(self):
            super().__init__("m", 0.05)
            self.attempts = 0

        def request(self, messages, timeout=None):
            self.attempts += 1
            if self.attempts == 1:
                time.sleep(0.05)
                raise httpx.ReadTimeout("slow")
            assert not self.client.is_closed
            return "Corrected."

    provider = FlakyProvider()
    with TestClient(create_app(config, Scheduler(config, factory=FakeEngine), provider, control_socket=False)) as http:
        results = []
        for _ in range(2):
            with http.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
                ws.send_json({"type": "start", "proofread": "intuitive"})
                ws.receive_json()
                ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
                ws.send_json({"type": "end"})
                results.append(ws.receive_json())
        assert results[0]["warning"] == "proofread_timeout"
        assert results[1]["proofread_applied"] is True and results[1]["warning"] is None
        assert not provider.client.is_closed


def test_upload_prompt_is_the_proofreading_prompt_with_proofread(settings, installed_models):
    """Viska clients send their proofreading prompt as `prompt` (0.3.0 review)."""
    seen = []

    class Engine(FakeEngine):
        def transcribe(self, audio, lang, initial_prompt=""):
            seen.append(initial_prompt)
            return super().transcribe(audio, lang, initial_prompt)

    provider = FakeProvider()
    long_prompt = "Rätta bara stavfel. " * 60  # 1,200 characters: above the ASR tail, below max_prompt_chars
    import io
    import wave

    output = io.BytesIO()
    with wave.open(output, "wb") as wave_file:
        wave_file.setnchannels(1)
        wave_file.setsampwidth(2)
        wave_file.setframerate(16000)
        wave_file.writeframes(bytes(16000 * 2))
    wav = output.getvalue()
    with TestClient(create_app(settings, Scheduler(settings, factory=Engine), provider, control_socket=False)) as http:
        headers = {"Authorization": f"Bearer {TOKEN}"}
        response = http.post("/v1/audio/transcriptions", headers=headers, files={"file": ("a.wav", wav, "audio/wav")},
                             data={"language": "sv", "proofread": "intuitive", "prompt": long_prompt})
        assert response.status_code == 200
        assert provider.calls[-1][2] == long_prompt
        assert seen[-1] == ""
        response = http.post("/v1/audio/transcriptions", headers=headers, files={"file": ("a.wav", wav, "audio/wav")},
                             data={"language": "sv", "prompt": "x" * 700 + "KB-Whisper"})
        assert response.status_code == 200
        assert seen[-1].endswith("KB-Whisper") and len(seen[-1]) == 600
        assert len(provider.calls) == 1
