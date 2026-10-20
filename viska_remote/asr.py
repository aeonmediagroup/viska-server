"""Resident faster-whisper model: loaded and warmed up once, in the background."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Protocol

import numpy as np

from .config import Settings
from .textclean import join_segments

log = logging.getLogger("viska_remote.asr")

SAMPLE_RATE = 16000


class ASR(Protocol):
    """What the app needs from an engine (tests inject a fake)."""

    ready: bool
    error: str | None
    device: str
    compute_type: str

    def start_loading(self) -> None: ...

    async def transcribe(self, audio: np.ndarray, language: str | None) -> str: ...


def pcm16_to_float32(data: bytes | bytearray) -> np.ndarray:
    """PCM16 little-endian -> float32 in [-1, 1). A trailing odd byte is dropped."""
    usable = len(data) - (len(data) % 2)
    samples = np.frombuffer(bytes(data[:usable]), dtype="<i2")
    return samples.astype(np.float32) / 32768.0


class WhisperASR:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._model: Any = None
        self._lock: asyncio.Lock | None = None
        self._thread: threading.Thread | None = None
        self.ready = False
        self.error: str | None = None
        self.device = settings.device
        self.compute_type = settings.compute_type or "auto"

    # -- loading -----------------------------------------------------------
    def start_loading(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._load, name="asr-load", daemon=True)
        self._thread.start()

    def _resolve_device(self) -> str:
        if self._settings.device != "auto":
            return self._settings.device
        try:
            import ctranslate2

            return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            return "cpu"

    def _load(self) -> None:
        s = self._settings
        t0 = time.monotonic()
        try:
            from faster_whisper import WhisperModel

            device = self._resolve_device()
            compute = s.resolved_compute_type(device)
            self.device, self.compute_type = device, compute
            log.info("loading model=%s device=%s compute_type=%s", s.model_name, device, compute)
            kwargs: dict[str, Any] = {"device": device, "compute_type": compute}
            if s.model_dir:
                kwargs["download_root"] = s.model_dir
            if s.model_revision:
                kwargs["revision"] = s.model_revision
            self._model = WhisperModel(s.model, **kwargs)
            t1 = time.monotonic()
            # Warm-up: one real decode so CUDA kernels/cuDNN are initialised.
            # VAD off, otherwise silence never reaches the decoder.
            rng = np.random.default_rng(0)
            noise = (rng.standard_normal(SAMPLE_RATE * 2) * 0.01).astype(np.float32)
            segs, _ = self._model.transcribe(
                noise, language="sv", beam_size=5, condition_on_previous_text=False,
                vad_filter=False,
            )
            list(segs)
            self.ready = True
            log.info("model ready load_ms=%d warmup_ms=%d",
                     (t1 - t0) * 1000, (time.monotonic() - t1) * 1000)
        except Exception as exc:  # noqa: BLE001 - reported via /health
            self.error = f"{type(exc).__name__}: {exc}"
            log.error("model load failed: %s", self.error)

    # -- inference ---------------------------------------------------------
    def _run(self, audio: np.ndarray, language: str | None) -> str:
        # Same parameters as Viska's FasterWhisperEngine, plus vad_filter.
        raw_segments, _info = self._model.transcribe(
            audio.astype(np.float32, copy=False),
            language=language,
            beam_size=5,
            condition_on_previous_text=False,
            vad_filter=True,
        )
        return join_segments([str(seg.text).strip() for seg in raw_segments])

    async def transcribe(self, audio: np.ndarray, language: str | None) -> str:
        if not self.ready:
            raise RuntimeError("model not ready")
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:  # single-flight: one decode on the GPU at a time
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, self._run, audio, language)
