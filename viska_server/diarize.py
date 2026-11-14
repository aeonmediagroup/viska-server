# Synced from desktop/src/viska/core/diarize.py — do not edit here.
"""Qt-free, server-independent speaker diarization for 16 kHz mono audio."""

from __future__ import annotations

import hashlib
import os
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

SEGMENTATION_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
SEGMENTATION_SHA256 = "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488"
SEGMENTATION_SIZE = 6958444
SEGMENTATION_MODEL_SIZE = 1540506
SEGMENTATION_MODEL_SHA256 = "d582f4b4c6b48205de7e0643c57df0df5615a3c176189be3fc461e9d18827b5d"
# Speaker embedding: NVIDIA NeMo TitaNet Small (Apache-2.0 via the NeMo Toolkit licence, as
# stated on its NGC model card). Measured 2026-11-14 on 5-minute conversations of 3-4 real
# Swedish Riksdag voices (rixvox dev), speaker accuracy over speech frames with automatic
# speaker count: TitaNet Small 94.9 % at threshold 0.9 (count right 4/6), TitaNet Large
# 86.6 %, WeSpeaker ResNet34-LM 84.4 % at its best threshold, CAM++ variants about 45 %.
# Giving sherpa-onnx the true speaker count lowered accuracy to 73 %, so the UI does not ask.
EMBEDDING_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/nemo_en_titanet_small.onnx"
EMBEDDING_SHA256 = "ad4a1802485d8b34c722d2a9d04249662f2ece5d28a7a039063ca22f515a789e"
EMBEDDING_SIZE = 40257283
EMBEDDING_MODEL = "nemo_en_titanet_small.onnx"
CLUSTER_THRESHOLD = 0.9


@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    speaker: int


Segment = tuple[float, float, int, str]


def _download(
    url: str,
    size: int,
    digest: str,
    destination: Path,
    progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> None:
    if cancelled and cancelled():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.stat().st_size == size and _sha(destination) == digest:
        return
    path: Path | None = None
    try:
        with NamedTemporaryFile(dir=destination.parent, prefix=".download-", delete=False) as temp:
            path = Path(temp.name)
            # httpx carries its own CA bundle (certifi); urllib in a frozen Windows or macOS
            # app has no usable trust store and fails certificate verification.
            import httpx

            with httpx.stream("GET", url, timeout=120, follow_redirects=True) as response:
                response.raise_for_status()
                remaining = size
                checksum = hashlib.sha256()
                for chunk in response.iter_bytes(1048576):
                    if cancelled and cancelled():
                        return
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("model download exceeds expected size")
                    checksum.update(chunk)
                    temp.write(chunk)
                    if progress:
                        progress((size - remaining) / size)
            if remaining or checksum.hexdigest() != digest:
                raise ValueError("model download checksum or size mismatch")
        os.replace(path, destination)
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


def _sha(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1048576):
            checksum.update(chunk)
    return checksum.hexdigest()


def ensure_models(
    models_dir: Path,
    progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[Path, Path]:
    """Verify pinned assets and atomically install the selected ONNX files."""
    segmentation = models_dir / "pyannote-segmentation-3.0.onnx"
    embedding = models_dir / EMBEDDING_MODEL
    _download(
        EMBEDDING_URL,
        EMBEDDING_SIZE,
        EMBEDDING_SHA256,
        embedding,
        lambda value: progress(value * 0.75) if progress else None,
        cancelled,
    )
    if cancelled and cancelled():
        return segmentation, embedding
    if not (
        segmentation.is_file()
        and segmentation.stat().st_size == SEGMENTATION_MODEL_SIZE
        and _sha(segmentation) == SEGMENTATION_MODEL_SHA256
    ):
        archive = models_dir / "pyannote-segmentation-3.0.tar.bz2"
        _download(
            SEGMENTATION_URL,
            SEGMENTATION_SIZE,
            SEGMENTATION_SHA256,
            archive,
            lambda value: progress(0.75 + value * 0.25) if progress else None,
            cancelled,
        )
        if cancelled and cancelled():
            return segmentation, embedding
        temporary: Path | None = None
        try:
            with tarfile.open(archive, "r:bz2") as tar:
                member = tar.getmember("sherpa-onnx-pyannote-segmentation-3-0/model.int8.onnx")
                if not member.isfile() or member.size > 100_000_000:
                    raise ValueError("invalid segmentation model")
                stream = tar.extractfile(member)
                if stream is None:
                    raise ValueError("missing segmentation model")
                with NamedTemporaryFile(dir=models_dir, prefix=".model-", delete=False) as output:
                    temporary = Path(output.name)
                    while chunk := stream.read(1048576):
                        output.write(chunk)
                if (
                    temporary.stat().st_size != SEGMENTATION_MODEL_SIZE
                    or _sha(temporary) != SEGMENTATION_MODEL_SHA256
                ):
                    raise ValueError("invalid extracted model checksum")
                os.replace(temporary, segmentation)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    if progress:
        progress(1.0)
    return segmentation, embedding


def diarize(
    audio: np.ndarray,
    num_speakers: int | None = None,
    *,
    threads: int,
    models_dir: Path,
    progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    model_progress: Callable[[float], None] | None = None,
    embedding_model: str = EMBEDDING_MODEL,
    cluster_threshold: float = CLUSTER_THRESHOLD,
) -> list[Turn]:
    """Return turns in first-heard speaker order; callback fractions are in [0, 1]."""
    if audio.ndim != 1 or audio.dtype != np.float32 or threads < 1:
        raise ValueError("expected mono float32 samples and positive thread count")
    if num_speakers is not None and not 1 <= num_speakers <= 10:
        raise ValueError("num_speakers must be between 1 and 10")
    if cancelled and cancelled():
        return []
    import sherpa_onnx

    segmentation, embedding = ensure_models(models_dir, model_progress, cancelled)
    if cancelled and cancelled():
        return []
    embedding = models_dir / embedding_model
    if embedding_model != EMBEDDING_MODEL and not embedding.is_file():
        raise ValueError("embedding model is not installed")
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(segmentation), window_shift_ratio=0.1
            )
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(embedding), num_threads=threads
        ),
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=num_speakers if num_speakers is not None else -1,
            threshold=cluster_threshold,
        ),
        min_duration_on=0.3,
        min_duration_off=0.5,
    )
    if not config.validate():
        raise RuntimeError("invalid diarization models")
    engine = sherpa_onnx.OfflineSpeakerDiarization(config)

    def callback(done: int, total: int) -> int:
        if progress and total:
            progress(min(1.0, done / total))
        return 1 if cancelled and cancelled() else 0

    result = engine.process(np.ascontiguousarray(audio), callback=callback).sort_by_start_time()
    if cancelled and cancelled():
        return []
    speakers: dict[int, int] = {}
    turns = []
    for turn in result:
        speaker = int(turn.speaker)
        turns.append(
            Turn(
                float(turn.start), float(turn.end), speakers.setdefault(speaker, len(speakers) + 1)
            )
        )
    if progress:
        progress(1.0)
    return turns


def assign_speakers(segments: list[tuple[float, float, str]], turns: list[Turn]) -> list[Segment]:
    """Use greatest overlap, or the temporally nearest turn for silence gaps."""
    assigned = []
    for start, end, text in segments:
        if not turns:
            assigned.append((start, end, 1, text))
            continue

        def overlap(turn: Turn, start: float = start, end: float = end) -> float:
            return max(0.0, min(end, turn.end) - max(start, turn.start))

        winner = max(turns, key=overlap)
        if overlap(winner) == 0:
            winner = min(
                turns, key=lambda turn: (max(turn.start - end, start - turn.end, 0), turn.start)
            )
        assigned.append((start, end, winner.speaker, text))
    return assigned


def merge_consecutive(segments: list[Segment]) -> list[Segment]:
    merged: list[Segment] = []
    for start, end, speaker, text in segments:
        if merged and merged[-1][2] == speaker:
            previous = merged[-1]
            merged[-1] = (previous[0], end, speaker, f"{previous[3]} {text}".strip())
        else:
            merged.append((start, end, speaker, text))
    return merged


def _clock(seconds: float, separator: str = ":") -> str:
    ms = max(0, round(seconds * 1000))
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    secs, ms = divmod(ms, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02}{separator}{ms:03}"


def to_text(
    segments: list[Segment], speaker_label: str = "Speaker", *, show_speakers: bool = True
) -> str:
    return "\n".join(
        f"[{_clock(start)[:8]}] "
        f"{speaker_label + ' ' + str(speaker) + ': ' if show_speakers else ''}{text}"
        for start, _, speaker, text in segments
    )


def _line(speaker: int, text: str, speaker_label: str, show_speakers: bool) -> str:
    return f"{speaker_label} {speaker}: {text}" if show_speakers else text


def to_srt(
    segments: list[Segment], speaker_label: str = "Speaker", *, show_speakers: bool = True
) -> str:
    return "\n\n".join(
        f"{index}\n{_clock(start, ',')} --> {_clock(end, ',')}\n"
        f"{_line(speaker, text, speaker_label, show_speakers)}"
        for index, (start, end, speaker, text) in enumerate(segments, 1)
    )


def to_vtt(
    segments: list[Segment], speaker_label: str = "Speaker", *, show_speakers: bool = True
) -> str:
    return "WEBVTT\n\n" + "\n\n".join(
        f"{_clock(start, '.')} --> {_clock(end, '.')}\n"
        f"{_line(speaker, text, speaker_label, show_speakers)}"
        for start, end, speaker, text in segments
    )
