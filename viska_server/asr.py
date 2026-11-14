"""Lazy faster-whisper wrapper; every call including generator iteration is synchronous."""
from __future__ import annotations

import logging
from typing import Any

import numpy as np

from .textclean import join_segments

SAMPLE_RATE = 16000
log = logging.getLogger(__name__)


def pcm16_to_float32(data: bytes | bytearray) -> np.ndarray:
    usable = len(data) - len(data) % 2
    return np.frombuffer(bytes(data[:usable]), dtype="<i2").astype(np.float32) / 32768.0


def resolve_device(configured: str) -> str:
    if configured != "auto":
        return "cuda" if configured == "rocm" else configured
    try:
        import ctranslate2  # type: ignore[import-untyped]
        return "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
    except ImportError:
        return "cpu"


class WhisperEngine:
    def __init__(self, path: str, device: str, compute_type: str = "auto", gpu_index: int = 0):
        self.device = resolve_device(device)
        self.compute_type = "int8" if self.device == "cpu" and compute_type == "auto" else compute_type
        options = (["int8_float16", "float16", "int8"] if self.device == "cuda" else ["int8"]) if self.compute_type == "auto" else [self.compute_type]
        from faster_whisper import WhisperModel  # type: ignore[import-untyped]
        failure: Exception | None = None
        for option in options:
            try:
                self.model: Any = WhisperModel(path, device=self.device, device_index=gpu_index, compute_type=option)
                self.compute_type = option
                break
            except (RuntimeError, ValueError) as exc:
                failure = exc
                log.warning("compute_type_fallback type=%s", option)
        else:
            raise RuntimeError("unable to load CT2 model") from failure

    @property
    def model_is_loaded(self) -> bool:
        return bool(self.model.model.model_is_loaded)

    def park(self) -> None:
        self.model.model.unload_model(to_cpu=True)
        if self.model_is_loaded:
            raise RuntimeError("park failed")

    def unload(self) -> None:
        model = self.model
        model.model.unload_model()
        self.model = None

    def restore(self) -> None:
        self.model.model.load_model()
        if not self.model_is_loaded:
            raise RuntimeError("restore failed")

    def transcribe(self, audio: np.ndarray, language: str | None, initial_prompt: str = "", vad_filter: bool = True) -> str:
        segments, _ = self.model.transcribe(audio, language=language, beam_size=5, condition_on_previous_text=False, vad_filter=vad_filter, initial_prompt=initial_prompt or None)
        try:
            return join_segments([str(segment.text).strip() for segment in segments])
        finally:
            closer = getattr(segments, "close", None)
            if closer:
                closer()

    def transcribe_segments(self, audio: np.ndarray, language: str | None) -> list[tuple[float, float, str]]:
        """Transcribe a meeting chunk without carrying context across utterances."""
        from .textclean import _is_junk, _strip_edge_sentences, strip_non_speech

        source, _ = self.model.transcribe(audio, language=language, beam_size=5,
                                          vad_filter=True, condition_on_previous_text=False)
        try:
            segments = [(float(part.start), float(part.end), str(part.text).strip()) for part in source]
        finally:
            closer = getattr(source, "close", None)
            if closer:
                closer()
        while segments and _is_junk(segments[0][2]):
            segments.pop(0)
        while segments and _is_junk(segments[-1][2]):
            segments.pop()
        if segments:
            a, b, text = segments[0]
            segments[0] = (a, b, _strip_edge_sentences(text, leading=True))
            a, b, text = segments[-1]
            segments[-1] = (a, b, _strip_edge_sentences(text, leading=False))
        return [(a, b, strip_non_speech(text)) for a, b, text in segments if not _is_junk(text)]
