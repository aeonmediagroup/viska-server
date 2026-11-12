# Changelog

All notable changes to Viska Server are documented here. This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## Unreleased

### Added
- Readable operational status with `--json`, a scheduler-backed `selftest`, and an installation inference gate.
- OpenAI-compatible transcription response formats, ASR prompt and unknown-model fallback.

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
