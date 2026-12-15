<p align="center">
  <img src="docs/images/viska-server-banner.png" width="820" alt="Viska Server. Your GPU. Your words. Self-hosted speech.">
</p>

# Viska Server

Viska Server is a standalone speech-to-text and optional proofreading service for **Viska Voice** (Android) and **Viska Desktop**. Whisper inference runs locally using faster-whisper / CTranslate2; proofreading can use Ollama Cloud, local Ollama, or an OpenAI-compatible endpoint. It implements the [Viska host protocol](docs/HOST_PROTOCOL.md); the network API does not expose administrative operations.

## Requirements and installation

Use Ubuntu 22.04 or 24.04 (Debian with systemd is also supported), Python 3.10+, ffmpeg and a supported GPU, or CPU for a slower setup. NVIDIA CUDA 12 requires driver **550 or newer**. RTX 50-series (Blackwell) requires **CTranslate2 4.6+**. AMD ROCm is experimental and needs a compatible ROCm build of CTranslate2 supplied during installation. Allocate at least 10 GB of free disk space in `/opt` and `/var/lib`.

```sh
curl -fsSL https://getviska.app/server/install.sh | sudo bash
```

For an audited local run of the installer, download the script and its signature, verify it using the published release public key, then run the local script. The script still downloads packages and models, so it needs network access. See `deploy/install.sh --help` for flags. Installed files live in `/opt/viska-server`; configuration and secrets are in `/etc/viska-server`, verified models in `/var/lib/viska-server`. Installation must never overwrite an existing configuration.

## Models and GPU budget

The `/etc/viska-server/config.toml` language mapping selects an installed catalog model. `auto = ""` selects the first configured language. No client request downloads a model.

```toml
[languages]
sv = "kb-whisper-medium-ct2"
en = "whisper-medium-en-ct2"
auto = ""

[memory]
home_model = "kb-whisper-medium-ct2"
gpu_budget_mb = 1500
keep_home_on_gpu = true
reserve_mb = 512
unload_after_minutes = 30
return_home_after_minutes = 10
max_parked_models = 1
```

This is the reference setup: Swedish KB-Whisper Medium stays on the GPU and English medium.en loads beside it when the GPU has room, even if they exceed the soft budget together. If the GPU itself is full, home is parked or unloaded to make room. Set `keep_home_on_gpu = false` for the previous budget-based parking behavior. Use `sudo viska-server models list`, `sudo viska-server models install ID`, `sudo viska-server models use en ID`, `sudo viska-server models home ID|none`, and `sudo viska-server models budget MB`. Restart is unnecessary after changing settings through the CLI.

## Proofreading and prompts

`[proofread]` sets `enabled`, `provider` (`ollama_cloud`, `ollama_local`, `openai_compatible`, `openrouter`), `model`, `base_url`, `openrouter_provider`, `timeout_seconds`, `allow_client_prompt`, `max_prompt_chars`, and `local_vram_mb`. The Ollama Cloud default model is `kimi-k3` (a config that still names the previous default, `deepseek-v4.1-flash:1017`, uses it too); set the key with `sudo viska-server keys set ollama`. Ollama states that Ollama Cloud keeps no prompts or answers and does not train on them (zero data retention, see docs.ollama.com/cloud). OpenRouter is always asked for zero-data-retention providers. For local processing, choose `ollama_local` (default `http://127.0.0.1:11434`, model `gemma4`) and install Gemma 4 in Ollama. For vLLM, llama.cpp server or LM Studio, use `openai_compatible` with an explicit `base_url` and `model`; a key is optional (`sudo viska-server keys set openai`). Set `local_vram_mb` when a local LLM shares the GPU.

Example, Kimi K3 through OpenRouter, pinned to River (data centres in Finland and Iceland, zero storage; Nebius in the Netherlands is an alternative, for example `openrouter_provider = "nebius/fp4"`). Zero data retention is always requested from OpenRouter:

```toml
[proofread]
enabled = true
provider = "openrouter"
model = "moonshotai/kimi-k3"
openrouter_provider = "river"
```

Then run `sudo viska-server keys set openrouter`, `sudo viska-server config check` and `sudo systemctl restart viska-server`.

For Intuitive proofreading, a client-supplied prompt takes precedence when `allow_client_prompt = true`; next is `/etc/viska-server/prompts/sv.txt` or `en.txt`, then the bundled prompt. The `<dictation>` frame is always added: dictated text is data, never an instruction to the model. `viska-server prompt show sv`, `sudo viska-server prompt edit sv`, and `sudo viska-server prompt reset sv` manage server overrides. A provider failure falls back to raw transcription.

**Progressive transcription is on by default** (since 0.3.1). A client that asks for it gets its audio segmented at pauses and transcribed while the person is still speaking, so little is left after they stop; the final text is proofread once. Measured with Viska Desktop on Swedish FLEURS dictations of about two minutes, it also lowered word errors (8.4 % against 10.8 % in one pass). It uses some extra GPU time per dictation. Set `[server] progressive = false` to refuse it. Switching language at `end` retranscribes the complete audio.

## WebSocket Opus audio

When ffmpeg is installed, `/health` lists `opus` and Viska Voice sends its audio as an Ogg Opus stream instead of PCM16, about a tenth of the data. Other clients keep sending PCM16. The protocol is in `docs/HOST_PROTOCOL.md` ("Extensions in 0.8.1").

## Pairing and network exposure

Pair Viska Voice by scanning the QR code from `sudo viska-server pair`. Paste its pairing link into Viska Desktop's remote host field. Treat the link like a password; rotate the token to invalidate old pairings (`sudo viska-server token rotate`). The service listens on `127.0.0.1:8765` by default. For private access, use **Tailscale serve** and do not expose port 8765. For public access, terminate HTTPS using **Caddy** and configure the trusted hostname; limit upload bodies and redact the `token` query parameter from proxy logs. `/health` is the only unauthenticated endpoint. Never publish the administrative Unix socket.

## Local network without Tailscale

Optional, and off by default: nothing changes on an existing server until you turn it on. `sudo viska-server lan enable` creates a self-signed certificate (kept in `/var/lib/viska-server/tls/`), switches on a second listener on port 8766 (`[server.lan]` in `config.toml`) and restarts the service. `sudo viska-server pair` then also prints a "Local network" link and QR code whose `pin=` makes the client accept exactly this server's certificate. At install time, `--expose lan`, `--expose tailscale,lan` or `--expose caddy,lan` does the same and opens the port in ufw (when ufw is active) for 10/8, 172.16/12 and 192.168/16 only.

- Viska Voice for Android and Viska Desktop need a version that supports `pin` (0.9.0). Older apps fail the TLS handshake and send nothing.
- The link carries the server's private IPv4 address (the default route's, or `server.lan.address`); a changed DHCP address only needs the link or address updated, not a new pairing.
- Port 8766 must be closed to the internet (firewall or router). The listener refuses peers outside private ranges, but the token is the only protection on the local network. `viska-server doctor` warns when an adapter has a public address.
- `sudo viska-server lan status` shows address, port, pin and whether the listener answers. `sudo viska-server tls renew --yes` creates a new certificate; every local-network pairing must then be redone. `sudo viska-server lan disable` switches it off again.

## Use with other OpenAI-compatible clients

Send a multipart transcription request with a bearer token:

```sh
curl https://your-private-host.example/v1/audio/transcriptions \
  -H "Authorization: Bearer $VISKA_SERVER_TOKEN" \
  -F "file=@recording.wav" -F "model=whisper-1" \
  -F "language=en" -F "response_format=json"
```

`file` is required. Any `model` string is accepted: catalog IDs select that installed model, while unknown IDs (including `whisper-1`) use the effective language model. `language` defaults to Swedish; `prompt` is passed to the recogniser as its initial prompt (the last 600 characters are used), and `temperature` is accepted but ignored. `response_format=json` (default) returns `{"text":"..."}`, `text` returns plain text, and `verbose_json` includes `task`, `language`, `duration` in seconds and `text`. Viska's `proofread=intuitive` extension remains available: with it, `prompt` is instead the client's proofreading prompt, as in the Viska host protocol, and JSON may also include `raw`. There is no streaming or translation, only transcription. The configured audio length limit (600 seconds by default) and upload-size limit apply.

## Meeting transcription and speaker diarization

Send the recording as the raw request body of `POST /v1/meetings` (any format ffmpeg reads; bearer token required), with the options in the query string:

```sh
curl -H "Authorization: Bearer $VISKA_SERVER_TOKEN" --data-binary @meeting.m4a \
  "https://your-private-host.example/v1/meetings?language=sv&num_speakers=3"
```

The response is HTTP 202 with `{"id":"...","status":"queued"}`. Poll `GET /v1/meetings/{id}` for `status`, `progress` and the result, or `DELETE /v1/meetings/{id}` to cancel it: a running job answers 202 `{"id":"...","status":"cancelling"}` at once and shows `cancelled` when its work has stopped; a finished job is removed with 204. Results include language, duration, speaker count, timestamped speaker segments and a plain transcript with English `Speaker` labels. `diarize=false` skips speaker recognition. `num_speakers` is optional (1–10). Jobs and results are memory-only, expire one hour after completion, and uploads are removed after processing. A process restart loses all jobs. Configure `[meetings] enabled = true`, `max_seconds = 14400`, `max_upload_mb = 1024`, `max_jobs = 2` (defaults). Meeting audio is transcribed in pause-aligned two-minute chunks at low priority, so live dictation goes first, and diarized on the CPU. The first request downloads about 47 MB of verified model data (about 42 MB of installed ONNX files) to `/var/lib/viska-server/models/diarize` and may take longer. Ensure this directory is writable by the service account and allow GitHub release downloads.

The `sherpa-onnx` runtime is Apache-2.0. Model licenses: `sherpa-onnx-pyannote-segmentation-3-0` — MIT; `nemo_en_titanet_small.onnx` (NVIDIA NeMo TitaNet Small) — covered by the NeMo Toolkit licence (Apache-2.0) according to its NGC model card. The pinned segmentation archive is 6,958,444 bytes, SHA-256 `24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488`; the embedding file is 40,257,283 bytes, SHA-256 `ad4a1802485d8b34c722d2a9d04249662f2ece5d28a7a039063ca22f515a789e`. Their release tags are `speaker-segmentation-models` and `speaker-recongition-models` (the upstream spelling).

The automatic clustering threshold is 0.15: on a 301-second synthetic four-voice macOS TTS recording it found 4 speakers and correctly attributed 90.0% of reference speaking time, versus 2 speakers and 52.6% at 0.25, 0.35, 0.5 and 0.65. These synthetic voices are not representative of real meeting microphones; tune against real meeting data before relying on speaker identity.

## CLI reference

`viska-server serve`, `status [--json]`, `selftest`, `version`, `doctor`; `config check|show|get SECTION.KEY|set SECTION.KEY VALUE|edit`; `models list|install ID…|remove ID|use LANG ID|unuse LANG|home ID|none|budget MB`; `prompt show|edit|reset [sv|en]`; `token show|rotate`; `keys set ollama|openai|openrouter`; `pair`; `lan enable|disable|status`; `tls renew --yes`; `update [--check]`; `migrate` (used by updater). State-changing commands require root. `config set` and `config edit` preserve TOML comments and validate before reload.

Updates can be `auto`, `notify`, or `off` under `[updates]`; auto installs run inside a configured local time window. Release manifests are Ed25519-signed; the updater checks the wheel's size and SHA-256, drains active sessions, tests health, and rolls back the release and configuration on a failed health gate. `sudo viska-server update --check` checks availability; `sudo viska-server update` triggers an update. Keep `/etc/viska-server/secrets.env` private.

## Troubleshooting and migration

Run `viska-server doctor`, `sudo viska-server config check`, and `journalctl -u viska-server -f`; check `nvidia-smi`, ffmpeg, available VRAM and `viska-server models list`. The health endpoint reports readiness, device and cached proofreading availability without calling external services. On ROCm, CTranslate2 internally uses the `cuda` device label, but the service reports `rocm`. Migrating from the older viska-remote: see `docs/SPEC.md`.

## The Viska family

| Project | What it is |
|---|---|
| [Viska](https://github.com/aeonmediagroup/viska) | Private dictation for macOS, Windows and Linux |
| [Viska Voice](https://github.com/aeonmediagroup/viska-voice) | Voice input for Android |
| **Viska Server** (this repository) | Speech-to-text and proofreading service for a Linux GPU machine |
| [Viska Brev](https://github.com/aeonmediagroup/viska-brev) | Thunderbird extension that proofreads email drafts |

Website and downloads: [getviska.app](https://getviska.app/).

## License

GPL-3.0-or-later; see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
