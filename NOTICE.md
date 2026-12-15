# Viska Server: license and third-party notices

Viska Server is free software, licensed under the GNU General Public License,
version 3 or (at your option) any later version (GPL-3.0-or-later). See `LICENSE`.

Copyright (C) 2026 Aeon Media Group AB and Viska contributors.

## Third-party components

Python packages that Viska Server declares in `pyproject.toml` (licenses as stated
in each package's own metadata):

| Component | Use | License |
|---|---|---|
| [faster-whisper](https://github.com/SYSTRAN/faster-whisper) | Speech recognition | MIT |
| [CTranslate2](https://github.com/OpenNMT/CTranslate2) | Inference engine for the Whisper models | MIT |
| [FastAPI](https://github.com/fastapi/fastapi) | HTTP and WebSocket API | MIT |
| [uvicorn](https://github.com/encode/uvicorn) | ASGI server | BSD-3-Clause |
| [httpx](https://github.com/encode/httpx) | HTTP client for proofreading providers | BSD-3-Clause |
| [NumPy](https://numpy.org/) | Audio arrays | BSD-3-Clause (the wheel also bundles components under 0BSD, MIT, Zlib and CC0-1.0) |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | Speaker diarization runtime | Apache-2.0 |
| [python-multipart](https://github.com/Kludex/python-multipart) | Multipart upload parsing | Apache-2.0 |
| [tomlkit](https://github.com/python-poetry/tomlkit) | Comment-preserving configuration edits | MIT |
| [qrcode](https://github.com/lincolnloop/python-qrcode) | Pairing QR codes | BSD |
| [cryptography](https://github.com/pyca/cryptography) | Ed25519 release signature checks, TLS certificates | Apache-2.0 OR BSD-3-Clause |
| [tomli](https://github.com/hukkin/tomli) (Python < 3.11 only) | TOML parsing | MIT |

The Python packages above are installed from PyPI together with their own
dependencies (for example Starlette, Pydantic, ONNX Runtime and PyAV), each under
its own license. Run `pip show <package>` for the details of an installed package.

Optional `cuda` extra, installed from PyPI only when you choose NVIDIA support:

| Component | Use | License |
|---|---|---|
| nvidia-cublas-cu12, nvidia-cudnn-cu12 | CUDA runtime libraries for GPU inference | NVIDIA proprietary license terms (not redistributed by this project) |
| [nvidia-ml-py](https://pypi.org/project/nvidia-ml-py/) | GPU memory queries | BSD |

External programs that are installed from your distribution or vendor and are
not part of this repository: ffmpeg (Opus and meeting audio), and, optionally,
[Caddy](https://caddyserver.com/) (Apache-2.0) for public HTTPS.

## Models

Models are downloaded on demand from a pinned, SHA-256-verified catalog and are
not part of this repository. Their licenses:

| Model | License |
|---|---|
| KB-Whisper (tiny, small, medium, large; KBLab) | Apache-2.0 |
| Whisper CT2 conversions (Systran faster-whisper small, medium, large-v3, small.en, medium.en; dropbox-dash large-v3-turbo) | MIT |
| sherpa-onnx pyannote segmentation 3.0 | MIT |
| NVIDIA NeMo TitaNet Small (speaker embedding) | NeMo Toolkit license (Apache-2.0), according to its NGC model card |

The GPL-3.0-or-later license of this project is compatible with the permissive
licenses above (MIT, BSD, Apache-2.0) when combined into one work.
