"""FastAPI app implementing PROTOCOL.md v1. Never logs audio or text."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import shutil
import time
from contextlib import asynccontextmanager
from typing import Any

import numpy as np
from fastapi import FastAPI, File, Form, Request, UploadFile, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from starlette.websockets import WebSocketDisconnect

from . import __version__
from .asr import ASR, SAMPLE_RATE, pcm16_to_float32
from .config import Settings
from .proofread import Proofreader, ProofreadFailed, ProofreadTimeout

log = logging.getLogger("viska_remote")

MIN_AUDIO_MS = 300
_LANG = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?$")


def _language(value: Any) -> tuple[bool, str | None]:
    """(valid, whisper language). Omitted/null/"auto" -> None = detect language."""
    if value is None or value == "" or value == "auto":
        return True, None
    if not isinstance(value, str) or not _LANG.match(value):
        return False, None
    return True, value.split("-")[0].lower()


def _prompt_lang(lang: str | None) -> str:
    # Auto-detect: use the Swedish prompt (this service is built for Swedish;
    # both prompts tell the model to keep the input language).
    if lang is None:
        return "sv"
    return lang if lang in ("sv", "en") else "en"


class _NotReady(Exception):
    pass


def create_app(settings: Settings, asr: ASR, proofreader: Proofreader) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        asr.start_loading()  # background thread; /health says ready=false until done
        yield
        aclose = getattr(proofreader, "aclose", None)
        if aclose is not None:
            await aclose()

    app = FastAPI(title="Viska Remote", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    def token_ok(candidate: str | None) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode(), settings.token.encode())

    def bearer(header: str | None) -> str | None:
        if header and header[:7].lower() == "bearer ":
            return header[7:].strip()
        return None

    # -- shared pipeline ----------------------------------------------------
    async def run_pipeline(audio: np.ndarray, lang: str | None, mode: str) -> dict[str, Any]:
        """ASR then optional proofreading. Returns the protocol result dict."""
        t0 = time.monotonic()
        audio_ms = int(len(audio) * 1000 / SAMPLE_RATE)
        raw, asr_ms, proof_ms = "", 0, 0
        text, applied, warning = "", False, None
        if audio_ms >= MIN_AUDIO_MS:
            t1 = time.monotonic()
            raw = await asr.transcribe(audio, lang)
            asr_ms = int((time.monotonic() - t1) * 1000)
            text = raw
            if mode == "intuitive" and raw:
                if not proofreader.available:
                    warning = "proofread_unavailable"
                else:
                    t2 = time.monotonic()
                    try:
                        text = await proofreader.proofread(
                            raw, _prompt_lang(lang), settings.proofread_timeout
                        )
                        applied = True
                    except ProofreadTimeout:
                        warning = "proofread_timeout"
                    except ProofreadFailed:
                        warning = "proofread_failed"
                    except Exception:  # noqa: BLE001
                        warning = "proofread_failed"
                    proof_ms = int((time.monotonic() - t2) * 1000)
                    if not applied:
                        text = raw
        return {
            "raw": raw, "text": text, "proofread_applied": applied, "warning": warning,
            "audio_ms": audio_ms,
            "timings": {"asr_ms": asr_ms, "proof_ms": proof_ms,
                        "total_ms": int((time.monotonic() - t0) * 1000)},
        }

    def log_request(kind: str, status: str, audio_ms: int, nbytes: int,
                    asr_ms: int = 0, proof_ms: int = 0) -> None:
        log.info("%s status=%s audio_ms=%d asr_ms=%d proof_ms=%d bytes=%d",
                 kind, status, audio_ms, asr_ms, proof_ms, nbytes)

    # -- /health ------------------------------------------------------------
    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "error" if asr.error else "ok",
            "model": settings.model_name,
            "device": asr.device,
            "compute_type": asr.compute_type,
            "ready": bool(asr.ready),
            "proofread": bool(proofreader.available),
            "version": __version__,
        }

    # -- WS /v1/dictate -----------------------------------------------------
    @app.websocket("/v1/dictate")
    async def dictate(ws: WebSocket) -> None:
        candidate = bearer(ws.headers.get("authorization")) or ws.query_params.get("token")
        if not token_ok(candidate):
            try:
                await ws.send_denial_response(Response("unauthorized", status_code=401))
            except RuntimeError:
                await ws.close(code=4401)
            return
        await ws.accept()

        async def send_error(code: str, message: str) -> None:
            await ws.send_text(json.dumps({"type": "error", "code": code, "message": message}))
            await ws.close(code=1000)

        buf = bytearray()
        max_bytes = int(settings.max_audio_seconds * SAMPLE_RATE * 2)
        started = False
        lang: str | None = None
        mode = "off"
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(ws.receive(), settings.idle_timeout)
                except asyncio.TimeoutError:
                    await send_error("bad_request", "idle timeout")
                    log_request("dictate", "idle", 0, len(buf))
                    return
                if msg["type"] == "websocket.disconnect":
                    log_request("dictate", "disconnected", 0, len(buf))
                    return
                if msg.get("bytes") is not None:
                    buf += msg["bytes"]
                    if len(buf) > max_bytes:
                        await send_error("too_long", "audio longer than 10 minutes")
                        log_request("dictate", "too_long", 0, len(buf))
                        return
                    continue
                try:
                    data = json.loads(msg.get("text") or "")
                    kind = data.get("type")
                except (ValueError, AttributeError):
                    await send_error("bad_request", "invalid message")
                    return
                if kind == "start":
                    if started:
                        await send_error("bad_request", "duplicate start")
                        return
                    ok, lang = _language(data.get("lang"))
                    mode = data.get("proofread") or "off"
                    if (not ok or mode not in ("off", "intuitive")
                            or data.get("sample_rate", SAMPLE_RATE) != SAMPLE_RATE):
                        await send_error("bad_request", "invalid start message")
                        return
                    if not asr.ready:
                        await send_error("not_ready", "model is still loading")
                        log_request("dictate", "not_ready", 0, len(buf))
                        return
                    started = True
                    await ws.send_text('{"type":"ready"}')
                elif kind == "cancel":
                    log_request("dictate", "cancelled", 0, len(buf))
                    await ws.close(code=1000)
                    return
                elif kind == "end":
                    if not started:
                        await send_error("bad_request", "end before start")
                        return
                    override = data.get("proofread")
                    if override is not None:  # `end` may override the mode from `start`
                        if override not in ("off", "intuitive"):
                            await send_error("bad_request", "invalid proofread value")
                            return
                        mode = override
                    if "lang" in data:  # `end` may override the language from `start`
                        ok, end_lang = _language(data.get("lang"))
                        if not ok:
                            await send_error("bad_request", "invalid lang value")
                            return
                        lang = end_lang
                    nbytes = len(buf)
                    audio = pcm16_to_float32(buf)  # odd trailing byte dropped
                    del buf[:]
                    result = await run_pipeline(audio, lang, mode)
                    await ws.send_text(json.dumps({"type": "result", **result},
                                                  ensure_ascii=False))
                    t = result["timings"]
                    log_request("dictate", "ok", result["audio_ms"], nbytes,
                                t["asr_ms"], t["proof_ms"])
                    await ws.close(code=1000)
                    return
                else:
                    await send_error("bad_request", "unknown message type")
                    return
        except WebSocketDisconnect:
            log_request("dictate", "disconnected", 0, len(buf))
        except Exception as exc:  # noqa: BLE001
            log.error("dictate failed: %s", type(exc).__name__)
            try:
                await send_error("internal", "internal error")
            except Exception:  # noqa: BLE001
                pass

    # -- POST /v1/audio/transcriptions ---------------------------------------
    async def decode_audio(data: bytes) -> np.ndarray:
        if shutil.which("ffmpeg") is None:
            raise RuntimeError("ffmpeg not installed")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-v", "error", "-i", "pipe:0",
            "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await proc.communicate(data)
        if proc.returncode != 0:
            raise ValueError("undecodable audio")
        usable = len(out) - (len(out) % 4)
        return np.frombuffer(out[:usable], dtype="<f4").astype(np.float32)

    @app.post("/v1/audio/transcriptions")
    async def transcriptions(
        request: Request,
        file: UploadFile = File(...),
        model: str = Form(""),
        language: str = Form("sv"),
        response_format: str = Form("json"),
        proofread: str = Form("off"),
    ) -> Response:
        if not token_ok(bearer(request.headers.get("authorization"))):
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        ok, lang = _language(language)
        if (not ok or proofread not in ("off", "intuitive")
                or response_format not in ("json", "text")):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        if not asr.ready:
            return JSONResponse({"error": "not_ready"}, status_code=503)
        data = await file.read()
        try:
            audio = await decode_audio(data)
        except ValueError:
            return JSONResponse({"error": "bad_request", "message": "undecodable audio"},
                                status_code=400)
        except RuntimeError:
            return JSONResponse({"error": "internal", "message": "ffmpeg missing"},
                                status_code=500)
        if len(audio) > settings.max_audio_seconds * SAMPLE_RATE:
            return JSONResponse({"error": "too_long"}, status_code=413)
        result = await run_pipeline(audio, lang, proofread)
        t = result["timings"]
        log_request("transcribe", "ok", result["audio_ms"], len(data),
                    t["asr_ms"], t["proof_ms"])
        if response_format == "text":
            return PlainTextResponse(result["text"])
        body: dict[str, Any] = {"text": result["text"]}
        if result["proofread_applied"]:
            body["raw"] = result["raw"]
        return JSONResponse(body)

    return app
