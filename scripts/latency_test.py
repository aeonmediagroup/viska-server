#!/usr/bin/env python3
"""Send a WAV to a Viska Remote server the way the phone does and time it.

  python scripts/latency_test.py sample.wav --url https://host.ts.net --token T [--proofread]

Streams 100 ms PCM16 chunks paced in real time (--no-pace to send at once),
prints raw/text and the latency from `end` to `result`, plus /health RTT.
Needs: httpx, websockets (both installed with viska-remote). ffmpeg is used to
convert non-16k/mono input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
import wave

import httpx
import websockets

CHUNK_BYTES = 3200  # 100 ms of 16 kHz mono PCM16


def load_pcm(path: str) -> bytes:
    try:
        with wave.open(path, "rb") as w:
            if (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2):
                return w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        pass
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-f", "s16le", "-ac", "1",
         "-ar", "16000", "pipe:1"], capture_output=True, check=True)
    return out.stdout


async def run_once(args, pcm: bytes) -> dict:
    ws_url = args.url.rstrip("/").replace("https://", "wss://").replace("http://", "ws://")
    headers = {"Authorization": f"Bearer {args.token}"}
    t_conn = time.perf_counter()
    try:
        conn = websockets.connect(ws_url + "/v1/dictate", additional_headers=headers,
                                  max_size=None)
    except TypeError:
        conn = websockets.connect(ws_url + "/v1/dictate", extra_headers=headers, max_size=None)
    async with conn as ws:
        connect_ms = (time.perf_counter() - t_conn) * 1000
        await ws.send(json.dumps({"type": "start", "lang": args.lang,
                                  "proofread": "intuitive" if args.proofread else "off",
                                  "sample_rate": 16000}))
        for i in range(0, len(pcm), CHUNK_BYTES):
            await ws.send(pcm[i:i + CHUNK_BYTES])
            if not args.no_pace:
                await asyncio.sleep(0.1)
        t_end = time.perf_counter()
        await ws.send('{"type":"end"}')
        while True:
            msg = json.loads(await ws.recv())
            if msg["type"] != "ready":
                break
        latency_ms = (time.perf_counter() - t_end) * 1000
    return {"msg": msg, "latency_ms": latency_ms, "connect_ms": connect_ms}


def health_rtt(args, n=5) -> None:
    samples = []
    with httpx.Client(timeout=10) as client:
        info = None
        for _ in range(n):
            t = time.perf_counter()
            r = client.get(args.url.rstrip("/") + "/health")
            samples.append((time.perf_counter() - t) * 1000)
            info = r.json()
    print(f"/health: {info}")
    print(f"/health RTT ms: min={min(samples):.0f} median={statistics.median(samples):.0f} "
          f"max={max(samples):.0f} (n={n})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("wav")
    ap.add_argument("--url", default=os.environ.get("VISKA_URL", "http://127.0.0.1:8765"))
    ap.add_argument("--token", default=os.environ.get("VISKA_REMOTE_TOKEN", ""))
    ap.add_argument("--proofread", action="store_true", help="request intuitive proofreading")
    ap.add_argument("--no-pace", action="store_true", help="send chunks without real-time pacing")
    ap.add_argument("--lang", default="sv")
    ap.add_argument("--repeat", type=int, default=1, help="run the dictation N times")
    args = ap.parse_args()
    if not args.token:
        print("token missing (--token or VISKA_REMOTE_TOKEN)", file=sys.stderr)
        return 2

    pcm = load_pcm(args.wav)
    print(f"audio: {len(pcm) / 32000:.2f} s, {len(pcm)} bytes, "
          f"{'no pacing' if args.no_pace else 'real-time pacing'}")
    health_rtt(args)
    for i in range(args.repeat):
        res = asyncio.run(run_once(args, pcm))
        m = res["msg"]
        print(f"--- run {i + 1}")
        if m["type"] != "result":
            print("ERROR:", m)
            return 1
        print(f"raw : {m['raw']}")
        print(f"text: {m['text']}")
        print(f"proofread_applied={m['proofread_applied']} warning={m['warning']}")
        print(f"timings (server): {m['timings']}  audio_ms={m['audio_ms']}")
        print(f"ws connect: {res['connect_ms']:.0f} ms")
        print(f"LATENCY end -> result: {res['latency_ms']:.0f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
