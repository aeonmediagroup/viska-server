# Viska host protocol v1

The canonical description of what a Viska host (`src/viska/host/`) speaks. The Android
app Viska Voice (`voice/PROTOCOL.md`, the original of this document) and other Viska
installs are clients. Everything below is additive to that original: a client written
for it keeps working unchanged.

Transport: HTTPS/WSS via `tailscale serve --bg --https=8443 http://127.0.0.1:8765` (the local
port is the `host_port` setting; the public HTTPS port is `host_public_port`, one of 443, 8443
and 10000, the only ports Tailscale accepts, default 8443). The host itself listens on loopback only and speaks plain HTTP;
see docs/ARCHITECTURE.md D14.
Auth: every request except `/health` needs `Authorization: Bearer <host token>`. Missing or
wrong token → HTTP 401 (for WS: the upgrade is refused with HTTP 401). WebSocket clients
that cannot set headers may pass `?token=<host token>` instead; the host masks it in its
logs. The token is compared in constant time.

## GET /health
200 `{"status":"ok","app":"viska","model":"kb-whisper-large-ct2","device":"cuda","compute_type":"ct2-fp16","ready":true,"proofread":true,"version":"0.7.0"}`
`app` is always `"viska"`: it tells our host apart from other servers on the same port (the
old standalone Viska Remote answers `/health` with a `model` key and `version` 0.1.x but no
`app`), which the host dialog uses to explain a busy port. `version` is the Viska app version.
`ready=false` when no installed model can serve any language yet (models are loaded on
demand, so `ready` does not mean "loaded"). `model` is the model used for `lang=auto`,
`compute_type` is the catalog format of that model. `proofread=false` when the host has
`host_allow_proofread` off or the chosen proofreading provider is not usable right now (no
Ollama Cloud key, or no local Ollama answering on localhost:11434; the local check is cached
for 30 s). A false `proofread` may include `proofread_reason` (`disabled`, `no_api_key`,
`keyring_locked`, `keyring_timeout`, or `ollama_unreachable`). Availability is refreshed
in the background; the health handler never contacts the keyring or Ollama. `/health` is the only
endpoint that requires no token (it leaks no data), so the app can measure RTT before
sending audio.

## GET /v1/models
Auth required. The installed Whisper models the host can use, which of them are loaded
right now, and the language mapping:

```json
{"models":[{"id":"kb-whisper-large-ct2","name":"...","engine":"fasterwhisper","tier":"large",
            "languages":["sv"],"loaded":true,"busy":false,"languages_served":["auto","sv"]}],
 "loaded":["kb-whisper-large-ct2"],
 "host_models":{"sv":"kb-whisper-large-ct2"},
 "effective":{"sv":"kb-whisper-large-ct2","en":"whisper-large-v3-turbo-ct2","auto":"kb-whisper-large-ct2"}}
```
`host_models` is what the user configured (`{}` = the host chooses). `effective` is what the
host serves per language right now, for installed models only. A `model` id from this list
may be sent in `start`.

## WS /v1/dictate
1. Client → text: `{"type":"start","lang":"sv","proofread":"off"|"intuitive","sample_rate":16000,"model":"<catalog id>"}`
   `model` is optional. It must be the catalog id of an installed model, otherwise the host
   answers `model_not_installed`. Without it the host picks the model for `lang` (below).
2. Client → binary frames: PCM16 little-endian mono 16 kHz, any size (the app sends 100 ms = 3200 bytes). Frames may arrive before the server replies to start.
3. Client → text `{"type":"end"}` or `{"type":"end","proofread":"off"|"intuitive","lang":"sv"|"en"|...}`
   (transcribe). An optional `proofread` in `end` OVERRIDES the value from `start`, so the
   user can flip Raw/Intuitive while speaking; an optional `lang` in `end` likewise OVERRIDES
   the `lang` from `start` (and with it the model the host picks), so the user can switch
   language while speaking. Both keys are optional. Or `{"type":"cancel"}` (drop audio, server closes 1000).
4. Server → text, exactly one of:
   - `{"type":"result","raw":"...","text":"...","proofread_applied":true|false,"warning":null|"proofread_failed"|"proofread_timeout"|"proofread_unavailable","audio_ms":1234,"timings":{"asr_ms":210,"proof_ms":640,"total_ms":870}}`
     `text` == `raw` when proofread is off or failed. `proofread_unavailable` is also sent
     when the host has proofreading switched off (`host_allow_proofread`).
   - `{"type":"error","code":"bad_request"|"empty_audio"|"too_long"|"not_ready"|"model_not_installed"|"internal","message":"..."}`
   Then the server closes with 1000.
Server also sends `{"type":"ready","max_audio_seconds":600}` right after accepting a valid start (informational; client must not wait for it before streaming). The host starts loading the model at that moment, so it is warm when the audio ends.

Errors: `not_ready` means the host is shutting down or the model could not be loaded
(retry later). `model_not_installed` means the model chosen for the request, whether by
`model`, by the language mapping or by the host's suggestion, is not installed on the host.
It is sent in reply to `start` when the chosen language or model is unusable, and in reply
to `end` when the `lang` override picked a language without an installed model.

`max_audio_seconds` is an optional integer in `/health`, WebSocket `ready` and WebSocket `too_long` errors; older clients may ignore it. Limits: max 10 min audio by default (`too_long`), <0.3 s audio → result with empty raw/text (not error). Idle timeout 30 s without frames → error then close. Proofreading gets a 4 s budget; on timeout or failure the raw text is returned with a `warning`.

## POST /v1/audio/transcriptions (OpenAI-compatible)
Auth required. multipart: `file` (any ffmpeg-decodable audio), `model` (ignored), `language` (default sv), `response_format` json|text, extra field `proofread` = off|intuitive.
Response json: `{"text":"..."}` (plus `raw` when proofread applied).
Errors are JSON `{"error":"<code>"}`: 400 `bad_request` (also undecodable audio), 401,
409 `model_not_installed`, 413 `too_long`, 503 `not_ready`, 500 `internal` (no ffmpeg).

## Language and model selection
The host keeps one model per language (the `host_models` setting, language code → catalog
id; `{}` = suggest). `lang` is a Whisper language code; regional tags (`en-US`) are reduced
to the primary subtag.
- `sv`, `en`: the configured model, else the hardware suggestion (large CTranslate2 models
  on CUDA with ≥10 GB VRAM, medium below that, ggml Metal models on Apple Silicon),
  preferring models that are installed.
- `auto`, `null` or omitted: Whisper detects the language. The host uses the model configured
  for `auto`, else its `sv` model (the service is built for Swedish and KB-Whisper detects
  English fine).
- Any other code: its configured model, else the `auto` model.
- A model that is chosen but not installed gives `model_not_installed`; the host never
  downloads on demand.

## Pairing link
A host shares its address and token with a client as one link, shown by the host settings page
as a QR code (for the Android app) and as a copyable link (for another desktop):

```
viska-voice://pair?url=<public url>&token=<token>
```
Both values are percent-encoded (`urllib.parse.quote(value, safe="")`), for example
`viska-voice://pair?url=https%3A%2F%2Fmy-pc.tail1234.ts.net%3A8443&token=...`.
- `url` is the address `tailscale serve` publishes (`https://<machine>.<tailnet>.ts.net`, with
  `:<port>` unless the port is 443). It must be `http` or `https`; clients keep only
  `scheme://host[:port]`.
- `token` is the bearer token. The link is a secret: show it only on request, never log it, and
  treat a scanned code like a password. Renewing the token on the host invalidates every link.
- `viska://pair?...` is accepted as an alias. A link without `url` or `token`, with another
  host part than `pair`, or with a non-http(s) `url` is not a pairing link.
- Viska Desktop accepts a pasted link in the host address field (Remote GPU settings) and stores
  the address in its settings and the token in the keyring. Viska Voice scans the QR code.

## Privacy
Server never logs audio or text, or the token: only durations, byte counts, timings and status.

## Extensions in 0.7.2

These fields are additive. Older clients may omit them, and clients must ignore message
fields or message types they do not recognize.

- `/health` includes `"features":["client_prompt", "progressive"]` when the host allows
  progressive transcription, or `"features":["client_prompt"]` otherwise. Since Viska 0.8.1
  and Viska Server 0.3.1, `client_prompt` is listed only when the host will use a client
  prompt (`host_allow_client_prompt` / `allow_client_prompt` is on), so a client knows
  beforehand whether its own proofreading or translation prompt applies.
- WS `start` accepts optional `"prompt":"..."` and `"progressive":true`. WS `end` accepts
  `"prompt":"..."`, replacing any prompt from `start`. Multipart POST accepts `prompt`.
  Prompts must be strings of at most 4,000 characters; otherwise `bad_request`. A nonempty
  client prompt replaces the intuitive system prompt only when `host_allow_client_prompt` is on;
  the host's own custom prompt is next in priority, then the bundled intuitive prompt. The
  `<dictation>` frame and response unwrapping always remain in force. A disallowed prompt is
  ignored, with `client_prompt_ignored` logged (never its content).
- When proofreading succeeds, the WS result includes `"prompt_source":"client"|"server"|"default"`.
  JSON multipart responses include it alongside `raw` when proofreading succeeded. `server`
  means the host user's custom prompt; `default` means the bundled intuitive prompt.
- Progressive transcription is off by default on both sides. It is granted only when the host
  enables `host_progressive` and `start` sends `"progressive":true`; `ready` includes
  `"progressive":true|false`. A granted session can receive
  `{"type":"partial","seq":1,"text":"all text so far"}` for each completed segment.
  The client must continue streaming audio, and `result` remains authoritative. Host and
  local segmentation check VAD every 2 seconds of new audio, cut at a pause of at least
  600 ms after 15 seconds, and force a cut by 30 seconds. Cuts do not overlap. The tail is
  transcribed at `end`; a language change at `end` causes the full audio to be transcribed
  with the new language instead. Cancel discards pending results.
  Partials are raw transcription and are never proofread. Proofreading runs once, after the
  tail, on the whole transcript, because the intuitive prompt depends on the full context
  of what the speaker meant; clients that proofread locally do the same.

## Extensions in 0.8.1: Opus audio

Optional, and offered by Viska Server only (the Desktop host does not offer it).

- `/health` lists `"opus"` in `features` when the host can decode it (Viska Server: when
  ffmpeg is installed).
- WS `start` accepts `"codec":"pcm16"` (the default, also when the field is missing) or
  `"codec":"opus"`. Any other value, or `opus` on a host that cannot decode it, gives
  `bad_request` with `unsupported codec`. `ready` includes the chosen `codec`.
- With `opus` the binary frames carry consecutive parts of one continuous mono Ogg Opus stream
  (RFC 7845): the `OpusHead` page, the `OpusTags` page, then audio pages, split at arbitrary
  frame boundaries. Do not send bare Opus packets or a new stream per frame. A retry on a new
  connection sends the whole stream again from `OpusHead`. Send `end` after the last page.
- The host decodes to 16 kHz mono PCM16 before transcription; progressive transcription and
  `max_audio_seconds` work on the decoded audio. The compressed payload is limited to
  `max_audio_seconds * 16000` bytes (`too_long`). A stream that yields no audio gives
  `bad_request` with `invalid audio`.
- Clients fall back to PCM16 when `opus` is not listed.
