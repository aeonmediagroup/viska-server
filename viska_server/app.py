"""Viska host protocol over HTTP and WebSocket without network administration."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any

import numpy as np
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.websockets import WebSocketDisconnect

from . import __version__
from .asr import SAMPLE_RATE, pcm16_to_float32, resolve_device
from .catalog import catalog, installed
from .config import STATE, Settings, proofread_model, root_path, uses_openrouter
from .control import Control
from .diarize import assign_speakers, merge_consecutive, to_text
from .diarize import diarize as run_diarize
from .opusstream import OpusStreamDecoder
from .progressive import Segmenter
from .proofread import ProofreadTimeout, build
from .scheduler import NotReady, Resident, Scheduler
from .sdnotify import notify
from .stats import Stats

log = logging.getLogger(__name__)
LANG = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")


def language(value: Any) -> str | None:
    if value is None or value in ("", "auto"):
        return None
    if not isinstance(value, str) or not LANG.fullmatch(value):
        raise ValueError("invalid language")
    return value.split("-")[0].lower()


class MeetingCancelled(Exception):
    """The meeting job was cancelled while it was running."""


class AudioTooLong(ValueError):
    pass


def decode_audio(data: bytes, max_seconds: int = 600) -> np.ndarray:
    # ffmpeg stops decoding after one extra second; stop consuming PCM at the actual limit.
    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0", "-t", str(max_seconds + 1), "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    from threading import Thread

    def feed() -> None:
        try:
            assert process.stdin is not None
            process.stdin.write(data)
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    writer = Thread(target=feed, daemon=True)
    writer.start()
    try:
        assert process.stdout is not None
        limit = max_seconds * SAMPLE_RATE * 4
        pcm = bytearray()
        deadline = time.monotonic() + 120
        import select
        while len(pcm) <= limit:
            if not select.select([process.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                raise subprocess.TimeoutExpired(command, 120)
            chunk = process.stdout.read1(min(65536, limit + 4 - len(pcm)))  # type: ignore[attr-defined]
            if not chunk:
                break
            pcm.extend(chunk)
        if len(pcm) > limit:
            raise AudioTooLong("audio exceeds limit")
        process.stdout.close()
        if process.wait(timeout=max(0, deadline - time.monotonic())):
            raise ValueError("undecodable audio")
        return np.frombuffer(pcm[:len(pcm) // 4 * 4], dtype="<f4").copy()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        writer.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()


def create_app(settings: Settings, scheduler: Scheduler | None = None, provider: Any = None, control_socket: bool = True) -> FastAPI:
    schedule = scheduler or Scheduler(settings)
    current = settings
    proof = provider or build(settings)
    available = False
    io = ThreadPoolExecutor(max_workers=4, thread_name_prefix="viska-io")
    stats = Stats()

    def proof_status() -> dict[str, Any]:
        reason = None if available else "disabled" if not current.proofread["enabled"] else "no_api_key" if (current.proofread["provider"] == "ollama_cloud" and not current.ollama_api_key) or (current.proofread["provider"] == "openrouter" and not (current.openrouter_api_key or current.openai_api_key)) else "unreachable"
        return {"available": available, "reason": reason}

    control = Control(schedule, stats, proof_status)
    failures: dict[str, deque[float]] = defaultdict(deque)
    active = 0
    uploads = 0
    in_flight_proofs: dict[Any, int] = defaultdict(int)
    retired: set[Any] = set()
    segment_tasks: set[asyncio.Task[Any]] = set()
    reload_lock = asyncio.Lock()
    tasks: list[asyncio.Task[Any]] = []
    meetings: dict[str, dict[str, Any]] = {}
    meeting_tasks: dict[str, asyncio.Task[Any]] = {}
    meeting_dir = root_path(STATE) / "meetings"

    def meetings_available() -> bool:
        # Meeting files are decoded with ffmpeg; without it every job would fail.
        if not current.meetings["enabled"] or shutil.which("ffmpeg") is None:
            return False
        try:
            import sherpa_onnx  # noqa: F401
            return True
        except ImportError:
            return False

    def expire_meetings() -> None:
        now = time.monotonic()
        for key, job in list(meetings.items()):
            if job["status"] in ("done", "error", "cancelled") and now - job["updated"] > 3600:
                meetings.pop(key, None)


    async def refresh() -> None:
        nonlocal available
        if not current.proofread["enabled"]:
            available = False
        else:
            try:
                available = bool(await asyncio.get_running_loop().run_in_executor(io, proof.probe))
            except Exception:  # noqa: BLE001 - optional provider failure is not fatal
                available = False

    async def periodic() -> None:
        while True:
            await asyncio.sleep(15)
            await schedule.reap()
            expire_meetings()

    async def availability_loop() -> None:
        while True:
            await asyncio.sleep(30)
            await refresh()

    async def watchdog() -> None:
        while True:
            expected = time.monotonic() + 20
            await asyncio.sleep(20)
            lag = time.monotonic() - expected
            running = schedule.job_started and time.monotonic() - schedule.job_started
            if lag < 5 and (not running or running < max(120, 3 * schedule.job_audio_seconds)):
                notify("WATCHDOG=1")

    async def hourly() -> None:
        while True:
            await asyncio.sleep(3600)
            stats.report(schedule, control.sessions)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        app.state.loop = asyncio.get_running_loop()
        await refresh()
        if control_socket:
            await control.start()
        await schedule.warm_home()
        notify("READY=1")
        tasks.extend(asyncio.create_task(coro()) for coro in (periodic, availability_loop, watchdog, hourly))
        yield
        notify("STOPPING=1")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for job in meetings.values():
            job["cancel"].set()
        if meeting_tasks:
            await asyncio.gather(*meeting_tasks.values(), return_exceptions=True)
        if segment_tasks:
            await asyncio.gather(*segment_tasks, return_exceptions=True)
        if control_socket:
            await control.stop()
        io.shutdown(wait=True, cancel_futures=False)
        proof.close()
        for old in retired:
            old.close()
        schedule.close()

    app = FastAPI(title="Viska Server", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    async def progressive_decode(
        ws: WebSocket, model_id: str, lang: str | None, segment: np.ndarray,
        processed: list[str], session: object, reset: bool, cancelled: asyncio.Event,
    ) -> None:
        if cancelled.is_set():
            return
        previous = "" if reset else " ".join(processed)[-200:]
        text = await schedule.transcribe(model_id, segment, lang, session, previous)
        if cancelled.is_set():
            return
        processed.append(text)
        await ws.send_json({"type": "partial", "seq": len(processed), "text": " ".join(processed).strip()})

    async def reload(new: Settings) -> None:
        nonlocal current, proof, available
        async with reload_lock:
            new_provider = build(new)
            ready = False
            try:
                if new.proofread["enabled"]:
                    try:
                        ready = bool(await asyncio.get_running_loop().run_in_executor(io, new_provider.probe))
                    except Exception:  # noqa: BLE001 - optional provider failure is not fatal
                        log.warning("proofread_probe_failed")
                async with schedule._lock:
                    previous = proof
                    schedule.settings = new
                    current = new
                    proof = new_provider
                    available = ready
                home = new.memory["home_model"]
                if home and installed(home) and schedule.models.get(home, Resident()).state != "gpu":
                    schedule.prefetch(home)
                if in_flight_proofs[previous]:
                    retired.add(previous)
                else:
                    previous.close()
            except BaseException:
                if proof is not new_provider:
                    new_provider.close()
                raise

    app.state.reload = reload
    app.state.control = control
    app.state.scheduler = schedule
    app.state.io = io

    def peer_ip(peer: str | None, forwarded: str | None) -> str:
        # One trusted local proxy appends the rightmost address; earlier values are client-controlled.
        return forwarded.rsplit(",", 1)[-1].strip() if peer == "127.0.0.1" and forwarded else peer or "unknown"

    def authorized(candidate: str | None, peer: str, limit: int) -> tuple[bool, bool]:
        now = time.monotonic()
        attempts = failures[peer]
        while attempts and attempts[0] < now - 60:
            attempts.popleft()
        if len(attempts) > limit:
            return False, True
        if candidate and hmac.compare_digest(candidate, current.token):
            return True, False
        attempts.append(now)
        return False, False

    def bearer(header: str | None) -> str | None:
        return header[7:].strip() if header and header[:7].lower() == "bearer " else None

    def selected(lang: str | None, explicit: str | None = None, config: Settings | None = None) -> str:
        mid = explicit or (config or current).model_for(lang)
        if not mid or mid not in catalog() or not installed(mid):
            raise NotReady("model_not_installed")
        return mid

    def release_provider(chosen_provider: Any) -> None:
        in_flight_proofs[chosen_provider] -= 1
        if not in_flight_proofs[chosen_provider] and chosen_provider in retired:
            retired.remove(chosen_provider)
            chosen_provider.close()

    async def pipeline(audio: np.ndarray, lang: str | None, mode: str, prompt: str | None, config: Settings, session: object | None, raw: str | None = None, model_id: str | None = None, chosen_provider: Any = None, proof_available: bool | None = None, initial_prompt: str = "") -> dict[str, Any]:
        start = time.monotonic()
        ms = len(audio) * 1000 // SAMPLE_RATE
        asr_ms = 0
        if raw is None:
            if ms < 300:
                raw = ""
            else:
                model = selected(lang, model_id, config)
                t = time.monotonic()
                raw = await schedule.transcribe(model, audio, lang, session, initial_prompt)
                asr_ms = int((time.monotonic() - t) * 1000)
        text, warning, source = raw, None, None
        proof_ms = 0
        if mode == "intuitive" and raw:
            if not (available if proof_available is None else proof_available):
                warning = "proofread_unavailable"
            else:
                if prompt and not config.proofread["allow_client_prompt"]:
                    log.info("client_prompt_ignored")
                t = time.monotonic()
                chosen_provider = chosen_provider or proof
                in_flight_proofs[chosen_provider] += 1
                worker = None
                effective = min(config.proofread["max_timeout_seconds"], config.proofread["timeout_seconds"] + len(raw) / 60.0)
                try:
                    worker = asyncio.get_running_loop().run_in_executor(io, chosen_provider.proofread, raw, lang or "sv", prompt, config.proofread["allow_client_prompt"], effective)
                    worker.add_done_callback(lambda _: release_provider(chosen_provider))
                    # The provider's own HTTP timeout is `effective`, so its thread ends about
                    # now; the extra second lets that timeout win and release the worker.
                    text, source = await asyncio.wait_for(asyncio.shield(worker), effective + 1.0)
                except (ProofreadTimeout, asyncio.TimeoutError):
                    warning = "proofread_timeout"
                except Exception:  # noqa: BLE001 - provider must not abort dictation
                    warning = "proofread_failed"
                finally:
                    if worker is None:
                        release_provider(chosen_provider)
                proof_ms = int((time.monotonic() - t) * 1000)
        result: dict[str, Any] = {"raw": raw, "text": text, "proofread_applied": source is not None, "warning": warning, "audio_ms": ms, "timings": {"asr_ms": asr_ms, "proof_ms": proof_ms, "total_ms": int((time.monotonic() - start) * 1000)}}
        if source:
            result["prompt_source"] = source
        return result

    @app.get("/health")
    async def health() -> dict[str, Any]:
        device = resolve_device(current.device)
        try:
            install_profile = root_path("/etc/viska-server/install.env").read_text()
        except OSError:
            install_profile = ""
        if device == "cuda" and (current.device == "rocm" or "ACCEL=rocm" in install_profile.splitlines()):
            device = "rocm"
        result = {"status": "ok", "app": "viska", "product": "viska-server", "version": __version__, "model": current.model_for(None), "device": device, "compute_type": ("int8" if device == "cpu" else "int8_float16") if current.compute_type == "auto" else current.compute_type, "ready": any(installed(v) for v in current.languages.values() if v), "proofread": available, "max_audio_seconds": current.max_audio_seconds, "max_prompt_chars": current.proofread["max_prompt_chars"], "features": (["client_prompt"] if current.proofread["allow_client_prompt"] else []) + (["progressive"] if current.server["progressive"] else []) + (["opus"] if shutil.which("ffmpeg") else []) + (["meetings", "diarize"] if meetings_available() else [])}
        if not available:
            result["proofread_reason"] = proof_status()["reason"]
        if uses_openrouter(current.proofread):
            # Provider, model and the fixed OpenRouter provider; never a key.
            result["proofread_provider"] = {"provider": current.proofread["provider"], "model": proofread_model(current.proofread), "openrouter_provider": current.proofread["openrouter_provider"]}
        return result

    @app.get("/v1/models")
    async def models(request: Request) -> Response:
        ok, throttled = authorized(bearer(request.headers.get("authorization")), peer_ip(request.client.host if request.client else None, request.headers.get("x-forwarded-for")), current.limits["auth_failures_per_minute"])
        if not ok:
            stats.record_error("unauthorized")
            return JSONResponse({"error": "unauthorized"}, status_code=429 if throttled else 401, headers={"WWW-Authenticate": "Bearer"})
        mapping = current.languages
        effective = {k: v for k, v in mapping.items() if v and installed(v)}
        if "auto" not in effective and current.model_for(None) in catalog() and installed(current.model_for(None)):
            effective["auto"] = current.model_for(None)
        rows = [{"id": key, "name": item["name"], "engine": item["engine"], "tier": item["tier"], "languages": item["languages"], "loaded": schedule.models.get(key) is not None and schedule.models[key].state == "gpu", "busy": bool(schedule.models.get(key) and schedule.models[key].leases), "languages_served": [k for k, v in effective.items() if v == key], "state": schedule.models[key].state if key in schedule.models else "unloaded"} for key, item in catalog().items() if installed(key)]
        return JSONResponse({"models": rows, "loaded": [r["id"] for r in rows if r["loaded"]], "host_models": mapping, "effective": effective, "home": current.memory["home_model"]})

    @app.websocket("/v1/dictate")
    async def dictate(ws: WebSocket) -> None:
        nonlocal active
        ip = peer_ip(ws.client.host if ws.client else None, ws.headers.get("x-forwarded-for"))
        ok, throttled = authorized(bearer(ws.headers.get("authorization")) or ws.query_params.get("token"), ip, current.limits["auth_failures_per_minute"])
        if not ok:
            stats.record_error("unauthorized")
            try:
                if throttled:
                    await ws.close(code=4429)
                    return
                await ws.send_denial_response(Response("unauthorized", status_code=401))
            except RuntimeError:
                await ws.close(code=4429 if throttled else 4401)
            return
        await ws.accept()

        async def error(code: str, message: str, **extra: Any) -> None:
            stats.record_error(code)
            await ws.send_json({"type": "error", "code": code, "message": message, **extra})
            await ws.close(code=1000)

        if control.draining or active >= current.server["max_sessions"]:
            await error("not_ready", "busy")
            return
        active += 1
        control.sessions += 1
        stats.sessions_total += 1
        config = current
        session_provider, session_proof_available = proof, available
        in_flight_proofs[session_provider] += 1
        buf = bytearray()
        begun = time.monotonic()
        lang: str | None = None
        mode = "off"
        start_prompt: str | None = None
        started = False
        granted = False
        segmenter = Segmenter() if config.server["progressive"] else None
        processed: list[str] = []
        session = object()
        start_model = ""
        progressive_pending = bytearray()
        progressive_job: asyncio.Task[Any] | None = None
        progressive_backlog: deque[tuple[np.ndarray, bool]] = deque()
        progressive_cancel = asyncio.Event()
        progressive_saturated = False
        codec = "pcm16"
        decoder: OpusStreamDecoder | None = None
        compressed_bytes = 0

        async def accept_pcm(frame: bytes) -> bool:
            nonlocal progressive_job, progressive_saturated
            buf.extend(frame)
            if len(buf) > config.max_audio_seconds * SAMPLE_RATE * 2:
                await error("too_long", "audio exceeds limit", max_audio_seconds=config.max_audio_seconds)
                return False
            if granted and segmenter and not progressive_saturated:
                progressive_pending.extend(frame)
                if len(progressive_pending) < 2 * SAMPLE_RATE * 2:
                    return True
                segments = await asyncio.get_running_loop().run_in_executor(io, segmenter.push, pcm16_to_float32(progressive_pending))
                progressive_pending.clear()
                if len(progressive_backlog) + len(segments) > 8:
                    progressive_saturated = True
                    progressive_backlog.clear()
                    progressive_cancel.set()
                else:
                    progressive_backlog.extend(segments)
                if progressive_job is not None and progressive_job.done():
                    progressive_job.result()
                    progressive_job = None
                if progressive_job is None and progressive_backlog:
                    segment, reset = progressive_backlog.popleft()
                    progressive_job = asyncio.create_task(progressive_decode(ws, start_model, lang, segment, processed, session, reset, progressive_cancel))
                    segment_tasks.add(progressive_job)
                    progressive_job.add_done_callback(segment_tasks.discard)
            return True

        try:
            while True:
                if decoder is not None and not decoder.accepted:
                    return
                try:
                    msg = await asyncio.wait_for(ws.receive(), min(config.idle_timeout, max(0.001, 660 - (time.monotonic() - begun))))
                except asyncio.TimeoutError:
                    await error("bad_request", "timeout")
                    return
                if msg["type"] == "websocket.disconnect":
                    return
                frame = msg.get("bytes")
                if frame is not None:
                    if not started:
                        await error("bad_request", "audio before start")
                        return
                    if decoder is None:
                        if not await accept_pcm(frame):
                            return
                    else:
                        compressed_bytes += len(frame)
                        if compressed_bytes > config.max_audio_seconds * SAMPLE_RATE:
                            await error("too_long", "audio exceeds limit", max_audio_seconds=config.max_audio_seconds)
                            return
                        try:
                            await decoder.write(frame)
                        except (BrokenPipeError, ConnectionError, OSError):
                            if not buf:
                                await error("bad_request", "invalid audio")
                                return
                    continue
                if progressive_job is not None and progressive_job.done():
                    progressive_job.result()
                    progressive_job = None
                    if progressive_backlog and not progressive_cancel.is_set():
                        segment, reset = progressive_backlog.popleft()
                        progressive_job = asyncio.create_task(progressive_decode(ws, start_model, lang, segment, processed, session, reset, progressive_cancel))
                        segment_tasks.add(progressive_job)
                        progressive_job.add_done_callback(segment_tasks.discard)
                text = msg.get("text") or ""
                if len(text.encode()) > 32768:
                    await error("bad_request", "message too large")
                    return
                try:
                    data = json.loads(text)
                    if not isinstance(data, dict):
                        raise TypeError
                    kind = data.get("type")
                    if kind == "start":
                        if started:
                            raise ValueError("duplicate start")
                        lang = language(data.get("lang"))
                        mode = data.get("proofread") or "off"
                        if mode not in ("off", "intuitive") or data.get("sample_rate", SAMPLE_RATE) != SAMPLE_RATE:
                            raise ValueError("invalid start")
                        codec = data.get("codec", "pcm16")
                        if codec not in ("pcm16", "opus") or (codec == "opus" and not shutil.which("ffmpeg")):
                            raise ValueError("unsupported codec")
                        start_prompt = data.get("prompt")
                        if start_prompt is not None and (not isinstance(start_prompt, str) or len(start_prompt) > config.proofread["max_prompt_chars"]):
                            raise ValueError("invalid prompt")
                        model_id = selected(lang, data.get("model"), config)
                        start_model = model_id
                        started = True
                        granted = bool(data.get("progressive") is True and config.server["progressive"])
                        if codec == "opus":
                            decoder = await OpusStreamDecoder.start(accept_pcm)
                        schedule.prefetch(model_id)
                        await ws.send_json({"type": "ready", "progressive": granted, "max_audio_seconds": config.max_audio_seconds, "codec": codec})
                    elif kind == "cancel":
                        progressive_cancel.set()
                        progressive_backlog.clear()
                        await ws.close(code=1000)
                        return
                    elif kind == "end":
                        if not started:
                            raise ValueError("end before start")
                        ended = time.monotonic()
                        if decoder is not None:
                            decoded = await decoder.finish(timeout=30)
                            if not decoder.accepted:
                                return
                            if not decoded and not buf:
                                await error("bad_request", "invalid audio")
                                return
                        if "proofread" in data:
                            mode = data["proofread"]
                            if mode not in ("off", "intuitive"):
                                raise ValueError("invalid proofread")
                        end_lang = language(data["lang"]) if "lang" in data else lang
                        if end_lang != lang:
                            progressive_cancel.set()
                            progressive_backlog.clear()
                        if progressive_job is not None:
                            await progressive_job
                            progressive_job = None
                        if end_lang == lang and progressive_backlog:
                            while progressive_backlog:
                                segment, reset = progressive_backlog.popleft()
                                if not progressive_cancel.is_set():
                                    await progressive_decode(ws, start_model, lang, segment, processed, session, reset, progressive_cancel)
                        end_prompt = data.get("prompt", start_prompt)
                        if end_prompt is not None and (not isinstance(end_prompt, str) or len(end_prompt) > config.proofread["max_prompt_chars"]):
                            raise ValueError("invalid prompt")
                        audio = pcm16_to_float32(buf)
                        raw = None
                        if granted and segmenter and end_lang == lang and not progressive_saturated:
                            if progressive_pending:
                                for segment, reset in await asyncio.get_running_loop().run_in_executor(io, segmenter.push, pcm16_to_float32(progressive_pending)):
                                    await progressive_decode(ws, start_model, lang, segment, processed, session, reset, progressive_cancel)
                            tail = segmenter.tail()
                            if len(tail) >= 0.3 * SAMPLE_RATE:
                                processed.append(await schedule.transcribe(start_model, tail, lang, session, " ".join(processed)[-200:]))
                            raw = " ".join(part for part in processed if part).strip()
                        finishing_ms = int((time.monotonic() - ended) * 1000) if raw is not None else 0
                        result = await pipeline(audio, end_lang, mode, end_prompt, config, session, raw, start_model if end_lang == lang else None, session_provider, session_proof_available)
                        if raw is not None:
                            # Progressive: the recogniser's share of the wait is what remained after `end`.
                            result["timings"]["asr_ms"] += finishing_ms
                            result["timings"]["total_ms"] += finishing_ms
                        await ws.send_json({"type": "result", **result})
                        await ws.close(code=1000)
                        return
                    else:
                        raise ValueError("unknown message")
                except (ValueError, TypeError) as exc:
                    await error("bad_request", str(exc))
                    return
                except NotReady as exc:
                    code = "model_not_installed" if str(exc) == "model_not_installed" else "not_ready"
                    await error(code, str(exc))
                    return
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001 - websocket cleanup boundary
            log.error("dictate_failed type=%s", type(exc).__name__)
            try:
                await error("internal", "internal error")
            except Exception:  # noqa: BLE001, S110 - disconnected socket
                pass
        finally:
            if decoder is not None:
                decoder.close()
                await decoder.process.wait()
            progressive_cancel.set()
            progressive_backlog.clear()
            try:
                if progressive_job is not None:
                    progressive_job.cancel()
                    await asyncio.gather(progressive_job, return_exceptions=True)
            finally:
                release_provider(session_provider)
                control.sessions -= 1
                active -= 1


    def meeting_auth(request: Request) -> Response | None:
        ip = peer_ip(request.client.host if request.client else None, request.headers.get("x-forwarded-for"))
        ok, throttled = authorized(bearer(request.headers.get("authorization")), ip, current.limits["auth_failures_per_minute"])
        if not ok:
            return JSONResponse({"error": "unauthorized"}, status_code=429 if throttled else 401,
                                headers={"WWW-Authenticate": "Bearer"})
        return None

    def decode_meeting(path: str, max_seconds: int, cancelled: threading.Event) -> np.ndarray:
        command = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-t", str(max_seconds + 1),
                   "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1"]
        timeout = max(120, max_seconds // 2)
        # Decode into a bounded disk file instead of capturing up to 900 MiB of PCM in a pipe.
        with tempfile.TemporaryFile(dir=meeting_dir) as output:
            process = subprocess.Popen(command, stdout=output, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + timeout
            try:
                while True:
                    try:
                        code = process.wait(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if cancelled.is_set():
                            raise MeetingCancelled from None
                        if time.monotonic() >= deadline:
                            raise
            finally:
                if process.poll() is None:  # cancelled or timed out: stop ffmpeg now
                    process.kill()
                    process.wait()
            if code != 0:
                raise subprocess.CalledProcessError(code, command)
            output.seek(0)
            audio = np.frombuffer(output.read(), dtype="<f4").copy()
        if len(audio) > max_seconds * SAMPLE_RATE:
            raise AudioTooLong("meeting exceeds duration limit")
        return audio

    async def process_meeting(key: str, path: str, lang: str | None, count: int | None,
                              with_diarization: bool, model: str, config: Settings) -> None:
        job = meetings[key]
        loop = asyncio.get_running_loop()
        try:
            if job["cancel"].is_set():
                return  # cancelled while queued; "cancelling" stays until the finally below
            job["status"] = "transcribing"
            audio = await loop.run_in_executor(io, decode_meeting, path, config.meetings["max_seconds"], job["cancel"])
            if job["cancel"].is_set():
                return
            duration = len(audio) / SAMPLE_RATE
            segments: list[tuple[float, float, str]] = []
            # Two-minute chunks cut at the quietest point of their last 15 seconds keep
            # each GPU turn short, so live dictation never waits long behind a meeting.
            offset = 0
            while offset < len(audio):
                end = min(offset + 120 * SAMPLE_RATE, len(audio))
                if end < len(audio):
                    beginning = end - 15 * SAMPLE_RATE
                    frames = audio[beginning:end]
                    windows = len(frames) // 3200
                    if windows:
                        powers = np.mean(frames[:windows * 3200].reshape(windows, 3200) ** 2, axis=1)
                        end = beginning + (int(np.argmin(powers)) + 1) * 3200
                if job["cancel"].is_set():
                    return
                chunk = await schedule.transcribe_segments(model, audio[offset:end], lang, key)
                shift = offset / SAMPLE_RATE
                segments.extend((max(0, a + shift), min(duration, b + shift), text) for a, b, text in chunk)
                offset = end
                job["progress"] = 0.7 * offset / max(1, len(audio))
            if job["cancel"].is_set():
                return
            turns = []
            if with_diarization and segments:
                job["status"] = "diarizing"

                def report(fraction: float) -> None:
                    loop.call_soon_threadsafe(job.__setitem__, "progress", 0.7 + 0.3 * fraction)

                turns = await loop.run_in_executor(io, lambda: run_diarize(
                    audio, count, threads=min(4, os.cpu_count() or 1),
                    models_dir=root_path(STATE) / "models" / "diarize",
                    progress=report,
                    cancelled=job["cancel"].is_set))
            if job["cancel"].is_set():
                return
            assigned = merge_consecutive(assign_speakers(segments, turns)) if with_diarization else [
                (a, b, 1, text) for a, b, text in segments]
            job["result"] = {"language": lang or "auto", "duration": duration,
                             "speakers": len({segment[2] for segment in assigned}),
                             "segments": [{"start": a, "end": b, "speaker": n, "text": text}
                                          for a, b, n, text in assigned],
                             "text": to_text(assigned, "Person")}
            job["status"] = "done"
            job["progress"] = 1.0
        except MeetingCancelled:
            pass  # the finally below turns "cancelling" into "cancelled"
        except AudioTooLong:
            job["error"], job["status"] = "too_long", "error"
        except subprocess.CalledProcessError:
            log.exception("meeting_bad_audio id=%s", key)
            job["error"], job["status"] = "bad_audio", "error"
        except (OSError, subprocess.TimeoutExpired, ValueError):
            log.exception("meeting_failed id=%s", key)
            job["error"], job["status"] = "bad_audio", "error"
        except Exception:  # isolated background job
            log.exception("meeting_failed id=%s", key)
            job["error"], job["status"] = "internal", "error"
        finally:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            if job["cancel"].is_set():
                # Whatever the job was doing when it stopped, it never ends as done.
                job["status"] = "cancelled"
                job.pop("result", None)
                job.pop("error", None)
            job["updated"] = time.monotonic()
            meeting_tasks.pop(key, None)

    def job_slots_busy() -> bool:
        # A "cancelling" job still occupies its slot until its work has really stopped.
        return sum(job["status"] not in ("done", "error", "cancelled") for job in meetings.values()) >= current.meetings["max_jobs"]

    @app.post("/v1/meetings")
    async def create_meeting(request: Request) -> Response:
        rejected = meeting_auth(request)
        if rejected is not None:
            return rejected
        if not meetings_available() or control.draining:
            return JSONResponse({"error": "not_ready"}, status_code=503)
        expire_meetings()
        if job_slots_busy():
            return JSONResponse({"error": "busy"}, status_code=429)
        config = current
        limit = config.meetings["max_upload_mb"] * 1048576
        length = request.headers.get("content-length")
        if length is not None:
            try:
                if int(length) > limit:
                    return JSONResponse({"error": "too_long"}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "bad_request"}, status_code=400)
        # The audio file is the raw request body (any format ffmpeg reads); options
        # travel in the query string. It streams straight to disk under server state.
        params = request.query_params
        raw_lang, raw_count = params.get("language", "auto"), params.get("num_speakers")
        raw_diarize = params.get("diarize", "true")
        if raw_diarize.lower() not in ("true", "false") or (
                raw_count is not None and (not raw_count.isdecimal() or not 1 <= int(raw_count) <= 10)):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        try:
            lang = language(raw_lang)
        except ValueError:
            return JSONResponse({"error": "bad_request"}, status_code=400)
        count = int(raw_count) if raw_count is not None else None
        try:
            model = selected(lang, config=config)
        except NotReady:
            return JSONResponse({"error": "model_not_installed"}, status_code=409)
        meeting_dir.mkdir(parents=True, exist_ok=True)
        path = None
        accepted = False
        try:
            total = 0
            with tempfile.NamedTemporaryFile(dir=meeting_dir, prefix="upload-", delete=False) as output:
                path = output.name
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > limit:
                        return JSONResponse({"error": "too_long"}, status_code=413)
                    output.write(chunk)
            if total == 0:
                return JSONResponse({"error": "bad_request"}, status_code=400)
            if job_slots_busy():
                return JSONResponse({"error": "busy"}, status_code=429)
            accepted = True
        finally:
            if path is not None and not accepted:
                os.unlink(path)
        key = uuid.uuid4().hex
        meetings[key] = {"status": "queued", "progress": 0.0, "updated": time.monotonic(), "cancel": threading.Event()}
        meeting_tasks[key] = asyncio.create_task(process_meeting(key, path, lang, count, raw_diarize.lower() == "true", model, config))
        return JSONResponse({"id": key, "status": "queued"}, status_code=202)

    @app.get("/v1/meetings/{meeting_id}")
    async def get_meeting(meeting_id: str, request: Request) -> Response:
        rejected = meeting_auth(request)
        if rejected is not None:
            return rejected
        expire_meetings()
        if meeting_id not in meetings:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({key: value for key, value in meetings[meeting_id].items() if key in ("status", "progress", "error", "result")})

    @app.delete("/v1/meetings/{meeting_id}")
    async def delete_meeting(meeting_id: str, request: Request) -> Response:
        rejected = meeting_auth(request)
        if rejected is not None:
            return rejected
        job = meetings.get(meeting_id)
        if job is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if job["status"] in ("done", "error", "cancelled"):
            meetings.pop(meeting_id, None)
            return Response(status_code=204)
        # Do not wait for the work: raise the flag and answer. The job notices it between
        # steps (ffmpeg decode, ASR chunks, diarization), stops, and becomes "cancelled".
        job["cancel"].set()
        job["status"] = "cancelling"
        job["updated"] = time.monotonic()
        return JSONResponse({"id": meeting_id, "status": "cancelling"}, status_code=202)

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(request: Request) -> Response:
        nonlocal uploads
        ip = peer_ip(request.client.host if request.client else None, request.headers.get("x-forwarded-for"))
        ok, throttled = authorized(bearer(request.headers.get("authorization")), ip, current.limits["auth_failures_per_minute"])
        if not ok:
            stats.record_error("unauthorized")
            return JSONResponse({"error": "unauthorized"}, status_code=429 if throttled else 401, headers={"WWW-Authenticate": "Bearer"})
        config = current
        limit = config.limits["max_upload_mb"] * 1048576
        length = request.headers.get("content-length")
        if length is not None:
            try:
                if int(length) > limit:
                    stats.record_error("too_long")
                    return JSONResponse({"error": "too_long"}, status_code=413)
            except ValueError:
                stats.record_error("bad_request")
                return JSONResponse({"error": "bad_request"}, status_code=400)
        if control.draining or uploads >= config.server["max_sessions"]:
            stats.record_error("not_ready")
            return JSONResponse({"error": "not_ready"}, status_code=503)
        uploads += 1
        control.sessions += 1
        stats.sessions_total += 1
        upload_provider, upload_proof_available = proof, available
        in_flight_proofs[upload_provider] += 1

        def reject(code: str, status_code: int) -> JSONResponse:
            stats.record_error(code)
            return JSONResponse({"error": code}, status_code=status_code)

        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > limit:
                    return reject("too_long", 413)
                body.extend(chunk)
            if not request.headers.get("content-type", "").lower().startswith("multipart/form-data;"):
                return reject("bad_request", 400)

            async def memory_stream():
                for offset in range(0, len(body), 65536):
                    yield bytes(body[offset:offset + 65536])

            parser = MultiPartParser(request.headers, memory_stream(), max_files=1, max_fields=10, max_part_size=limit + 1)
            # Starlette uses SpooledTemporaryFile; keep all allowed bytes in RAM.
            parser.spool_max_size = limit + 1
            try:
                form = await parser.parse()
            except (MultiPartException, KeyError, TypeError, ValueError):
                return reject("bad_request", 400)
            try:
                part = form.get("file")
                if not isinstance(part, UploadFile):
                    return reject("bad_request", 400)
                model = form.get("model", "")
                language_value = form.get("language", "sv")
                response_format = form.get("response_format", "json")
                proofread = form.get("proofread", "off")
                prompt = form.get("prompt")
                temperature = form.get("temperature")
                if not all(isinstance(v, str) for v in (model, language_value, response_format, proofread)) or (prompt is not None and not isinstance(prompt, str)) or (temperature is not None and not isinstance(temperature, str)):
                    return reject("bad_request", 400)
                assert isinstance(model, str) and isinstance(language_value, str) and isinstance(response_format, str) and isinstance(proofread, str)
                assert prompt is None or isinstance(prompt, str)
                try:
                    lang = language(language_value)
                    if proofread not in ("off", "intuitive") or response_format not in ("json", "text", "verbose_json") or (prompt is not None and len(prompt) > config.proofread["max_prompt_chars"]):
                        raise ValueError("invalid form")
                except ValueError:
                    return reject("bad_request", 400)
                model_id = model if model in catalog() else config.model_for(lang)
                try:
                    selected(lang, model_id, config)
                except NotReady:
                    return reject("model_not_installed", 409)
                data = await part.read()
            finally:
                await form.close()
            try:
                audio = await asyncio.get_running_loop().run_in_executor(io, decode_audio, data, config.max_audio_seconds)
                # `prompt` has two meanings. With Viska's proofread=intuitive it is the client's
                # proofreading prompt (HOST_PROTOCOL); for plain OpenAI clients it is the
                # recogniser's prompt, of which the tail is kept as OpenAI does.
                proof_prompt = prompt if proofread == "intuitive" else None
                asr_prompt = "" if proofread == "intuitive" else (prompt or "")[-600:]
                result = await pipeline(audio, lang, proofread, proof_prompt, config, object(), model_id=model_id, chosen_provider=upload_provider, proof_available=upload_proof_available, initial_prompt=asr_prompt)
            except AudioTooLong:
                return reject("too_long", 413)
            except ValueError:
                return reject("bad_request", 400)
            except NotReady:
                return reject("not_ready", 503)
            except (OSError, subprocess.TimeoutExpired):
                return reject("internal", 500)
        finally:
            release_provider(upload_provider)
            uploads -= 1
            control.sessions -= 1
        if response_format == "text":
            return PlainTextResponse(result["text"])
        if response_format == "verbose_json":
            return JSONResponse({"task": "transcribe", "language": lang or "auto", "duration": len(audio) / SAMPLE_RATE, "text": result["text"]})
        response: dict[str, Any] = {"text": result["text"]}
        if result["proofread_applied"]:
            response["raw"] = result["raw"]
        return JSONResponse(response)

    return app
