from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from viska_remote.app import create_app
from viska_remote.config import Settings
from viska_remote.proofread import ProofreadFailed, ProofreadTimeout

TOKEN = "test-token-0123456789abcdef"


class FakeASR:
    def __init__(self, text="hej världen eh det här är ett test", ready=True):
        self.ready = ready
        self.error = None
        self.device = "cpu"
        self.compute_type = "int8"
        self.text = text
        self.calls: list[tuple[int, str | None]] = []

    def start_loading(self):
        pass

    async def transcribe(self, audio: np.ndarray, language):
        assert audio.dtype == np.float32
        self.calls.append((len(audio), language))
        return self.text


class FakeProofreader:
    def __init__(self, available=True, mode="ok"):
        self.available = available
        self.mode = mode  # ok | timeout | fail
        self.calls: list[tuple[str, str]] = []

    async def proofread(self, text, language, timeout):
        self.calls.append((text, language))
        if self.mode == "timeout":
            raise ProofreadTimeout()
        if self.mode == "fail":
            raise ProofreadFailed("boom")
        return "Hej världen, det här är ett test."


@pytest.fixture
def settings():
    return Settings(token=TOKEN, ollama_api_key="k", idle_timeout=2.0)


@pytest.fixture
def asr():
    return FakeASR()


@pytest.fixture
def proof():
    return FakeProofreader()


@pytest.fixture
def client(settings, asr, proof):
    with TestClient(create_app(settings, asr, proof)) as c:
        yield c


@pytest.fixture
def auth():
    return {"Authorization": f"Bearer {TOKEN}"}


def pcm(seconds: float, freq=440.0) -> bytes:
    n = int(16000 * seconds)
    t = np.arange(n) / 16000
    return (np.sin(2 * np.pi * freq * t) * 8000).astype("<i2").tobytes()
