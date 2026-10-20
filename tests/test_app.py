from __future__ import annotations

import io
import json
import shutil
import wave

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from viska_remote.app import create_app
from conftest import TOKEN, FakeASR, FakeProofreader, pcm


def start(ws, lang="sv", proofread="off", **extra):
    ws.send_text(json.dumps({"type": "start", "lang": lang, "proofread": proofread,
                             "sample_rate": 16000, **extra}))


def recv_result(ws):
    msg = json.loads(ws.receive_text())
    if msg["type"] == "ready":
        msg = json.loads(ws.receive_text())
    return msg


def dictate(client, auth, audio, proofread="off", lang="sv"):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws, lang, proofread)
        for i in range(0, len(audio), 3200):  # frames sent before ready is read
            ws.send_bytes(audio[i:i + 3200])
        ws.send_text('{"type":"end"}')
        return recv_result(ws)


# -- health -----------------------------------------------------------------
def test_health_no_token_needed(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body == {"status": "ok", "model": "kb-whisper-large", "device": "cpu",
                    "compute_type": "int8", "ready": True, "proofread": True,
                    "version": "0.1.0"}


def test_health_not_ready_and_no_proofread(settings):
    app = create_app(settings, FakeASR(ready=False), FakeProofreader(available=False))
    with TestClient(app) as c:
        body = c.get("/health").json()
    assert body["ready"] is False and body["proofread"] is False


# -- auth -------------------------------------------------------------------
def test_post_requires_token(client):
    files = {"file": ("a.wav", b"x", "audio/wav")}
    assert client.post("/v1/audio/transcriptions", files=files).status_code == 401
    r = client.post("/v1/audio/transcriptions", files=files,
                    headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401


@pytest.mark.parametrize("headers,url", [
    ({}, "/v1/dictate"),
    ({"Authorization": "Bearer wrong"}, "/v1/dictate"),
    ({}, "/v1/dictate?token=wrong"),
])
def test_ws_rejects_bad_token(client, headers, url):
    from starlette.testclient import WebSocketDenialResponse
    with pytest.raises(WebSocketDenialResponse) as exc:
        with client.websocket_connect(url, headers=headers):
            pass
    assert exc.value.status_code == 401  # upgrade refused with HTTP 401


def test_ws_query_token_fallback(client, asr):
    audio = pcm(1.0)
    with client.websocket_connect(f"/v1/dictate?token={TOKEN}") as ws:
        start(ws)
        ws.send_bytes(audio)
        ws.send_text('{"type":"end"}')
        assert recv_result(ws)["type"] == "result"


# -- websocket --------------------------------------------------------------
def test_ws_happy_path(client, auth, asr):
    audio = pcm(2.0)
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws)
        for i in range(0, len(audio), 3200):
            ws.send_bytes(audio[i:i + 3200])
        ws.send_text('{"type":"end"}')
        assert json.loads(ws.receive_text()) == {"type": "ready"}
        r = json.loads(ws.receive_text())
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1000
    assert r["type"] == "result"
    assert r["raw"] == r["text"] == asr.text
    assert r["proofread_applied"] is False and r["warning"] is None
    assert r["audio_ms"] == 2000
    assert set(r["timings"]) == {"asr_ms", "proof_ms", "total_ms"}
    assert asr.calls == [(32000, "sv")]


def test_ws_frames_before_start(client, auth, asr):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        ws.send_bytes(pcm(1.0))
        start(ws)
        ws.send_bytes(pcm(1.0))
        ws.send_text('{"type":"end"}')
        assert recv_result(ws)["audio_ms"] == 2000


def test_ws_proofread_intuitive(client, auth, proof):
    r = dictate(client, auth, pcm(1.0), proofread="intuitive")
    assert r["proofread_applied"] is True and r["warning"] is None
    assert r["text"] == "Hej världen, det här är ett test."
    assert r["raw"] != r["text"]
    assert proof.calls[0][1] == "sv"


def test_ws_proofread_timeout(client, auth, proof):
    proof.mode = "timeout"
    r = dictate(client, auth, pcm(1.0), proofread="intuitive")
    assert r["proofread_applied"] is False
    assert r["warning"] == "proofread_timeout" and r["text"] == r["raw"] != ""


def test_ws_proofread_failed(client, auth, proof):
    proof.mode = "fail"
    r = dictate(client, auth, pcm(1.0), proofread="intuitive")
    assert r["warning"] == "proofread_failed" and r["text"] == r["raw"]


def test_ws_proofread_unavailable(settings, asr, auth):
    with TestClient(create_app(settings, asr, FakeProofreader(available=False))) as c:
        r = dictate(c, auth, pcm(1.0), proofread="intuitive")
    assert r["warning"] == "proofread_unavailable" and r["text"] == r["raw"]


def test_ws_cancel(client, auth, asr):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws)
        ws.send_bytes(pcm(1.0))
        ws.send_text('{"type":"cancel"}')
        with pytest.raises(WebSocketDisconnect) as exc:
            while True:
                ws.receive_text()  # only the informational "ready" may arrive
        assert exc.value.code == 1000
    assert asr.calls == []


@pytest.mark.parametrize("seconds", [0.0, 0.1, 0.29])
def test_ws_short_audio_is_empty_result(client, auth, asr, seconds):
    r = dictate(client, auth, pcm(seconds))
    assert r["type"] == "result" and r["raw"] == "" and r["text"] == ""
    assert asr.calls == []


def test_ws_short_audio_skips_proofread(client, auth, proof):
    r = dictate(client, auth, pcm(0.1), proofread="intuitive")
    assert r["text"] == "" and proof.calls == []


def test_ws_odd_byte_count(client, auth, asr):
    audio = pcm(1.0) + b"\x01"
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws)
        ws.send_bytes(audio[:1001])  # splits a sample across frames
        ws.send_bytes(audio[1001:])
        ws.send_text('{"type":"end"}')
        r = recv_result(ws)
    assert r["type"] == "result" and r["audio_ms"] == 1000
    assert asr.calls == [(16000, "sv")]


def test_ws_not_ready(settings, auth):
    with TestClient(create_app(settings, FakeASR(ready=False), FakeProofreader())) as c:
        with c.websocket_connect("/v1/dictate", headers=auth) as ws:
            start(ws)
            m = json.loads(ws.receive_text())
    assert m["type"] == "error" and m["code"] == "not_ready"


def test_ws_bad_start(client, auth):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws, proofread="bogus")
        m = json.loads(ws.receive_text())
    assert m["code"] == "bad_request"


def test_ws_end_before_start(client, auth):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        ws.send_text('{"type":"end"}')
        assert json.loads(ws.receive_text())["code"] == "bad_request"


def test_ws_too_long(settings, asr, proof, auth):
    from dataclasses import replace
    s = replace(settings, max_audio_seconds=1.0)
    with TestClient(create_app(s, asr, proof)) as c:
        with c.websocket_connect("/v1/dictate", headers=auth) as ws:
            start(ws)
            ws.send_bytes(pcm(2.0))
            msgs = []
            with pytest.raises(WebSocketDisconnect):
                while True:
                    msgs.append(json.loads(ws.receive_text()))
    assert msgs[-1]["code"] == "too_long"


def test_ws_idle_timeout(settings, asr, proof, auth):
    from dataclasses import replace
    with TestClient(create_app(replace(settings, idle_timeout=0.3), asr, proof)) as c:
        with c.websocket_connect("/v1/dictate", headers=auth) as ws:
            start(ws)
            assert json.loads(ws.receive_text())["type"] == "ready"
            assert json.loads(ws.receive_text())["type"] == "error"


# -- POST -------------------------------------------------------------------
def wav_bytes(seconds=1.0, rate=44100):
    import numpy as np
    n = int(rate * seconds)
    data = (np.sin(2 * np.pi * 300 * np.arange(n) / rate) * 8000).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(data)
    return buf.getvalue()


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg")


@needs_ffmpeg
def test_post_transcription(client, auth, asr):
    r = client.post("/v1/audio/transcriptions", headers=auth,
                    files={"file": ("a.wav", wav_bytes(1.0), "audio/wav")},
                    data={"model": "whisper-1", "language": "sv"})
    assert r.status_code == 200
    assert r.json() == {"text": asr.text}
    assert asr.calls == [(16000, "sv")]  # resampled 44.1k -> 16k


@needs_ffmpeg
def test_post_proofread_and_text_format(client, auth, asr):
    files = {"file": ("a.wav", wav_bytes(1.0), "audio/wav")}
    r = client.post("/v1/audio/transcriptions", headers=auth, files=files,
                    data={"proofread": "intuitive"})
    assert r.json() == {"text": "Hej världen, det här är ett test.", "raw": asr.text}
    r = client.post("/v1/audio/transcriptions", headers=auth, files=files,
                    data={"response_format": "text"})
    assert r.text == asr.text


@needs_ffmpeg
def test_post_garbage(client, auth):
    r = client.post("/v1/audio/transcriptions", headers=auth,
                    files={"file": ("a.wav", b"not audio at all", "audio/wav")})
    assert r.status_code == 400


# -- protocol additions: end-override and lang auto ---------------------------
def _end_with(client, auth, start_mode, end_msg, lang="sv", **start_kw):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws, lang, start_mode, **start_kw)
        ws.send_bytes(pcm(1.0))
        ws.send_text(json.dumps(end_msg))
        return recv_result(ws)


def test_end_overrides_start_to_intuitive(client, auth, proof):
    r = _end_with(client, auth, "off", {"type": "end", "proofread": "intuitive"})
    assert r["proofread_applied"] is True and len(proof.calls) == 1


def test_end_overrides_start_to_off(client, auth, proof):
    r = _end_with(client, auth, "intuitive", {"type": "end", "proofread": "off"})
    assert r["proofread_applied"] is False and r["text"] == r["raw"] and proof.calls == []


def test_end_without_override_keeps_start(client, auth, proof):
    r = _end_with(client, auth, "intuitive", {"type": "end"})
    assert r["proofread_applied"] is True


def test_end_invalid_override(client, auth):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws)
        ws.send_text('{"type":"end","proofread":"wild"}')
        msgs = [json.loads(ws.receive_text()) for _ in range(2)]
    assert msgs[-1]["code"] == "bad_request"


def test_end_overrides_lang(client, auth, asr):
    _end_with(client, auth, "off", {"type": "end", "lang": "en"}, lang="sv")
    assert asr.calls[-1][1] == "en"


def test_end_without_lang_keeps_start_lang(client, auth, asr):
    _end_with(client, auth, "off", {"type": "end"}, lang="sv")
    assert asr.calls[-1][1] == "sv"


def test_end_invalid_lang(client, auth):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        start(ws)
        ws.send_text('{"type":"end","lang":"not a lang!"}')
        msgs = [json.loads(ws.receive_text()) for _ in range(2)]
    assert msgs[-1]["code"] == "bad_request"


@pytest.mark.parametrize("lang", ["auto", None, "__omit__"])
def test_lang_auto_means_detect(client, auth, asr, lang):
    with client.websocket_connect("/v1/dictate", headers=auth) as ws:
        msg = {"type": "start", "proofread": "off", "sample_rate": 16000}
        if lang != "__omit__":
            msg["lang"] = lang
        ws.send_text(json.dumps(msg))
        ws.send_bytes(pcm(1.0))
        ws.send_text('{"type":"end"}')
        assert recv_result(ws)["type"] == "result"
    assert asr.calls == [(16000, None)]


def test_lang_explicit_and_regional(client, auth, asr):
    _end_with(client, auth, "off", {"type": "end"}, lang="en-US")
    assert asr.calls[-1][1] == "en"


@needs_ffmpeg
def test_post_language_auto(client, auth, asr):
    client.post("/v1/audio/transcriptions", headers=auth,
                files={"file": ("a.wav", wav_bytes(1.0), "audio/wav")},
                data={"language": "auto"})
    assert asr.calls[-1][1] is None
