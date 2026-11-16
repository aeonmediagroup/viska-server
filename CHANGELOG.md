# Changelog

All notable changes to Viska Server are documented here. This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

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
