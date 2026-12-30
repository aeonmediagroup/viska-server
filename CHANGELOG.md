# Changelog

All notable changes to Viska Server are documented here. This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed
- Invalid model IDs, missing install arguments and unknown configuration keys now report clear CLI errors without writing misspelled settings. Nested `server.lan` keys can be read with `config get`.

## [0.4.7] - 2026-12-28

### Changed
- The package metadata no longer lists an email address. The program code is unchanged apart from the version number.

## [0.4.6] - 2026-12-21

### Changed
- **DeepSeek V4.1 Flash 1214 is the default proofreading model** on Ollama Cloud and OpenRouter, instead of Kimi K3. An update moves a server on the former default once; choose Kimi K3 again and it stays. A server pinned to an OpenRouter provider without the new model keeps Kimi K3.

### Fixed
- **A prompt you have changed yourself is never moved by an update.** Only saved copies of a standard prompt are removed, so that they follow the current one. A changed prompt that 0.4.5 moved aside is put back.
- **Everything left in the meeting folder is deleted at start.** Releases before 0.4.5 could leave the recording of an interrupted meeting there. Transcripts were never written to disk.

## [0.4.5] - 2026-12-21

### Added
- **A meaning guard for Intuitive proofreading**, the same as in Viska Desktop: with the bundled prompt, sentences where the model changed what was said are redone from the speaker's own words, within the proofreading time limit.
- `install.sh --help` and `-h` print the flags, defaults and examples, without needing root.

### Changed
- **The standard prompt always takes effect after an update.** The new bundled Intuitive prompt (Swedish and English) is used even where an older one is saved: a client prompt or server file that is a copy of any standard prompt counts as none, and when the standard changes, `viska-server migrate` renames `/etc/viska-server/prompts/{sv,en}.txt` to `<lang>.txt.replaced-<version>`.
- **Meeting results are kept for at most ten minutes** (was one hour).
- README: "audited local run of the installer" (it still downloads packages and models); the Ollama Cloud zero-data-retention note now states Ollama's own position.

### Fixed
- **Brackets that are part of what was said are kept**; only known annotations, or a bracket that is all there is, are removed.
- **A meeting recording can no longer be left on disk** when the process is killed: the upload has no name, and files left by earlier releases are deleted at start.
- Error messages, which can quote data, are no longer written to the log, and core dumps are disabled.
- **Audio files with the index at the end** (most m4a and mp4 files) sent to `/v1/audio/transcriptions` gave an empty text; they are now decoded from a seekable file in memory.
- The access token no longer reaches the log when a client sends it in the WebSocket address.
- `install.sh --model auto=ID` now writes the model to `[languages] auto` in a new `config.toml`, not only installs it.
- `install.sh --cpu` and `--accel` write the chosen device to `[device]` in a new `config.toml`; a detected accelerator still leaves it on `auto`.
- The installer's health check bounds each request (`--connect-timeout 3 --max-time 5`) and the whole wait (300 s).

## [0.4.4] - 2026-12-14

### Added
- **OpenRouter as a proofreading provider, with an optional fixed provider such as River (Finland and Iceland); zero data retention always applies. Requests switch reasoning off, so proofreading answers quickly and is not cut off.** Set `[proofread] provider = "openrouter"` (default model `moonshotai/kimi-k3`, default `base_url` `https://openrouter.ai/api/v1`), pin a provider with `openrouter_provider = "river"` (or an endpoint tag such as `nebius/fp4`), and store the key with `sudo viska-server keys set openrouter` (`OPENROUTER_API_KEY`, with `OPENAI_COMPAT_API_KEY` as a fallback). When OpenRouter has no zero-data-retention endpoint for the model at the chosen provider, the server logs a clear warning and uses the raw transcript. `viska-server status` and `/health` show the provider, the model and the fixed provider, never a key.
- `openai_compatible` with an `openrouter.ai` `base_url` honours `openrouter_provider` too, and a `base_url` that already ends in `/v1` no longer gets a second `/v1`.

## [0.4.3] - 2026-12-13

### Changed
- **Kimi K3 on Ollama Cloud is the new default proofreading model**; a config that names the previous default (DeepSeek V4.1 Flash) uses Kimi K3 too. Only the value read from `config.toml` is mapped; the file is not rewritten, and any other explicit model name is left alone.
- **The bundled Intuitive prompt is the new one from Viska Desktop** (Swedish and English). When the bundled prompt is used, leftover hesitation dots in the output are tidied; a server or client prompt is never post-processed.
- **An OpenAI-compatible provider on OpenRouter is only used through zero-data-retention providers** (`"provider": {"zdr": true}` is added to the request when `base_url` points at `openrouter.ai`).
- **Meeting transcripts label speakers "Person 1", "Person 2"** in the plain-text `text` field, as Viska shows them, instead of "Speaker 1". The structured segments are unchanged.

## [0.4.2] - 2026-12-12

### Fixed
- **Proofreading no longer leaves "…" thought breaks.** The bundled Swedish and English prompts are the ones from Viska 0.9.3: Intuitive never writes three dots, not even at the very end, and Grammar removes pause marks and keeps the new wording after a clear restart while still keeping filler words. A client that sends its own prompt is unaffected.

## [0.4.1] - 2026-12-08

### Fixed
- **A long custom proofreading prompt no longer fails the dictation.** `max_prompt_chars` defaulted to 4,000 characters, and a longer client prompt was answered with `bad_request`, so a client with a longer custom prompt lost every dictation to this server. The default is now 16,000, and `/health` advertises the limit as `max_prompt_chars`; Viska 0.9.2 does not send a prompt longer than it. A `config.toml` that sets `max_prompt_chars` explicitly keeps its value.
### Changed
- **Cancelling a meeting job no longer waits for it.** `DELETE /v1/meetings/{id}` raises the job's cancel flag and answers 202 `{"id":…,"status":"cancelling"}` at once instead of blocking until the work stopped (a long transcription or diarization could keep the request open for minutes). `GET` shows `cancelling` and then `cancelled`, never a result; the job stops its ffmpeg decode (the process is killed), between ASR chunks, before diarization and inside it, and a cancelled job can no longer end as `done`. A finished job is still removed by `DELETE` with 204. See `docs/SPEC.md` §4.
- **Shorter, stricter intuitive proofreading prompts.** The Swedish and English intuitive prompts are the ones from Viska 0.9.2, less than half their former length: false starts are removed as before, sentences that must stay untouched stay untouched, and dictated instructions for another AI assistant are written down instead of carried out. Both fit the 4,000-character limit of older clients.
- `viska_server/diarize.py` is synced from Viska 0.9.2. It adds word-level speaker assignment, which the server does not use yet; meeting results are unchanged.

## [0.4.0] - 2026-11-26

### Added
- **Local network without Tailscale (optional, off by default).** `sudo viska-server lan enable` (or `install.sh --expose lan`, `tailscale,lan`, `caddy,lan`) creates a self-signed certificate (ECDSA P-256, valid until 9999-12-31) in `/var/lib/viska-server/tls/` and starts a second listener on `0.0.0.0:8766` with TLS 1.2/1.3 only, next to the loopback listener. `viska-server pair` then also prints a "Local network" link and QR code with `pin=cert-sha256:…`, which Viska Voice and Viska Desktop 0.9.0 use to trust exactly this server. The listener serves the same API and token rules, refuses peers outside private networks with 403, ignores `X-Forwarded-For`, and never stops the loopback listener if its port is busy or its certificate is unusable. New commands: `lan enable|disable|status` and `tls renew --yes`; `doctor` checks the listener and warns about public addresses; the installer opens the port in ufw for the private ranges only and uninstall removes those rules. See `docs/SPEC.md` §14 and `docs/HOST_PROTOCOL.md` ("Extensions in 0.9.0").
- Nothing changes without it: a config without `[server.lan]` loads silently, runs one listener as before, creates no certificate and keeps the pairing link as it was. Updates and re-runs of the installer never switch it on.

### Fixed
- A config that was valid before 0.4.0 stays valid: `server.port = 8766` is only refused when the local network is enabled on the same port, and an old unknown `lan` key under `[server]` is a warning, not an error.
- Uninstall also finds the local-network firewall rules when `install.env` was rewritten by a later installer run.

## [0.3.2] - 2026-11-16

The server starts again after an install or update.

### Changed
- **Transcribing while the speaker talks is switched on for existing servers too.** Installers before 0.3.1 wrote `progressive = false` into `config.toml`; the update (and a re-run of the installer) changes it to `true` once and keeps the comments. Turning it off again afterwards sticks.
- **An update can repair a server that does not start.** When the service is not running there is nothing to drain, so the updater installs the new release and restarts the service instead of giving up.

### Fixed
- `viska-server` and the updater's `migrate` step start the release with `python -m viska_server`. The release venv is built in `<version>.tmp` and then moved, so the console script's interpreter line named a directory that no longer existed and the command failed with `exec: …/current/bin/viska-server: not found`. Hosts installed with an earlier installer keep the old `/opt/viska-server/bin/viska-server` and an updater that still calls the console script: run the new installer once (or change the last line of that file to `exec "$venv/bin/python" -m viska_server "$@"`) before relying on automatic updates.

## [0.3.1] - 2026-11-14

### Added
- **Meetings and interviews with speakers.** `POST /v1/meetings` takes a recording as the raw request body (any format ffmpeg reads; `language`, `num_speakers` and `diarize` in the query string), transcribes it in two-minute chunks at lower priority than live dictation and labels the speakers with sherpa-onnx (pyannote segmentation 3.0 and NeMo TitaNet Small, downloaded once, about 47 MB) on the CPU. Poll `GET /v1/meetings/{id}`, cancel with `DELETE`. Needs ffmpeg; `/health` lists `meetings` and `diarize` when it is there. Configure under `[meetings]`. The diarization module is synced from Viska Desktop.
- Opus audio over the WebSocket: when ffmpeg is installed, `/health` lists `opus` and a client may send its audio as an Ogg Opus stream (`"codec":"opus"` in `start`), about a tenth of the data of PCM16. The server decodes it as it arrives, so progressive transcription and the length limit work as before. Clients without Opus keep sending PCM16.

### Changed
- **Progressive transcription is on by default.** Measured with Viska Desktop on Swedish dictations of about two minutes, it lowered word errors (8.4 % against 10.8 %) and left about a second to wait after stop. `[server] progressive = false` refuses it.
- `/health` lists `client_prompt` among the features only when `allow_client_prompt` is on, so a client knows beforehand whether its own proofreading or translation prompt will be used.

### Fixed
- Invented subtitle lines are also removed when Whisper glues them onto real text as the first or last sentence ("… vi ses. Uppdrag granskning."), and an empty `<|nospeech|>` segment at the edge no longer shields one. The shared list now includes "Uppdrag granskning" and bare subtitle web addresses.

## [0.3.0] - 2026-11-12

### Added
- `viska-server status` is readable: which models are on the GPU, parked in RAM or missing, GPU memory, the model each language uses, whether proofreading works and what to do if not, limits, recent error codes and updates. `status --json` prints the raw data.
- `viska-server selftest` loads the model through the running service and transcribes generated audio. The installer runs it and fails with a clear message when the service is installed but cannot transcribe.
- `POST /v1/audio/transcriptions` works with other OpenAI-compatible clients: any `model` name, `response_format` `json`, `text` or `verbose_json`, and `prompt` as the recogniser's prompt. With Viska's `proofread=intuitive`, `prompt` remains the client's proofreading prompt.

### Changed
- Progressive results report how long the recogniser needed after the client stopped, instead of 0 ms.

## [0.2.3] - 2026-11-10

### Changed
- Proofreading deadlines now scale with dictated text length, up to a configurable maximum.
- Progressive transcription stops segmenting when its queue fills, without dropping audio.
- The installer supports explicit CPU selection and detects NVIDIA hardware without lspci.

### Fixed
- Manual updates bypass timer restrictions, and health checks use the configured address.
- Upload decoding is bounded, and disconnected progressive jobs release their scheduler lease.
- Model listing shows effective language mappings; installations without a public URL finish without pairing.

## [0.2.2] - 2026-11-06

### Added
- Clients receive the host audio-length limit in `ready`, `too_long` and `/health`.

## [0.2.1] - 2026-10-26

### Changed
- The home model stays on the GPU (`memory.keep_home_on_gpu`, on by default). Another language's model loads beside it, and the GPU budget only limits those other models. Home is parked in RAM only when the GPU itself is full.
- An idle language model is parked in RAM after `unload_after_minutes` instead of being dropped, so it is back on the GPU in under a second (up to `max_parked_models`).
- A new home model chosen with `viska-server models home` or in the config loads right after `systemctl reload`.

### Fixed
- Viska Desktop 0.7.4 reads the languages the server serves, so a language added with `viska-server models use` appears in the client without a restart.

## [0.2.0] - 2026-10-20

### Added
- Standalone Viska host service with language mapping, verified CT2 model installation, GPU residency management and optional progressive transcription.
- Ollama Cloud, local Ollama and OpenAI-compatible proofreading with client/server/bundled prompt priority.
- TOML-based configuration, local administrative socket, CLI, watchdog notifications and versioned vendored desktop contracts.
- Signed-update integration point and English and Swedish operator guides.

### Changed
- Renamed the distribution and Python package from viska-remote to viska-server; raised the minimum token length to 32 characters.
