"""python -m viska_remote: build the real engine and serve with uvicorn."""

from __future__ import annotations

import logging
import re
import sys

import uvicorn

from .app import create_app
from .asr import WhisperASR
from .config import ConfigError, Settings
from .proofread import OllamaCloudProofreader


class RedactToken(logging.Filter):
    """uvicorn logs the WS request path including ?token=...; blank it out."""

    _pattern = re.compile(r"([?&]token=)[^&\s\"]*", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "token=" in message.lower():
            record.msg, record.args = self._pattern.sub(r"\1***", message), ()
        return True


def build_app():
    settings = Settings.from_env()
    return create_app(
        settings,
        WhisperASR(settings),
        OllamaCloudProofreader(settings.ollama_api_key, settings.proofread_model),
    ), settings


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).addFilter(RedactToken())
    logging.getLogger("httpx").setLevel(logging.WARNING)  # no request URLs in logs
    try:
        app, settings = build_app()
    except ConfigError as exc:
        sys.exit(f"viska-remote: {exc}")
    # access_log off: the URL of a WS request may carry ?token= as a fallback.
    uvicorn.run(app, host=settings.host, port=settings.port, access_log=False,
                log_level="info", ws_ping_interval=None)


if __name__ == "__main__":
    main()
