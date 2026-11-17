# Viska Server: specification

Viska Server is a standalone Ubuntu/Debian systemd service. It hosts Whisper speech-to-text
(faster-whisper on CTranslate2) and LLM proofreading on a GPU machine, for Viska Desktop and the
Viska Voice Android app. It speaks the Viska host protocol
(`viska-desktop/docs/HOST_PROTOCOL.md`, vendored as `docs/HOST_PROTOCOL.md`), so existing clients
work unchanged. It grew out of `viska-voice/server` (viska_remote 0.1.0) and has no dependency on
the Viska Desktop package.

Target: weeks of unattended uptime. The reference deployment is a Proxmox VM with an RTX 3090
(passthrough). NVIDIA comes first; AMD/ROCm is experimental.

All decisions below are final unless marked *open*.

## 1. Non-goals
- No admin endpoints over the network. Administration is CLI plus config file over SSH.
- No GUI and no Qt. No system keyring.
- No on-demand model downloads triggered by clients.

## 2. Layout on the server

| Path | Owner / mode | Content |
|---|---|---|
| `/opt/viska-server/releases/<version>/` | root 0755 | venv with the wheel installed |
| `/opt/viska-server/current` | root | symlink to the active release |
| `/opt/viska-server/bin/viska-server` | root 0755 | launcher (sets `LD_LIBRARY_PATH` for pip CUDA libs, execs the venv entry point) |
| `/usr/local/bin/viska-server` | root | symlink to the launcher |
| `/etc/viska-server/config.toml` | root:viska-server 0640 | the admin config (commented, see §5) |
| `/etc/viska-server/secrets.env` | root:viska-server 0640 | `VISKA_SERVER_TOKEN=`, `OLLAMA_API_KEY=`, `OPENAI_COMPAT_API_KEY=` |
| `/etc/viska-server/prompts/{sv,en}.txt` | root:viska-server 0640 | optional prompt overrides (absent or empty = bundled) |
| `/etc/viska-server/install.env` | root 0644 | install profile: `ACCEL=cuda\|rocm\|cpu`, `EXPOSE=tailscale\|caddy\|none`, `PUBLIC_URL=` |
| `/var/lib/viska-server/` | viska-server 0750 (StateDirectory) | `models/<id>/`, `hf/`, `state.json` (measured VRAM per model, schema) |
| `/var/lib/viska-server-updater/` | root 0700 | `state.json` (last seq, bad versions), downloads |
| `/run/viska-server/control.sock` | viska-server 0660 (RuntimeDirectory) | local control socket (§9) |

System user `viska-server` (no login, home `/var/lib/viska-server`). ROCm adds the user to the
`video` and `render` groups.

## 3. Package

- Python package `viska_server`, distribution `viska-server`, version **0.3.2** (to tell it apart
  from viska_remote 0.1.x). Python ≥ 3.10, because Ubuntu 22.04 ships 3.10.
- Dependencies:
  - required: `fastapi`, `uvicorn[standard]`, `faster-whisper>=1.1`, `ctranslate2>=4.6`, `httpx`, `numpy`, `python-multipart`, `tomlkit`, `qrcode`, `cryptography`
  - extra `cuda`: `nvidia-cublas-cu12`, `nvidia-cudnn-cu12==9.*`, `nvidia-ml-py`
  - extra `dev`: `pytest`, `pytest-asyncio`, `ruff`, `mypy`
- Entry point `viska-server = viska_server.cli:main`.
- Modules:
  - `app.py`: HTTP/WS
  - `config.py`: TOML load, validate and migrate; secrets
  - `catalog.py`: vendored model catalog plus install/verify
  - `scheduler.py`: GPU scheduler and residency (§6)
  - `asr.py`: faster-whisper engine wrapper
  - `progressive.py`
  - `proofread/`: `base.py`, `ollama.py` (cloud and local), `openai_compat.py`
  - `prompts.py`
  - `textclean.py`
  - `control.py`: control socket
  - `sdnotify.py`
  - `stats.py`: hourly stats
  - `cli.py`
  - `updater.py`
  - `vendor/`: synced files (§12)
- `ctranslate2`, `faster_whisper` and `pynvml` are imported lazily. Importing `viska_server.app`
  must work without them, so tests run on macOS with fakes.

## 4. Protocol (HOST_PROTOCOL v1 plus these additive extensions)

- **`GET /health`** (no auth, no keyring, no network, no model access):
  `{"status":"ok","app":"viska","product":"viska-server","version":"0.3.2","model":<model id for auto>,"device":"cuda|rocm|cpu","compute_type":"int8_float16|...","ready":bool,"proofread":bool,"max_audio_seconds":int,"features":["client_prompt"?,"progressive"?,"opus"?,"meetings"?,"diarize"?]}`
  - `proofread_reason` is added only when `proofread` is false: `disabled`, `no_api_key` or `unreachable`.
  - `progressive` is listed only when `[server] progressive = true`.
  - `ready` means at least one configured language has an installed model.
  - Nothing else is exposed: no session counts, no paths.
- **`GET /v1/models`** (auth): the same shape as the desktop host, plus `state` per model
  (`gpu`, `cpu_parked`, `loading`, `unloaded`, `failed`) and a top-level `home`.
  `host_models` is the `[languages]` mapping and `effective` is what serves each language now.
- **`WS /v1/dictate`**: as in the protocol.
  - `start` accepts optional `prompt` (string, ≤ `max_prompt_chars`) and `progressive` (bool).
  - `end` accepts optional `prompt` (it overrides the value from `start`).
  - `ready` and the `too_long` WebSocket error include `"max_audio_seconds": int`, the configured host audio-length limit in seconds. Clients should treat this field as optional for compatibility with older hosts.
  - `/health` also includes this public limit; clients should treat it as optional.
  - The `ready` reply adds `"progressive": true|false`, meaning granted only when both the client asked and the config allows it.
  - The server may send `{"type":"partial","seq":n,"text":"<all text so far>"}` only to clients that were granted progressive.
  - The `result` adds `"prompt_source": "client"|"server"|"default"` when proofreading ran.
  - New error code? **No.** Too many sessions → `not_ready` with message `busy`, because unknown codes would confuse old clients.
- **`POST /v1/audio/transcriptions`**: OpenAI-compatible multipart transcription fields are described below.
  - Size is enforced on bytes actually streamed: `max_upload_mb`, default 64 → 413 `too_long`.
  - The upload is decoded by an ffmpeg pipe with decoding capped at `max_audio_seconds + 1` and PCM reading capped at `max_audio_seconds`; nothing is written to disk.
- **Client prompt semantics:** the prompt replaces the system prompt for the intuitive level. The server
  still adds the `<dictation>` frame and the unwrapping, so a client prompt can never disable the
  data framing.
  - Priority: client `prompt` (if `allow_client_prompt`) → `/etc/viska-server/prompts/<lang>.txt` (non-empty) → bundled `intuitive`.
  - When the prompt is too long: `bad_request`.
  - With `allow_client_prompt=false` the prompt is ignored, `prompt_source` reflects what was used, and a log line says `client_prompt_ignored`.
- **Auth:**
  - The token `VISKA_SERVER_TOKEN` is ≥ 32 characters and compared with `hmac.compare_digest`.
  - The `Authorization: Bearer` header is preferred; `?token=` is still accepted for WebSockets and masked in all logs.
  - Brute-force throttle: more than 10 auth failures per minute per client IP → 429 (WS: close 4429) for 60 s.
  - Client IP comes from `X-Forwarded-For` only when the peer is 127.0.0.1 (Caddy or Tailscale serve). The last address in the header is used: a single trusted local proxy (Caddy or tailscale serve) must append it. Other peers cannot supply the client IP. Use uvicorn `forwarded_allow_ips="127.0.0.1"`.
- **Limits:**
  - WS binary frames ≤ 1 MiB (uvicorn `ws_max_size=1048576`); text messages ≤ 32 KiB
  - 600 s audio (`too_long`); absolute session deadline 660 s; idle 30 s
  - `max_sessions` (default 4) concurrent WS sessions
  - uvicorn: `workers=1`, `timeout_keep_alive=5`, `limit_concurrency=64`, `ws_ping_interval=20`, `ws_ping_timeout=20`, `ws_per_message_deflate=False`, `timeout_graceful_shutdown=30`, `proxy_headers=True`, `access_log=False`
- **Privacy:** never log audio, text, prompt text or tokens; log only durations, sizes, codes and model ids.

### Use with other OpenAI-compatible clients

```sh
curl https://your-private-host.example/v1/audio/transcriptions \
  -H "Authorization: Bearer $VISKA_SERVER_TOKEN" \
  -F "file=@recording.wav" -F "model=whisper-1" \
  -F "language=en" -F "response_format=verbose_json"
```

The multipart `file` field is required. A catalog model ID selects that installed model; any unknown `model` string falls back to the effective language mapping. `language` defaults to `sv`; `prompt` is passed as `initial_prompt` to the ASR engine (its last 600 characters) unless `proofread=intuitive` is set, in which case it is the client's proofreading prompt (at most `max_prompt_chars`), and `temperature` is accepted but ignored. `response_format=json` defaults to `{"text":...}` (and retains Viska's `raw` when proofreading applies); `text` emits plain text, and `verbose_json` emits `{"task":"transcribe","language":...,"duration":...,"text":...}`. `proofread=intuitive` remains a Viska extension. Bearer-token authentication is required. There is no streaming or translation: only transcription, subject to the configured audio-length and upload-size limits.

## 5. config.toml (schema 1)

The installer writes this template with values filled in. Every key is commented in the file. Unknown
keys → warning; invalid values → the service refuses to start (exit 78) and `viska-server config check`
shows why. On SIGHUP the new file is validated first; when invalid, the old config is kept and an error is logged.

```toml
schema = 1

[server]
host = "127.0.0.1"           # Caddy / tailscale serve forward to this
port = 8765
public_url = ""              # shown by `viska-server pair`; set by the installer
max_sessions = 4
progressive = false          # allow "transcribe while speaking" for clients that ask for it

[languages]
# language code = catalog model id. No language is mandatory; one multilingual model may serve several.
sv = "kb-whisper-medium-ct2"
en = "whisper-medium-en-ct2"
auto = ""                    # model for lang=auto; "" = the model of the first language above

[memory]
home_model = "kb-whisper-medium-ct2"   # kept on the GPU; "" = none
gpu_budget_mb = 1500         # 0 = no Viska budget (only real free VRAM counts)
keep_home_on_gpu = true      # retain home on GPU despite budget when device has room
reserve_mb = 512             # always left free on the device
unload_after_minutes = 30    # non-home models idle this long are parked if RAM permits, else unloaded
return_home_after_minutes = 10   # restore a parked home model after this long without other languages
max_parked_models = 1        # models kept in CPU RAM

[device]
device = "auto"              # auto | cuda | rocm | cpu
compute_type = "auto"        # auto = int8_float16 on GPU, int8 on CPU
gpu_index = 0

[proofread]
enabled = true
provider = "ollama_cloud"    # ollama_cloud | ollama_local | openai_compatible
model = ""                   # "" = provider default (ollama_cloud: deepseek-v4.1-flash:1017, ollama_local: gemma4)
base_url = ""                # ollama_local default http://127.0.0.1:11434; required for openai_compatible
timeout_seconds = 8.0
max_timeout_seconds = 120.0
allow_client_prompt = true
max_prompt_chars = 4000
local_vram_mb = 0            # VRAM a local LLM on the same GPU uses; counted against gpu_budget_mb

[limits]
max_audio_seconds = 600
idle_timeout_seconds = 30
max_upload_mb = 64
auth_failures_per_minute = 10

[updates]
mode = "auto"                # auto | notify | off
window = "03:00-05:00"       # local time window for automatic installs
manifest_url = "https://getviska.app/server/manifest.json"
```

- Mutable state the service writes, such as measured footprints, lives in `/var/lib/viska-server/state.json` (atomic write).
- Updates never rewrite config.toml except through explicit schema migrations. Before such a migration the updater keeps `config.toml.bak-<old version>` and preserves comments (tomlkit).

## 6. GPU scheduler and residency

There is one scheduler object per process. It owns every load, park, restore, unload and inference.
Inference is serialized: **one inference at a time per GPU** on a dedicated single-thread executor
(`viska-gpu`). Load and unload work runs on that same thread, so it never races inference.

**Model states:**
- `UNLOADED → LOADING → GPU`
- `GPU → PARKING → CPU_PARKED → LOADING (restore) → GPU`
- `GPU → UNLOADED`, and `FAILED` (with a retry backoff of 60 s)

`GPU` is idle or busy, according to its lease count.

**Lease:**
- `async with scheduler.infer(model_id) as engine:` covers the whole `transcribe()` call **and the full
  iteration of faster-whisper's lazy segment generator**, plus closing the generator on cancel.
- Parking or unloading requires zero leases and no queued job for that model.
- A timer never interrupts a lease.

**Parking:**
- Park with `whisper_model.model.unload_model(to_cpu=True)`; restore with `.load_model()`.
- After each call, check `model_is_loaded` and treat a mismatch as failure: fully unload and reload from disk.
- `max_parked_models` bounds CPU RAM.

**Admission (ensure model M is on the GPU before an inference):**
1. Let `need = footprint(M)`. Footprint is the measured value from state.json for the key
   (model id, compute type, GPU name, ctranslate2 version). Without a measurement, use catalog
   size × 1.3 + 300 MB for the inference peak.
2. The budget check is `sum(footprint of GPU models) + need + local_vram_mb ≤ gpu_budget_mb` (skipped when the budget is 0).
   The device check is `nvml free − reserve_mb ≥ need`, and is skipped without NVML.
3. If either check fails, unload idle non-home GPU models least recently used first until both pass.
   With `keep_home_on_gpu = true` (the default), if only the budget still fails and the home model
   is on the GPU, keep home resident and load the other language beside it. If the device check
   fails, park home to CPU if `max_parked_models` allows, otherwise unload it. With
   `keep_home_on_gpu = false`, park or unload home for a budget failure too, as before.
4. If admission still fails (the device check must pass even when keeping home), return
   `not_ready` with message `insufficient_gpu_memory`, and log it.
5. A model that is larger than the budget on its own is still loaded when the device check passes, and a WARNING is logged once.
   **Owner intent:** the budget is a soft target that triggers parking; it must never refuse the only model.

**Fairness:**
- Jobs are queued per session, round-robin across sessions, with a bounded queue depth of 32 → `not_ready`/`busy`.
- The scheduler prefers to run queued jobs for the model already on the GPU. After 2 consecutive jobs, if another model has waiting jobs, it switches, so no language starves.
- The home model is restored only when the queue is empty.

**Prefetch:**
- WS `start` calls `scheduler.prefetch(model_id)`, a soft hint: it loads or restores while the user speaks, but only if the queue is idle.
- If the GPU is busy, the prefetch is queued behind the current jobs. It never pre-empts them.

**Reaper (every 15 s):**
- Park non-home models idle longer than `unload_after_minutes` in CPU RAM if below `max_parked_models`; otherwise unload them. A parked model is restored for its next request.
- If the home model is parked or unloaded and no non-home job ran for `return_home_after_minutes`, evict the non-home models and restore home.
- At startup the home model is loaded eagerly, followed by a 1 s warm-up decode.

**Measurement:**
- With NVML, measure process memory before load and after load plus the warm-up, using `nvmlDeviceGetComputeRunningProcesses` filtered on the process PID.
- Store the peak after the first real inference as the footprint.

**Allocator:** the unit file sets `CT2_CUDA_ALLOCATOR=cuda_malloc_async`.

**Fatal GPU errors:**
- Exceptions whose text contains `illegal memory access`, `device-side assert`, `unspecified launch failure`, `GPU is lost`, `CUDA_ERROR_LAUNCH_FAILED` or `cudaErrorIllegalAddress` are fatal.
- On a fatal error: log CRITICAL `gpu_fatal`, stop the watchdog pings, and `os._exit(70)`. systemd restarts the service.
- **CUDA out of memory:** evict everything except M, retry once, then return `not_ready`.

## 7. Progressive transcription (off by default)

Progressive transcription is granted only when `[server] progressive = true` and the client sends `"progressive": true` in `start`.

**Segmenting:**
- Every 2 s of new audio, run Silero VAD (faster-whisper's `get_speech_timestamps`, one reused session) over the unprocessed buffer.
- Once ≥ 15 s of unprocessed audio exists, cut at the end of the first silence of ≥ 600 ms after the 15 s mark.
- If none is found by 30 s, cut at the longest silence within 20–30 s, or hard-cut at 30 s.
- Cuts are sample offsets. Each sample belongs to exactly one segment; there is no overlap.

**Transcription:**
- Each segment is queued in order as a scheduler job of the session.
- `initial_prompt` is the last ≤ 200 characters of the previous segments' text. It resets after a silence of ≥ 3 s.
- `condition_on_previous_text=False` stays.
- A `partial` message is sent after each segment.
- Partials are raw text. Proofreading runs once, after the tail, on the whole transcript; never per segment, because the intuitive prompt needs the full context.

**At `end`:**
- The tail is transcribed and the segment texts are joined with single spaces.
- **If `end.lang` differs from `start.lang`**: throw away all segment results and transcribe the whole buffer with the new language's model.

**Other rules:**
- **cancel / disconnect:** drop queued jobs; ignore the result of a job that is already running.
- Proofreading runs once, on the joined text.
- Never more than one in-flight segment job per session. The backlog is capped at eight segments; on saturation further segmentation stops and the complete original audio is transcribed at `end`.

## 8. Proofreading providers

- **Common:**
  - One `httpx.Client` per provider configuration is reused and rebuilt only on config reload. Each request uses `min(max_timeout_seconds, timeout_seconds + len(raw_text) / 60.0)` (connect ≤ 3 s); when the deadline expires the outstanding provider transport is closed.
  - Calls run on an `viska-io` executor with 4 workers.
  - `/health` reads a cached availability that a background task refreshes every 30 s and after reload. The check: key present, plus a cheap reachability probe (local `GET /api/version`; cloud: none, a key is enough).
- **`ollama_cloud`:**
  - `POST https://ollama.com/api/chat`, `Authorization: Bearer $OLLAMA_API_KEY`
  - `think:false`, `stream:false`, `options.temperature=0`
  - default model `deepseek-v4.1-flash:1017`
- **`ollama_local`:** `base_url` (default `http://127.0.0.1:11434`) `/api/chat`, same body, default model `gemma4`.
- **`openai_compatible`:**
  - `base_url` + `/v1/chat/completions`, optional `Authorization: Bearer $OPENAI_COMPAT_API_KEY`
  - `temperature=0`; the model is required
  - for vLLM, llama.cpp server, LM Studio and the like
- **Messages:** system = prompt (§4 priority) + `\n\n` + frame; user = `wrap_dictation(text)`. Output passes through `unwrap_dictation` and strip. An empty output → `proofread_failed`.
- **Warnings** as in the protocol: `proofread_failed`, `proofread_timeout`, `proofread_unavailable`.

## 9. Control socket, watchdog, stats

**Control socket:**
- `/run/viska-server/control.sock`, mode 0660, owner viska-server.
- Peer credentials (`SO_PEERCRED`) must be uid 0 or the service uid.
- Line protocol of JSON objects:
  - `{"cmd":"status"}` → version, uptime, device/compute, active and total sessions; catalog/installed/mapped model residency, measured VRAM, leases and idle seconds; GPU total/free, budget/reserve; effective language mappings and fallback; proofreading availability/reason and deadlines; limits; five latest error codes and UTC timestamps; updater mode and saved check/result if available.
  - `{"cmd":"selftest"}` → scheduler-leased inference on two seconds of synthetic 440 Hz audio; model, device, compute type, load and inference time and process VRAM, or a diagnostic error.
  - The root-only updater state stays private; the updater writes only last-check time and result to a readable `/var/lib/viska-server/updater-status.json` for status reporting.
  - `{"cmd":"drain","timeout":600}` → stops admitting new sessions (new ones get `not_ready`/`busy`), waits until there are 0 sessions and 0 jobs, replies `{"ok":true}` or `{"ok":false,"active":n}` on timeout
  - `{"cmd":"resume"}`
- The CLI and the updater use it.

**Watchdog and lifecycle:**
- `Type=notify`. `READY=1` is sent after the socket is bound and config, catalog and home-model load have been attempted. The home-model load may fail; then the service is ready but the model state is `failed`.
- `WATCHDOG=1` every 20 s from an asyncio task, and only if both hold:
  - (a) the loop is responsive (the task itself ran on time, with lag under 5 s)
  - (b) any running GPU job has been running for less than `max(120 s, 3 × audio duration)`

  Otherwise the pings stop and systemd restarts the service after `WatchdogSec=60`.
- `STOPPING=1` on shutdown.

**Stats:** hourly INFO line `stats rss_mb= vram_proc_mb= vram_free_mb= gpu_models= parked= sessions_total= jobs_total= errors_total= queue_max=`.

## 10. CLI (`viska-server`)

Commands that change state need root and say so when it is missing. Config edits use tomlkit, so comments
are kept; the file is validated and then the service is reloaded (`systemctl reload viska-server`).

| Command | Effect |
|---|---|
| `serve` | run the service (systemd ExecStart) |
| `selftest` | run synthetic audio through the running service and scheduler; exit 0 on success, 1 on inference failure, 2 if the service is stopped |
| `status [--json]` | human-readable summary or identical control-socket data as JSON |
| `config check` / `config show` / `config get KEY` / `config set KEY VALUE` / `config edit` | `edit` opens `$EDITOR`, validates, reloads |
| `models list` | catalog with installed / state / languages / size |
| `models install ID…` | download with sha256 verification into `/var/lib/viska-server/models/ID`, chown to the service user |
| `models remove ID` | refuses if the model is mapped |
| `models use LANG ID` | sets `[languages]`, installs if needed |
| `models unuse LANG` | |
| `models home ID\|none` | |
| `models budget MB` | |
| `prompt show [sv\|en]` / `prompt edit [sv\|en]` / `prompt reset [sv\|en]` | `edit` pre-fills the bundled prompt |
| `token show` | needs root; prints a warning first |
| `token rotate` | writes secrets.env, reloads; warns that clients must re-pair |
| `pair` | pairing link `viska-voice://pair?url=…&token=…` plus a terminal QR code (`qrcode` ASCII); needs root |
| `keys set ollama\|openai` | reads the key from stdin without echo, writes secrets.env, reloads |
| `update` | `systemctl start viska-server-update.service`, then follows the journal |
| `update --check` | asks the updater for the available version without installing |
| `doctor` | checks: OS, systemd, driver and `nvidia-smi`, CUDA libraries importable, `ctranslate2.get_cuda_device_count()`, ROCm devices, config validity, mapped models installed, port listening, `/health`, Tailscale/Caddy status, disk space in `/var/lib`, clock sync |
| `migrate` | run by the updater: migrates config schema and state |
| `version` | |

## 11. Install, update, uninstall

**`deploy/install.sh`** (bash, `set -euo pipefail`, shellcheck-clean, idempotent):
- Run as `curl -fsSL https://getviska.app/server/install.sh | sudo bash -s -- [flags]`. Users who don't
  want to pipe into bash can download it, check its `.sig` with the published key, and run it.
- **Flags:**
  - `--yes` (non-interactive defaults)
  - `--expose tailscale|caddy|none`, `--domain DOMAIN` (implies caddy), `--public-port N` (tailscale: 443|8443|10000, default 443)
  - `--accel auto|cuda|rocm|cpu`, `--cpu` (explicit CPU override)
  - `--languages sv,en`, `--model LANG=ID` (repeatable), `--home ID|none`, `--budget MB`
  - `--wheel PATH` (local/offline install)
  - `--manifest-url URL`
  - `--ct2-wheel PATH|URL` (ROCm)
  - `--uninstall` delegates to the uninstall script
- Interactive prompts read `/dev/tty`. With `--yes`: sv=`kb-whisper-medium-ct2`, en=`whisper-medium-en-ct2`, home=`kb-whisper-medium-ct2`, budget 1500, expose=tailscale if `tailscale` is installed, else none.
- **Steps:**
  1. Preflight: root, systemd, Ubuntu/Debian, arch x86_64, Python ≥ 3.10 with venv (`apt-get install -y python3-venv` if missing), free disk ≥ 10 GB in `/opt` and `/var/lib`, `ffmpeg` (apt).
  2. Accelerator detection:
     - `nvidia-smi` works → cuda. No driver but an NVIDIA PCI device (detected via lspci or PCI sysfs) → print the exact driver install advice (`ubuntu-drivers install`) and stop.
     - `/dev/kfd` and `rocminfo` → rocm (experimental).
     - Otherwise cpu after a confirmation.
  3. Create the user and directories (§2).
  4. Fetch the manifest and `.sig`, verify the Ed25519 signature with the pinned public key embedded in the script, using `openssl pkeyutl -verify -pubin -rawin` (OpenSSL ≥ 3). Download the wheel and check size and sha256.
  5. Create the release venv. Install `wheel[cuda]` for cuda; for rocm, install the plain wheel and then the given ROCm `ctranslate2` wheel (stop with a clear message if none was given); install the plain wheel for cpu. Write the launcher and the `current` symlink.
  6. Write config.toml from the template **only if it is absent**, using the chosen values. Write secrets.env only if it is absent:
     - generate the token with `openssl rand -base64 48 | tr -d '\n/+='`, cut to 48 characters
     - if the provider is ollama_cloud and the run is interactive, ask for the Ollama key without echo
  7. **Migrate from viska-remote:**
     - If `/etc/viska-remote/env` exists, import `VISKA_REMOTE_TOKEN` → `VISKA_SERVER_TOKEN` (so paired phones keep working) and `OLLAMA_API_KEY`.
     - Offer to `systemctl disable --now viska-remote`; with `--yes` this happens automatically, because the port would clash.
  8. Install the units, `daemon-reload`, `viska-server models install <mapped ids>` and `enable --now viska-server`, then wait ≤ 300 s for `/health` ready.
  9. **Expose:**
     - tailscale: `tailscale serve --bg --https=<port> http://127.0.0.1:8765`, with `PUBLIC_URL` from `tailscale status --json`.
     - caddy: install Caddy from its official apt repo and write `/etc/caddy/Caddyfile.d/viska-server.caddy`, imported by the main Caddyfile:
       - `reverse_proxy 127.0.0.1:8765`
       - `request_body max_size 64MB`
       - headers `Strict-Transport-Security max-age=31536000`, `X-Content-Type-Options nosniff`, `-Server`
       - a log filter that deletes the `token` query

       Open ufw 80/443 if ufw is active, and reload Caddy.
  10. After readiness, run `viska-server selftest` and include its output in the summary. Exit nonzero with an explicit installed-but-not-transcribing warning when readiness or inference fails. Run `viska-server pair` when `public_url` is configured; otherwise print the local address and instructions to set an address before pairing.
  11. Write install.env and enable the update timer.

**Units (`deploy/systemd/`):**
- `viska-server.service`:
  - `Type=notify`, `NotifyAccess=main`, `User`/`Group=viska-server`
  - `ExecStart=/opt/viska-server/bin/viska-server serve`, `ExecReload=/bin/kill -HUP $MAINPID`
  - environment: `HF_HOME=/var/lib/viska-server/hf`, `CT2_CUDA_ALLOCATOR=cuda_malloc_async`, `PYTHONUNBUFFERED=1`
  - `Restart=always`, `RestartSec=5`, `WatchdogSec=60`, `TimeoutStartSec=600`, `TimeoutStopSec=40`, `OOMPolicy=kill`
  - `StateDirectory=viska-server`, `RuntimeDirectory=viska-server`, `RuntimeDirectoryMode=0750`
  - hardening: `NoNewPrivileges=yes`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=no`, `CapabilityBoundingSet=`, `RestrictSUIDSGID=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `LockPersonality=yes`, `RestrictRealtime=yes`, `ReadWritePaths=/var/lib/viska-server`
  - The installer adds a drop-in `10-memory.conf` with `MemoryHigh` = 70 % and `MemoryMax` = 85 % of RAM, plus `MemorySwapMax=0`, and for rocm a drop-in `20-rocm.conf` with `SupplementaryGroups=video render`.
- `viska-server-update.service`: `Type=oneshot`, root, `ExecStart=/opt/viska-server/bin/viska-server-updater`, `Nice=10`.
- `viska-server-update.timer`: `OnCalendar=*-*-* 03:30`, `RandomizedDelaySec=45min`, `Persistent=true`.

**Updater** (`viska_server/updater.py`, run as root by the oneshot; uses only the stdlib, `cryptography` and `httpx`):
1. Take `flock /run/viska-server-update.lock`. Read `[updates]`; with `mode=off` (unless started manually, indicated by `/run/viska-server-update.manual` consumed once) the updater exits.
2. Fetch the manifest JSON and `manifest.json.sig`, with timeouts and a 64 KiB cap. Verify Ed25519 against `viska_server/keys/release-ed25519.pub` from the **current** release, which is root-owned.
   - Manifest fields: `{"product":"viska-server","seq":int,"version":"x.y.z","released":"ISO","wheel":{"url":"https://getviska.app/downloads/...whl","sha256":"…","size":int},"min_python":"3.10","notes":"…"}`
   - Refuse when `product` is wrong, when `seq` ≤ the stored seq (downgrade protection), or when the version is in `bad_versions`.
3. `mode=notify` → log the available version and exit. `mode=auto` and a timer start outside `window` → exit, so the next timer run tries again. A manual `update` ignores the window.
4. Download the wheel (≤ 200 MB) and check size and sha256. Build `/opt/viska-server/releases/<v>.tmp`, install the wheel with the extras from install.env, and rename the directory to `<v>`.
5. Send `drain` (timeout 600 s); if active sessions remain, `resume` and exit, so the next run retries.
6. Back up config.toml, run `<new>/bin/viska-server migrate`, switch `current` atomically (`ln -sfn` to a tmp name, then `mv -T`), and `systemctl restart viska-server`.
7. Health gate: `/health` on the configured bind address and port must return `ready:true` and the control `status` must show the home model in `gpu` (if one is configured) within 300 s.
   - **On failure:** switch `current` back, restore the config backup, restart, add the version to `bad_versions`, log an ERROR and exit 1.
   - **On success:** store the seq and keep the previous release plus the current one; delete older releases.

**`deploy/uninstall.sh`:** stops and disables the units and removes them, the launcher and the symlink. `--purge` also removes `/opt/viska-server`, `/etc/viska-server`, `/var/lib/viska-server` and the user. It never touches Caddy or Tailscale config beyond our own snippet and `tailscale serve reset` (that one only after a prompt).

**Release (`scripts/release.py`, on the developer Mac):**
- Builds the wheel (`python -m build`).
- Writes the manifest with the next seq.
- Signs it with the private key from `$VISKA_SERVER_SIGNING_KEY`, default `~/.config/viska-release/viska-server-ed25519.pem`, which is never in a repo.
- Writes `manifest.json`, `manifest.json.sig` (raw signature, base64) and `install.sh.sig` into an output dir that the website repo publishes.
- `scripts/keygen.py` creates the key pair once and prints only the public key.

## 12. Shared contract with Viska Desktop

- `vendor/` holds `prompts/sv.json`, `prompts/en.json`, `hallucinations.json`, `models.json` (CT2 entries only, schema unchanged) and `HOST_PROTOCOL.md`, plus `SOURCE.json` with the source repo commit and the sha256 of each file.
- `scripts/sync-shared.sh` copies the files from `../desktop`, then rewrites `SOURCE.json`.
- `tests/test_shared_sync.py` checks the vendored files against `SOURCE.json`. When `../desktop` exists, it also compares them with the desktop files and fails with a "run scripts/sync-shared.sh" hint.

## 13. Tests

- Plain pytest, no GPU. Fakes: `FakeEngine` (deterministic text from audio length, configurable latency and failure), `FakeNVML`, `FakeProvider`.
- **Coverage:**
  - every protocol message and error, plus auth throttle
  - client prompt priority and limits
  - progressive: segmenting with synthetic audio (tone/silence), partial ordering, lang-change fallback, cancel
  - scheduler: budget and eviction order, home parking and restore, return-home timer, fairness, no unload during a lease, an oversized model is still loaded, OOM retry, fatal error → exit hook
  - config: validation, SIGHUP reload keeps the old config when the new one is invalid, migrations
  - CLI: `config set` keeps comments, `models use`, `prompt edit` with `EDITOR` stubbed, `token rotate`, `pair` output
  - control socket: drain/resume, peercred check mocked
  - updater: signature ok or bad, downgrade refused, sha mismatch, drain refusal, rollback on a failed health gate (all with a fake filesystem root and stubbed systemctl)
  - sdnotify
  - **soak** (`tests/test_soak.py`): 2 000 WS dictations plus 2 000 uploads by default (`SOAK_N` env to raise) against FakeEngine. Assert that `threading.active_count()` stays stable (±2) and that tracemalloc growth is under 20 MB.
- **Shell:** `shellcheck deploy/*.sh` and `bats tests/deploy/`, with `install.sh` run against `VISKA_SERVER_ROOT=<tmp>` (every absolute path is prefixed) and stub commands on PATH.
- **Gate:** `ruff check . && mypy viska_server && pytest`, plus `shellcheck` and `bats` when installed.
