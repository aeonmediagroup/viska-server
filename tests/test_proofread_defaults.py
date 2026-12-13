"""Default proofreading model, legacy-default migration, bundled prompt and OpenRouter ZDR."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from viska_server.config import Settings
from viska_server.proofread import build
from viska_server.proofread.base import tidy_ellipses
from viska_server.proofread.ollama import OllamaProvider
from viska_server.proofread.openai_compat import OpenAICompatibleProvider

TOKEN = "a" * 40
VENDOR = Path(__file__).resolve().parents[1] / "viska_server/vendor/prompts"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    (tmp_path / "var/lib/viska-server").mkdir(parents=True)
    return tmp_path


def write_config(root, body: str) -> Path:
    path = root / "etc/viska-server/config.toml"
    path.write_text("schema = 1\n" + body)
    return path


def mock(provider, handler) -> None:
    provider.client = httpx.Client(transport=httpx.MockTransport(handler))


# ---- default model and migration ----------------------------------------------------------

def test_ollama_cloud_default_is_kimi_and_local_keeps_gemma():
    assert OllamaProvider(True, "", 8.0).model == "kimi-k3"
    assert OllamaProvider(False, "", 8.0).model == "gemma4"
    assert build(Settings(token=TOKEN)).model == "kimi-k3"


@pytest.mark.parametrize("legacy", ["deepseek-v4.1-flash:1017", "deepseek-v4.1-flash"])
def test_config_naming_the_old_default_gets_kimi_without_rewriting_the_file(root, legacy):
    path = write_config(root, f'[proofread]\nprovider = "ollama_cloud"\nmodel = "{legacy}"\n')
    before = path.read_text()
    settings = Settings.load()
    assert settings.proofread["model"] == "kimi-k3"
    assert build(settings).model == "kimi-k3"
    assert path.read_text() == before


@pytest.mark.parametrize(
    ("body", "model"),
    [
        ('[proofread]\nprovider = "ollama_cloud"\nmodel = "glm-5.4"\n', "glm-5.4"),
        ('[proofread]\nprovider = "ollama_cloud"\nmodel = "deepseek-v4.1-flash:2000"\n', "deepseek-v4.1-flash:2000"),
        ('[proofread]\nprovider = "ollama_local"\nmodel = "deepseek-v4.1-flash:1017"\n', "deepseek-v4.1-flash:1017"),
        ('[proofread]\nprovider = "openai_compatible"\nbase_url = "http://x"\nmodel = "deepseek-v4.1-flash"\n', "deepseek-v4.1-flash"),
        ('[proofread]\nprovider = "ollama_cloud"\n', ""),
    ],
)
def test_other_explicit_models_are_left_alone(root, body, model):
    write_config(root, body)
    assert Settings.load().proofread["model"] == model


# ---- bundled prompt -----------------------------------------------------------------------

@pytest.mark.parametrize("lang", ["sv", "en"])
def test_bundled_prompt_files_keep_their_keys_and_a_trimmed_intuitive_prompt(lang):
    data = json.loads((VENDOR / f"{lang}.json").read_text(encoding="utf-8"))
    assert data["intuitive"] == data["intuitive"].strip() and len(data["intuitive"]) > 4000
    assert list(data) == ["grammar", "intuitive", "frame", "vocabulary", "style_chat", "style_email", "style_notes", "command"]


# ---- hesitation dots ----------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Vi får väl se...", "Vi får väl se."),
        ("Jag tänkte... Mötet flyttas.", "Jag tänkte. Mötet flyttas."),
        ("har du… hunnit läsa den?", "har du hunnit läsa den?"),
        ("Klart?...", "Klart?"),
        ("Rad ett...\nRad två", "Rad ett.\nRad två"),
        ("Se src/...", "Se src/..."),
        ("Inga punkter här.", "Inga punkter här."),
    ],
)
def test_tidy_ellipses(raw, expected):
    assert tidy_ellipses(raw) == expected


def ollama_answer(content: str):
    return lambda request: httpx.Response(200, json={"message": {"content": content}})


def test_tidy_runs_only_for_the_bundled_prompt(root):
    provider = OllamaProvider(True, "", 8.0, "key")
    mock(provider, ollama_answer("Vi får väl se..."))
    assert provider.proofread("vi får väl se", "sv") == ("Vi får väl se.", "default")
    assert provider.proofread("vi får väl se", "sv", "Mitt eget stilval") == ("Vi får väl se...", "client")
    prompts = root / "etc/viska-server/prompts"
    prompts.mkdir()
    (prompts / "sv.txt").write_text("Serverns egen prompt")
    assert provider.proofread("vi får väl se", "sv", None) == ("Vi får väl se...", "server")
    provider.close()


# ---- OpenRouter zero data retention -------------------------------------------------------

def request_body(base_url: str) -> dict:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ok."}}]})

    provider = OpenAICompatibleProvider("some/model", 8.0, "key", base_url)
    mock(provider, handler)
    assert provider.proofread("hej", "sv")[0] == "Ok."
    provider.close()
    return seen[0]


@pytest.mark.parametrize("base_url", ["https://openrouter.ai/api", "https://OpenRouter.ai/api/", "https://eu.openrouter.ai/api"])
def test_openrouter_requests_ask_for_zero_data_retention(base_url):
    body = request_body(base_url)
    assert body["provider"] == {"zdr": True}
    assert body["model"] == "some/model" and body["temperature"] == 0


@pytest.mark.parametrize("base_url", ["http://127.0.0.1:8000", "https://api.example.com", "https://notopenrouter.ai.example.com"])
def test_other_openai_compatible_servers_get_no_provider_field(base_url):
    assert "provider" not in request_body(base_url)
