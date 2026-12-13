"""OpenRouter proofreading provider: config, request body, keys, CLI, ZDR error, status and health."""
from __future__ import annotations

import json
import logging
from dataclasses import replace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_core import TOKEN, FakeEngine, FakeProvider
from test_proofread_defaults import mock, root, write_config  # noqa: F401 - fixtures

from viska_server.app import create_app
from viska_server.config import ConfigError, Settings, proofread_model, uses_openrouter
from viska_server.proofread import build
from viska_server.proofread.base import ProofreadFailed
from viska_server.proofread.openai_compat import OpenAICompatibleProvider
from viska_server.scheduler import Scheduler


def settings_for(root, body: str) -> Settings:  # noqa: F811
    write_config(root, body)
    return Settings.load()


# ---- config -------------------------------------------------------------------------------

def test_openrouter_is_a_valid_provider_with_defaults(root):  # noqa: F811
    loaded = settings_for(root, '[proofread]\nprovider = "openrouter"\n')
    assert loaded.proofread["provider"] == "openrouter"
    assert loaded.proofread["model"] == "" and loaded.proofread["base_url"] == ""
    assert loaded.proofread["openrouter_provider"] == ""
    assert proofread_model(loaded.proofread) == "moonshotai/kimi-k3"
    assert Settings().proofread["openrouter_provider"] == ""


@pytest.mark.parametrize("slug", ["river", "nebius/fp4", "some-provider.v2_x", "a" * 80])
def test_valid_provider_slugs(root, slug):  # noqa: F811
    assert settings_for(root, f'[proofread]\nprovider = "openrouter"\nopenrouter_provider = "{slug}"\n').proofread["openrouter_provider"] == slug


@pytest.mark.parametrize("slug", ["River", "river ", "ri ver", "river;drop", "å", "a" * 81, "river,nebius"])
def test_invalid_provider_slug_is_a_clear_config_error(root, slug):  # noqa: F811
    with pytest.raises(ConfigError, match="openrouter_provider must be an OpenRouter provider slug"):
        settings_for(root, f'[proofread]\nprovider = "openrouter"\nopenrouter_provider = "{slug}"\n')


def test_provider_slug_must_be_a_string(root):  # noqa: F811
    with pytest.raises(ConfigError, match="openrouter_provider has an invalid value"):
        settings_for(root, '[proofread]\nprovider = "openrouter"\nopenrouter_provider = 5\n')


def test_unknown_provider_still_fails(root):  # noqa: F811
    with pytest.raises(ConfigError, match="invalid proofreading provider"):
        settings_for(root, '[proofread]\nprovider = "nope"\n')


def test_uses_openrouter_by_provider_or_base_url():
    base = Settings().proofread
    assert uses_openrouter(base | {"provider": "openrouter"})
    assert uses_openrouter(base | {"provider": "openai_compatible", "base_url": "https://openrouter.ai/api/v1"})
    assert not uses_openrouter(base | {"provider": "openai_compatible", "base_url": "http://127.0.0.1:8000"})
    assert not uses_openrouter(base | {"provider": "ollama_cloud", "base_url": "https://openrouter.ai/api"})


# ---- request body and URL -----------------------------------------------------------------

def sent(provider) -> tuple[str, dict]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ok."}}]})

    mock(provider, handler)
    assert provider.proofread("hej", "sv")[0] == "Ok."
    provider.close()
    return str(seen[0].url), json.loads(seen[0].content)


def provider_settings(root, body, secrets=""):  # noqa: F811
    if secrets:
        with (root / "etc/viska-server/secrets.env").open("a") as handle:
            handle.write(secrets)
    return settings_for(root, body)


def test_openrouter_defaults_and_zdr_without_a_fixed_provider(root):  # noqa: F811
    url, body = sent(build(provider_settings(root, '[proofread]\nprovider = "openrouter"\n', "OPENROUTER_API_KEY=k\n")))
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["model"] == "moonshotai/kimi-k3"
    assert body["provider"] == {"zdr": True}


def test_openrouter_with_a_fixed_provider(root):  # noqa: F811
    _, body = sent(build(provider_settings(root, '[proofread]\nprovider = "openrouter"\nopenrouter_provider = "river"\n', "OPENROUTER_API_KEY=k\n")))
    assert body["provider"] == {"zdr": True, "only": ["river"], "allow_fallbacks": False}


def test_openrouter_honours_model_and_endpoint_tag(root):  # noqa: F811
    _, body = sent(build(provider_settings(root, '[proofread]\nprovider = "openrouter"\nmodel = "other/model"\nopenrouter_provider = "nebius/fp4"\n', "OPENROUTER_API_KEY=k\n")))
    assert body["model"] == "other/model" and body["provider"]["only"] == ["nebius/fp4"]


def test_openrouter_provider_always_sends_zdr_even_for_a_custom_base_url(root):  # noqa: F811
    url, body = sent(build(provider_settings(root, '[proofread]\nprovider = "openrouter"\nbase_url = "https://gateway.example.com/api"\n', "OPENROUTER_API_KEY=k\n")))
    assert url == "https://gateway.example.com/api/v1/chat/completions"
    assert body["provider"] == {"zdr": True}


def test_openai_compatible_on_openrouter_uses_the_fixed_provider(root):  # noqa: F811
    config = '[proofread]\nprovider = "openai_compatible"\nmodel = "m/x"\nbase_url = "https://openrouter.ai/api"\nopenrouter_provider = "river"\n'
    url, body = sent(build(provider_settings(root, config)))
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert body["provider"] == {"zdr": True, "only": ["river"], "allow_fallbacks": False}


def test_other_openai_compatible_servers_ignore_the_fixed_provider(root):  # noqa: F811
    config = '[proofread]\nprovider = "openai_compatible"\nmodel = "m/x"\nbase_url = "http://127.0.0.1:8000"\nopenrouter_provider = "river"\n'
    _, body = sent(build(provider_settings(root, config)))
    assert "provider" not in body


# ---- key selection ------------------------------------------------------------------------

def key_of(root, secrets):  # noqa: F811
    return build(provider_settings(root, '[proofread]\nprovider = "openrouter"\n', secrets)).key


def test_openrouter_key_is_preferred_over_the_generic_one(root):  # noqa: F811
    assert key_of(root, "OPENROUTER_API_KEY=or-key\nOPENAI_COMPAT_API_KEY=generic\n") == "or-key"


def test_openrouter_falls_back_to_the_generic_key(root):  # noqa: F811
    assert key_of(root, "OPENAI_COMPAT_API_KEY=generic\n") == "generic"


def test_openrouter_without_any_key(root):  # noqa: F811
    provider = build(provider_settings(root, '[proofread]\nprovider = "openrouter"\n'))
    assert provider.key == "" and provider.probe() is False
    provider.close()


def test_other_openai_compatible_servers_stay_available_without_a_key():
    provider = OpenAICompatibleProvider("m", 8.0, "", "http://127.0.0.1:8000")
    assert provider.probe() is True
    provider.close()


# ---- CLI: keys set openrouter -------------------------------------------------------------

def test_cli_keys_set_openrouter(root, monkeypatch):  # noqa: F811
    from viska_server.cli import main

    monkeypatch.setattr("viska_server.cli.getpass.getpass", lambda prompt="": "sk-or-test")
    assert main(["keys", "set", "openrouter"]) == 0
    text = (root / "etc/viska-server/secrets.env").read_text()
    assert "OPENROUTER_API_KEY=sk-or-test\n" in text and f"VISKA_SERVER_TOKEN={TOKEN}" in text
    write_config(root, '[proofread]\nprovider = "openrouter"\n')
    assert Settings.load().openrouter_api_key == "sk-or-test"


def test_cli_keys_set_still_handles_the_other_providers(root, monkeypatch):  # noqa: F811
    from viska_server.cli import main

    monkeypatch.setattr("viska_server.cli.getpass.getpass", lambda prompt="": "other")
    assert main(["keys", "set", "openai"]) == 0
    assert "OPENAI_COMPAT_API_KEY=other\n" in (root / "etc/viska-server/secrets.env").read_text()


# ---- the ZDR error ------------------------------------------------------------------------

ZDR_BODY = {"error": {"message": "No endpoints found matching your data policy (Zero data retention). Configure: https://openrouter.ai/settings/privacy", "code": 404}}


@pytest.mark.parametrize("status", [404, 400])
def test_no_zdr_endpoint_is_logged_clearly_and_fails_the_proofread(root, caplog, status):  # noqa: F811
    provider = build(provider_settings(root, '[proofread]\nprovider = "openrouter"\nopenrouter_provider = "river"\n', "OPENROUTER_API_KEY=sk-or-secret\n"))
    mock(provider, lambda request: httpx.Response(status, json=ZDR_BODY))
    with caplog.at_level(logging.WARNING, logger="viska_server.proofread.openai_compat"), pytest.raises(ProofreadFailed, match=f"HTTP {status}"):
        provider.proofread("hemlig text om hälsa", "sv")
    provider.close()
    message = " ".join(record.getMessage() for record in caplog.records)
    assert "no zero-data-retention endpoint" in message and "provider river" in message
    assert "sk-or-secret" not in message and "hemlig" not in message and "privacy" not in message


def test_other_errors_do_not_claim_a_zdr_problem(root, caplog):  # noqa: F811
    provider = build(provider_settings(root, '[proofread]\nprovider = "openrouter"\n', "OPENROUTER_API_KEY=k\n"))
    mock(provider, lambda request: httpx.Response(401, json={"error": {"message": "No auth"}}))
    with caplog.at_level(logging.WARNING), pytest.raises(ProofreadFailed):
        provider.proofread("hej", "sv")
    provider.close()
    assert "zero-data-retention" not in caplog.text


def test_dictation_falls_back_to_the_raw_transcript_on_the_zdr_error(root):  # noqa: F811
    loaded = replace(provider_settings(root, '[proofread]\nprovider = "openrouter"\nopenrouter_provider = "river"\n', "OPENROUTER_API_KEY=k\n"), token=TOKEN, languages={"sv": "kb-whisper-medium-ct2", "en": "whisper-medium-en-ct2", "auto": ""})
    provider = build(loaded)
    mock(provider, lambda request: httpx.Response(404, json=ZDR_BODY))
    from unittest.mock import patch
    with patch("viska_server.app.installed", lambda _k: True), patch("viska_server.scheduler.installed", lambda _k: True):
        import numpy as np
        with TestClient(create_app(loaded, Scheduler(loaded, factory=FakeEngine), provider, control_socket=False)) as http, http.websocket_connect("/v1/dictate", headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            ws.send_json({"type": "start", "lang": "sv", "proofread": "intuitive"})
            ws.receive_json()
            ws.send_bytes(np.zeros(16000, dtype="<i2").tobytes())
            ws.send_json({"type": "end"})
            result = ws.receive_json()
    assert result["warning"] == "proofread_failed" and result["text"] == result["raw"] and not result["proofread_applied"]


# ---- status (control) and health ----------------------------------------------------------

def test_control_status_shows_provider_model_and_fixed_provider_but_no_key():
    from viska_server.control import Control

    cfg = replace(Settings(token=TOKEN, openrouter_api_key="sk-or-secret"), proofread=Settings().proofread | {"provider": "openrouter", "openrouter_provider": "river"})
    status = Control(Scheduler(cfg, factory=FakeEngine)).status()
    proof = status["proofread"]
    assert (proof["provider"], proof["model"], proof["openrouter_provider"]) == ("openrouter", "moonshotai/kimi-k3", "river")
    assert "sk-or-secret" not in json.dumps(status)


def test_status_text_for_openrouter_and_its_key_hint():
    from viska_server.cli import format_status

    base = {"version": "x", "uptime": 5, "device": "cpu", "compute_type": "int8", "sessions": 0, "sessions_total": 0, "queue_depth": 0, "models": {}, "vram": {"free_mb": None, "total_mb": None}, "gpu_budget_mb": 0, "reserve_mb": 0, "languages": {}, "limits": {"max_audio_seconds": 60, "idle_timeout_seconds": 30, "progressive": True}, "errors_total": 0, "recent_errors": [], "updates": {"mode": "auto", "last_check": None, "result": None}}
    proof = {"provider": "openrouter", "model": "moonshotai/kimi-k3", "openrouter_provider": "river", "timeout_seconds": 8.0, "max_timeout_seconds": 120.0}
    text = format_status(base | {"proofread": proof | {"available": False, "reason": "no_api_key"}})
    assert "openrouter / moonshotai/kimi-k3 via river: unavailable: no API key: run sudo viska-server keys set openrouter" in text
    assert "keys set ollama" not in text
    assert "available" in format_status(base | {"proofread": proof | {"available": True, "reason": None}})


def health(cfg, provider=None):
    with patch_installed(), TestClient(create_app(cfg, Scheduler(cfg, factory=FakeEngine), provider or FakeProvider(), control_socket=False)) as http:
        return http.get("/health").json()


def patch_installed():
    from contextlib import ExitStack
    from unittest.mock import patch

    stack = ExitStack()
    stack.enter_context(patch("viska_server.app.installed", lambda _k: True))
    stack.enter_context(patch("viska_server.scheduler.installed", lambda _k: True))
    return stack


def test_health_shows_openrouter_provider_model_and_fixed_provider_without_secrets():
    cfg = replace(Settings(token=TOKEN, openrouter_api_key="sk-or-secret"), proofread=Settings().proofread | {"provider": "openrouter", "openrouter_provider": "river"})
    data = health(cfg)
    assert data["proofread_provider"] == {"provider": "openrouter", "model": "moonshotai/kimi-k3", "openrouter_provider": "river"}
    assert "sk-or-secret" not in json.dumps(data)


def test_health_reports_a_missing_openrouter_key():
    cfg = replace(Settings(token=TOKEN), proofread=Settings().proofread | {"provider": "openrouter"})
    data = health(cfg, provider=type("P", (FakeProvider,), {"probe": lambda self: False})())
    assert data["proofread"] is False and data["proofread_reason"] == "no_api_key"


def test_health_is_unchanged_for_other_providers():
    assert "proofread_provider" not in health(Settings(token=TOKEN))


# ---- reasoning off -------------------------------------------------------------------------

def _ok(body_log):
    def handler(request):
        body_log.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Fixed."}}]})
    return handler


def test_openrouter_switches_reasoning_off():
    from viska_server.proofread.openai_compat import OpenAICompatibleProvider
    provider = OpenAICompatibleProvider("moonshotai/kimi-k3", 8.0, "k", "https://openrouter.ai/api/v1", openrouter=True)
    seen: list[dict] = []
    mock(provider, _ok(seen))
    provider.request([{"role": "user", "content": "hej"}])
    assert seen[0]["reasoning"] == {"enabled": False}


def test_mandatory_reasoning_is_retried_once_with_low_effort():
    from viska_server.proofread.openai_compat import OpenAICompatibleProvider
    provider = OpenAICompatibleProvider("x/y", 8.0, "k", "https://openrouter.ai/api/v1", openrouter=True)
    seen: list[dict] = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        if body["reasoning"] == {"enabled": False}:
            return httpx.Response(400, json={"error": {"message": "Reasoning is mandatory for this endpoint and cannot be disabled."}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "Fixed."}}]})

    mock(provider, handler)
    assert provider.request([{"role": "user", "content": "hej"}]) == "Fixed."
    assert [b["reasoning"] for b in seen] == [{"enabled": False}, {"effort": "low", "exclude": True}]


def test_plain_openai_compatible_server_gets_no_reasoning_field():
    from viska_server.proofread.openai_compat import OpenAICompatibleProvider
    provider = OpenAICompatibleProvider("local", 8.0, "", "http://127.0.0.1:8000")
    seen: list[dict] = []
    mock(provider, _ok(seen))
    provider.request([{"role": "user", "content": "hej"}])
    assert "reasoning" not in seen[0]
