from __future__ import annotations

import json

import httpx
import pytest

from viska_remote import proofread as pf


def make(handler, key="k"):
    return pf.OllamaCloudProofreader(key, "deepseek-v4.1-flash", "https://x/api/chat",
                                     transport=httpx.MockTransport(handler))


async def test_request_shape_and_cleaning():
    seen = {}

    def handler(req: httpx.Request):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"message": {"content": "<dictation>\nHej.\n</dictation>"}})

    p = make(handler)
    assert await p.proofread("hej eh", "sv", 2.0) == "Hej."
    b = seen["body"]
    assert seen["auth"] == "Bearer k"
    assert b["stream"] is False and b["think"] is False and b["options"] == {"temperature": 0}
    assert b["model"] == "deepseek-v4.1-flash"
    assert b["messages"][1] == {"role": "user", "content": "<dictation>\nhej eh\n</dictation>"}
    sys = b["messages"][0]["content"]
    assert sys.startswith("Du redigerar text") and "<dictation>" in sys.split("\n\n")[-1]


async def test_http_error_is_failed():
    p = make(lambda r: httpx.Response(500, text="secret dictated text"))
    with pytest.raises(pf.ProofreadFailed) as exc:
        await p.proofread("x", "sv", 2.0)
    assert "secret" not in str(exc.value)


async def test_timeout(monkeypatch):
    import asyncio

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    p = pf.OllamaCloudProofreader("k", transport=httpx.MockTransport(slow))
    with pytest.raises(pf.ProofreadTimeout):
        await p.proofread("x", "sv", 0.1)


async def test_empty_response_is_failed():
    p = make(lambda r: httpx.Response(200, json={"message": {"content": "  "}}))
    with pytest.raises(pf.ProofreadFailed):
        await p.proofread("x", "sv", 2.0)


def test_unavailable_without_key():
    assert make(lambda r: None, key="").available is False


def test_prompt_source_and_no_qt():
    import sys
    assert pf.PROMPT_SOURCE in ("viska", "vendored")
    assert not any(m.startswith(("PySide6", "PyQt")) for m in sys.modules)
