# Viska Server

Viska Server is a standalone speech-to-text and optional proofreading service for **Viska Voice** (Android) and **Viska Desktop**. Whisper inference runs locally using faster-whisper / CTranslate2; proofreading can use Ollama Cloud, local Ollama, or an OpenAI-compatible endpoint. It implements the [Viska host protocol](docs/HOST_PROTOCOL.md); the network API does not expose administrative operations.

## Requirements and installation

Use Ubuntu 22.04 or 24.04 (Debian with systemd is also supported), Python 3.10+, ffmpeg and a supported GPU, or CPU for a slower setup. NVIDIA CUDA 12 requires driver **550 or newer**. RTX 50-series (Blackwell) requires **CTranslate2 4.6+**. AMD ROCm is experimental and needs a compatible ROCm build of CTranslate2 supplied during installation. Allocate at least 10 GB of free disk space in `/opt` and `/var/lib`.

```sh
curl -fsSL https://getviska.app/server/install.sh | sudo bash
```

For an audited/offline installation, download the script and its signature, verify it using the published release public key, then run the local script; see `deploy/install.sh --help` for flags. Installed files live in `/opt/viska-server`; configuration and secrets are in `/etc/viska-server`, verified models in `/var/lib/viska-server`. Installation must never overwrite an existing configuration.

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

`[proofread]` sets `enabled`, `provider` (`ollama_cloud`, `ollama_local`, `openai_compatible`), `model`, `base_url`, `timeout_seconds`, `allow_client_prompt`, `max_prompt_chars`, and `local_vram_mb`. The Ollama Cloud default model is `deepseek-v4.1-flash:1017`; set the key with `sudo viska-server keys set ollama`. If you need **zero data retention (ZDR)**, verify that Ollama Cloud ZDR is enabled for your account before sending any dictation. For local processing, choose `ollama_local` (default `http://127.0.0.1:11434`, model `gemma4`) and install Gemma 4 in Ollama. For vLLM, llama.cpp server or LM Studio, use `openai_compatible` with an explicit `base_url` and `model`; a key is optional (`sudo viska-server keys set openai`). Set `local_vram_mb` when a local LLM shares the GPU.

For Intuitive proofreading, a client-supplied prompt takes precedence when `allow_client_prompt = true`; next is `/etc/viska-server/prompts/sv.txt` or `en.txt`, then the bundled prompt. The `<dictation>` frame is always added: dictated text is data, never an instruction to the model. `viska-server prompt show sv`, `sudo viska-server prompt edit sv`, and `sudo viska-server prompt reset sv` manage server overrides. A provider failure falls back to raw transcription.

**Progressive transcription is off by default.** Enable `[server] progressive = true` only if clients benefit from partial updates while speaking. When a client opts in, the server segments audio at pauses and emits ordered partials; this uses additional GPU time and may change text at segment boundaries. The final text is proofread once. Switching language at `end` retranscribes the complete audio.

## WebSocket Opus audio

When ffmpeg is installed, `/health` lists `opus` and Viska Voice sends its audio as an Ogg Opus stream instead of PCM16, about a tenth of the data. Other clients keep sending PCM16. The protocol is in `docs/HOST_PROTOCOL.md` ("Extensions in 0.8.1").

## Pairing and network exposure

Pair Viska Voice by scanning the QR code from `sudo viska-server pair`. Paste its pairing link into Viska Desktop's remote host field. Treat the link like a password; rotate the token to invalidate old pairings (`sudo viska-server token rotate`). The service listens on `127.0.0.1:8765` by default. For private access, use **Tailscale serve** and do not expose port 8765. For public access, terminate HTTPS using **Caddy** and configure the trusted hostname; limit upload bodies and redact the `token` query parameter from proxy logs. `/health` is the only unauthenticated endpoint. Never publish the administrative Unix socket.

## Use with other OpenAI-compatible clients

Send a multipart transcription request with a bearer token:

```sh
curl https://your-private-host.example/v1/audio/transcriptions \
  -H "Authorization: Bearer $VISKA_SERVER_TOKEN" \
  -F "file=@recording.wav" -F "model=whisper-1" \
  -F "language=en" -F "response_format=json"
```

`file` is required. Any `model` string is accepted: catalog IDs select that installed model, while unknown IDs (including `whisper-1`) use the effective language model. `language` defaults to Swedish; `prompt` is passed to the recogniser as its initial prompt (the last 600 characters are used), and `temperature` is accepted but ignored. `response_format=json` (default) returns `{"text":"..."}`, `text` returns plain text, and `verbose_json` includes `task`, `language`, `duration` in seconds and `text`. Viska's `proofread=intuitive` extension remains available: with it, `prompt` is instead the client's proofreading prompt, as in the Viska host protocol, and JSON may also include `raw`. There is no streaming or translation, only transcription. The configured audio length limit (600 seconds by default) and upload-size limit apply.

## CLI reference

`viska-server serve`, `status [--json]`, `selftest`, `version`, `doctor`; `config check|show|get SECTION.KEY|set SECTION.KEY VALUE|edit`; `models list|install ID…|remove ID|use LANG ID|unuse LANG|home ID|none|budget MB`; `prompt show|edit|reset [sv|en]`; `token show|rotate`; `keys set ollama|openai`; `pair`; `update [--check]`; `migrate` (used by updater). State-changing commands require root. `config set` and `config edit` preserve TOML comments and validate before reload.

Updates can be `auto`, `notify`, or `off` under `[updates]`; auto installs run inside a configured local time window. Release manifests are Ed25519-signed; the updater checks the wheel's size and SHA-256, drains active sessions, tests health, and rolls back the release and configuration on a failed health gate. `sudo viska-server update --check` checks availability; `sudo viska-server update` triggers an update. Keep `/etc/viska-server/secrets.env` private.

## Troubleshooting and migration

Run `viska-server doctor`, `sudo viska-server config check`, and `journalctl -u viska-server -f`; check `nvidia-smi`, ffmpeg, available VRAM and `viska-server models list`. The health endpoint reports readiness, device and cached proofreading availability without calling external services. On ROCm, CTranslate2 internally uses the `cuda` device label, but the service reports `rocm`. Migrating from viska-remote: the installer imports `VISKA_REMOTE_TOKEN` and `OLLAMA_API_KEY` from `/etc/viska-remote/env` so previously paired phones keep working, disables the old port-conflicting service and installs Viska Server as a separate package. Review mapped model IDs, install the new verified CT2 models and retain the old service files until confirmed working.

GPL-3.0-or-later; see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
