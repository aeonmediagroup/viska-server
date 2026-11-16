"""Validated schema-one TOML configuration and secret loading."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[import-not-found,no-redef]

log = logging.getLogger(__name__)


def root_path(path: str) -> Path:
    root = os.environ.get("VISKA_SERVER_ROOT", "")
    return Path(root) / path.lstrip("/") if root else Path(path)


CONFIG = "/etc/viska-server/config.toml"
SECRETS = "/etc/viska-server/secrets.env"
STATE = "/var/lib/viska-server"
RUN = "/run/viska-server"


class ConfigError(ValueError):
    """Invalid configuration; exit status 78 on service start."""


@dataclass(frozen=True)
class Settings:
    token: str = ""
    ollama_api_key: str = ""
    openai_api_key: str = ""
    server: dict[str, Any] = field(default_factory=lambda: {"host": "127.0.0.1", "port": 8765, "public_url": "", "max_sessions": 4, "progressive": True})
    languages: dict[str, str] = field(default_factory=lambda: {"sv": "kb-whisper-medium-ct2", "en": "whisper-medium-en-ct2", "auto": ""})
    memory: dict[str, Any] = field(default_factory=lambda: {"home_model": "kb-whisper-medium-ct2", "gpu_budget_mb": 1500, "keep_home_on_gpu": True, "reserve_mb": 512, "unload_after_minutes": 30, "return_home_after_minutes": 10, "max_parked_models": 1})
    device_config: dict[str, Any] = field(default_factory=lambda: {"device": "auto", "compute_type": "auto", "gpu_index": 0})
    proofread: dict[str, Any] = field(default_factory=lambda: {"enabled": True, "provider": "ollama_cloud", "model": "", "base_url": "", "timeout_seconds": 8.0, "max_timeout_seconds": 120.0, "allow_client_prompt": True, "max_prompt_chars": 4000, "local_vram_mb": 0})
    limits: dict[str, Any] = field(default_factory=lambda: {"max_audio_seconds": 600, "idle_timeout_seconds": 30, "max_upload_mb": 64, "auth_failures_per_minute": 10})
    meetings: dict[str, Any] = field(default_factory=lambda: {"enabled": True, "max_seconds": 14400, "max_upload_mb": 1024, "max_jobs": 2})
    updates: dict[str, Any] = field(default_factory=lambda: {"mode": "auto", "window": "03:00-05:00", "manifest_url": "https://getviska.app/server/manifest.json"})

    def model_for(self, language: str | None) -> str:
        mapping = self.languages
        fallback = mapping.get("auto") or next((v for k, v in mapping.items() if k != "auto" and v), "")
        return mapping.get(language or "auto") or fallback

    @property
    def model_name(self) -> str:
        return self.model_for(None)

    @property
    def device(self) -> str:
        return str(self.device_config["device"])

    @property
    def compute_type(self) -> str:
        return str(self.device_config["compute_type"])

    @property
    def max_audio_seconds(self) -> int:
        return int(self.limits["max_audio_seconds"])

    @property
    def idle_timeout(self) -> int:
        return int(self.limits["idle_timeout_seconds"])

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        config = path or root_path(CONFIG)
        try:
            raw = tomllib.loads(config.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"Unable to load config: {exc}") from exc
        if raw.get("schema") != 1 or type(raw.get("schema")) is not int:
            raise ConfigError("schema must be 1")
        defaults = cls()
        values: dict[str, Any] = {}
        for section in ("server", "languages", "memory", "device", "proofread", "limits", "meetings", "updates"):
            template = getattr(defaults, "device_config" if section == "device" else section)
            supplied = raw.get(section, {})
            if not isinstance(supplied, dict):
                raise ConfigError(f"[{section}] must be a table")
            for unknown in supplied.keys() - template.keys() if section != "languages" else ():
                log.warning("unknown_config_key section=%s key=%s", section, unknown)
            merged = template | supplied
            if section == "languages":
                if not all(isinstance(k, str) and isinstance(v, str) for k, v in merged.items()):
                    raise ConfigError("language mappings must be strings")
            else:
                for key, default in template.items():
                    value = merged[key]
                    if isinstance(default, bool):
                        valid = type(value) is bool
                    elif isinstance(default, int):
                        valid = type(value) is int and value >= 0
                    elif isinstance(default, float):
                        valid = type(value) in (float, int) and value > 0
                    else:
                        valid = isinstance(value, str)
                    if not valid:
                        raise ConfigError(f"{section}.{key} has an invalid value")
            values["device_config" if section == "device" else section] = merged
        for unknown in raw.keys() - {"schema", "server", "languages", "memory", "device", "proofread", "limits", "meetings", "updates"}:
            log.warning("unknown_config_key key=%s", unknown)
        if not 1 <= values["server"]["port"] <= 65535 or not values["server"]["max_sessions"]:
            raise ConfigError("server port or max_sessions is invalid")
        if values["device_config"]["device"] not in ("auto", "cuda", "rocm", "cpu") or values["device_config"]["compute_type"] not in ("auto", "int8_float16", "float16", "int8", "float32"):
            raise ConfigError("invalid device or compute type")
        if values["proofread"]["provider"] not in ("ollama_cloud", "ollama_local", "openai_compatible"):
            raise ConfigError("invalid proofreading provider")
        if values["proofread"]["provider"] == "openai_compatible" and (not values["proofread"]["model"] or not values["proofread"]["base_url"]):
            raise ConfigError("openai_compatible requires model and base_url")
        if values["updates"]["mode"] not in ("auto", "notify", "off"):
            raise ConfigError("invalid updates.mode")
        window = values["updates"]["window"].split("-")
        if len(window) != 2 or any(not _valid_clock(part) for part in window):
            raise ConfigError("updates.window must be HH:MM-HH:MM")
        if not all(values["meetings"][key] > 0 for key in ("max_seconds", "max_upload_mb", "max_jobs")):
            raise ConfigError("invalid meetings limits")
        if values["memory"]["max_parked_models"] > 16 or values["limits"]["max_audio_seconds"] == 0 or values["proofread"]["max_prompt_chars"] == 0:
            raise ConfigError("invalid limits or memory settings")
        from .catalog import catalog
        known = catalog()
        for model in list(values["languages"].values()) + [values["memory"]["home_model"]]:
            if model and model not in known:
                raise ConfigError(f"unknown model id: {model}")
        if values["device_config"]["device"] == "cpu" and values["device_config"]["compute_type"] not in ("auto", "int8", "float32"):
            raise ConfigError("CPU compute type must be int8 or float32")
        secrets = read_secrets()
        token = secrets.get("VISKA_SERVER_TOKEN", "")
        if len(token) < 32:
            raise ConfigError("VISKA_SERVER_TOKEN requires at least 32 characters")
        return cls(token=token, ollama_api_key=secrets.get("OLLAMA_API_KEY", ""), openai_api_key=secrets.get("OPENAI_COMPAT_API_KEY", ""), **values)


def read_secrets() -> dict[str, str]:
    try:
        lines = root_path(SECRETS).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    return {k: v.strip().strip('"').strip("'") for line in lines if "=" in line and not line.lstrip().startswith("#") for k, v in [line.split("=", 1)]}


def migrate(path: Path | None = None) -> list[str]:
    """Bring an existing config up to the current release; returns what changed.

    Schema one is still the only schema. One-time changes are recorded under the
    state directory, so an administrator who changes a value back keeps it.
    """
    config = path or root_path(CONFIG)
    Settings.load(config)
    done_dir = root_path(STATE) / "migrations"
    changed: list[str] = []
    marker = done_dir / "progressive-default-on"
    if not marker.exists():
        import tomlkit

        doc = tomlkit.parse(config.read_text(encoding="utf-8"))
        server = doc.get("server")
        # Templates before 0.3.1 wrote `progressive = false` explicitly. Since 0.3.1
        # transcribing while the speaker talks is the default, so switch it on once.
        if server is not None and server.get("progressive") is False:
            server["progressive"] = True
            temporary = config.with_name(config.name + ".migrate")
            temporary.write_text(tomlkit.dumps(doc), encoding="utf-8")
            Settings.load(temporary)
            info = config.stat()
            # The service user reads the file through its group: keep owner, group and mode.
            if hasattr(os, "chown"):
                try:
                    os.chown(temporary, info.st_uid, info.st_gid)
                except PermissionError:
                    pass
            os.chmod(temporary, info.st_mode & 0o7777)
            os.replace(temporary, config)
            changed.append("server.progressive=true")
        done_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("0.3.2\n", encoding="utf-8")
    return changed


def _valid_clock(value: str) -> bool:
    from datetime import datetime
    try:
        datetime.strptime(value, "%H:%M")
        return len(value) == 5
    except ValueError:
        return False
