"""Sample-exact VAD segmentation for opt-in incremental transcription."""
from __future__ import annotations

from collections.abc import Callable
from itertools import pairwise

import numpy as np

from .asr import SAMPLE_RATE


def speech_intervals(audio: np.ndarray) -> list[dict[str, int]]:
    from faster_whisper.vad import get_speech_timestamps  # type: ignore[import-untyped]
    return list(get_speech_timestamps(audio, sampling_rate=SAMPLE_RATE, min_silence_duration_ms=200, speech_pad_ms=0))


class Segmenter:
    def __init__(self, vad: Callable[[np.ndarray], list[dict[str, int]]] = speech_intervals):
        self.vad = vad
        self.unprocessed = np.empty(0, dtype=np.float32)

    def push(self, audio: np.ndarray) -> list[tuple[np.ndarray, bool]]:
        self.unprocessed = np.concatenate((self.unprocessed, audio))
        output: list[tuple[np.ndarray, bool]] = []
        while len(self.unprocessed) >= 15 * SAMPLE_RATE:
            size = len(self.unprocessed)
            intervals = self.vad(self.unprocessed)
            silences = [(a["end"], b["start"]) for a, b in pairwise(intervals)]
            if intervals and intervals[-1]["end"] < size:
                silences.append((intervals[-1]["end"], size))
            if not intervals:
                silences.append((0, size))
            after = [(a, b) for a, b in silences if a >= 15 * SAMPLE_RATE and b - a >= 0.6 * SAMPLE_RATE]
            if after:
                cut, reset = after[0][1], after[0][1] - after[0][0] >= 3 * SAMPLE_RATE
            elif size >= 30 * SAMPLE_RATE:
                candidates = [(a, b) for a, b in silences if 20 * SAMPLE_RATE <= a <= 30 * SAMPLE_RATE]
                cut = max(candidates, key=lambda item: item[1] - item[0])[1] if candidates else 30 * SAMPLE_RATE
                reset = False
            else:
                break
            if cut <= 0:
                break
            output.append((self.unprocessed[:cut], reset))
            self.unprocessed = self.unprocessed[cut:]
        return output

    def tail(self) -> np.ndarray:
        tail, self.unprocessed = self.unprocessed, np.empty(0, dtype=np.float32)
        return tail
