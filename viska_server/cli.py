"""Local administration for Viska Server; never sends secrets to logs."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import resource
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import tomlkit

from . import __version__, lan, tls
from .catalog import catalog, install, installed, model_path
from .config import (
    CONFIG,
    SECRETS,
    ConfigError,
    Settings,
    migrate,
    read_secrets,
    root_path,
)
from .control import request
from .prompts import bundled, server_prompt


def root_required() -> None:
    if os.geteuid() != 0 and not os.environ.get("VISKA_SERVER_ROOT"):
        raise PermissionError("This command requires root (sudo).")


def reload_service() -> None:
    if not os.environ.get("VISKA_SERVER_ROOT"):
        subprocess.run(["systemctl", "reload", "viska-server"], check=True)


def restart_service() -> None:
    # Listener changes need a restart; a reload (SIGHUP) only re-reads settings.
    if not os.environ.get("VISKA_SERVER_ROOT"):
        subprocess.run(["systemctl", "restart", "viska-server"], check=True)


def config_get(key: str) -> object:
    section, sep, field = key.partition(".")
    if not sep or not section or not field:
        raise ValueError("Expected SECTION.KEY")
    doc = tomlkit.parse(root_path(CONFIG).read_text(encoding="utf-8"))
    try:
        if section == "server" and field.startswith("lan."):
            return doc[section]["lan"][field.removeprefix("lan.")]
        return doc[section][field]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Unknown config key: {key}") from exc


def config_set(key: str, value: str) -> None:
    root_required()
    section, sep, field = key.partition(".")
    if not sep or not section or not field:
        raise ValueError("Expected SECTION.KEY")
    nested = field.split(".") if section == "server" and field.startswith("lan.") else None
    defaults = Settings()
    sections = {
        "server": defaults.server, "languages": defaults.languages, "memory": defaults.memory,
        "device": defaults.device_config, "proofread": defaults.proofread,
        "limits": defaults.limits, "meetings": defaults.meetings, "updates": defaults.updates,
    }
    if nested is not None:
        if len(nested) != 2 or nested[1] not in defaults.lan:
            raise ValueError(f"Unknown config key: {key}")
    elif section not in sections or (section != "languages" and field not in sections[section]):
        raise ValueError(f"Unknown config key: {key}")
    path = root_path(CONFIG)
    doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    if section not in doc:
        raise ValueError("Unknown section")
    original = path.read_bytes()
    parsed: object = value
    if value in ("true", "false"):
        parsed = value == "true"
    elif value.isdecimal():
        parsed = int(value)
    else:
        try:
            if "." in value and value.replace(".", "", 1).isdecimal():
                parsed = float(value)
        except ValueError:
            pass
    if nested is not None:
        _lan_table(doc)[nested[1]] = parsed
    else:
        doc[section][field] = parsed
    path.write_text(_dump_lan(doc) if nested is not None else tomlkit.dumps(doc), encoding="utf-8")
    try:
        Settings.load()
    except Exception:
        path.write_bytes(original)
        raise
    reload_service()
    if nested is not None:
        print("Restart the service for local-network changes to take effect: sudo systemctl restart viska-server")


def _dump_lan(doc: Any) -> str:
    # tomlkit puts a new sub-table right against the next header; keep a blank line between them.
    import re
    return re.sub(r"(\n\[server\.lan\]\n(?:[^\n\[][^\n]*\n)+)(?=\[)", r"\1\n", tomlkit.dumps(doc))


def _lan_table(doc: Any) -> Any:
    server = doc["server"]
    table = server.get("lan")
    if table is None:
        table = tomlkit.table()
        server["lan"] = table
    return table


def state_owner() -> tuple[int, int] | None:
    """The owner of the state directory: the service user, who must read the TLS files."""
    try:
        info = root_path("/var/lib/viska-server").stat()
    except OSError:
        return None
    return info.st_uid, info.st_gid


def lan_set_enabled(enabled: bool) -> None:
    path = root_path(CONFIG)
    original = path.read_bytes()
    doc = tomlkit.parse(original.decode("utf-8"))
    _lan_table(doc)["enabled"] = enabled
    path.write_text(_dump_lan(doc), encoding="utf-8")
    try:
        Settings.load()
    except Exception:
        path.write_bytes(original)
        raise


def secret_set(key: str, value: str) -> None:
    root_required()
    path = root_path(SECRETS)
    data = read_secrets()
    data[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write("".join(f"{k}={v}\n" for k, v in data.items()))
    finally:
        path.chmod(0o640)
    reload_service()


def prompt_file(lang: str) -> Path:
    if lang not in ("sv", "en"):
        raise ValueError("Prompt language must be sv or en")
    return root_path(f"/etc/viska-server/prompts/{lang}.txt")


def edit(path: Path) -> None:
    editor = os.environ.get("EDITOR", "vi")
    subprocess.run([editor, str(path)], check=True)


def serve() -> None:
    import logging
    import signal

    import uvicorn

    from .app import create_app

    # A core dump of this process or of ffmpeg would write audio and text to disk.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    settings = Settings.load()
    app = create_app(settings)

    def sighup(_signal: int, _frame: object) -> None:
        loop = getattr(app.state, "loop", None)
        if loop:
            async def validate_and_reload() -> None:
                try:
                    new = await asyncio.get_running_loop().run_in_executor(app.state.io, Settings.load)
                    await app.state.reload(new)
                except Exception:  # noqa: BLE001 - reload must not exit service
                    logging.getLogger(__name__).error("config_reload_failed")
            asyncio.run_coroutine_threadsafe(validate_and_reload(), loop)
            # Signal handler only schedules work; parsing is performed on viska-io.

    signal.signal(signal.SIGHUP, sighup)
    options: dict[str, Any] = {"host": settings.server["host"], "port": settings.server["port"], "workers": 1, "timeout_keep_alive": 5, "limit_concurrency": 64, "ws_max_size": 1048576, "ws_ping_interval": 20, "ws_ping_timeout": 20, "ws_per_message_deflate": False, "timeout_graceful_shutdown": 30, "proxy_headers": True, "forwarded_allow_ips": "127.0.0.1", "access_log": False}
    if not settings.lan["enabled"]:
        uvicorn.run(app, **options)
        return
    # Optional second listener: pinned HTTPS for the local network, in this process and loop.
    certs: tls.TlsPaths | None
    try:
        certs = tls.ensure()
    except (tls.TlsError, OSError):
        certs = None
    asyncio.run(lan.serve_both(app, uvicorn.Config(app, **options), settings, certs))


def doctor() -> None:
    import platform
    import socket
    import subprocess

    checks: dict[str, object] = {"os": platform.platform(), "systemd": shutil.which("systemctl"), "nvidia-smi": shutil.which("nvidia-smi"), "rocm": Path("/dev/kfd").exists(), "ffmpeg": shutil.which("ffmpeg"), "tailscale": shutil.which("tailscale"), "caddy": shutil.which("caddy"), "disk_free_gb": shutil.disk_usage(root_path("/var/lib") if root_path("/var/lib").exists() else Path("/")).free // 10**9}
    config: Settings | None = None
    try:
        config = Settings.load()
        checks["config"] = "valid"
        checks["mapped_models"] = {k: installed(v) for k, v in config.languages.items() if v}
        with socket.socket() as sock:
            checks["port"] = sock.connect_ex((config.server["host"], config.server["port"])) == 0
        checks["health"] = httpx.get(f"http://127.0.0.1:{config.server['port']}/health", timeout=2).status_code
    except Exception as exc:  # noqa: BLE001 - diagnostic boundary
        checks["config_or_health"] = type(exc).__name__
    if config is not None and config.lan["enabled"]:
        checks.update(lan_checks(config))
    try:
        import ctranslate2  # type: ignore[import-untyped]
        checks["ct2_cuda_devices"] = ctranslate2.get_cuda_device_count()
    except Exception as exc:  # noqa: BLE001 - diagnostic must continue
        checks["ct2_cuda_devices"] = type(exc).__name__
    for name, command in (("driver", ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"]), ("clock_sync", ["timedatectl", "show", "-p", "NTPSynchronized", "--value"])):
        if shutil.which(command[0]):
            try:
                checks[name] = subprocess.run(command, capture_output=True, text=True, timeout=4, check=True).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                checks[name] = "unavailable"
    for key, value in checks.items():
        print(f"{key}: {value}")


def lan_checks(config: Settings) -> dict[str, object]:
    """Doctor lines for the local-network listener; only called when it is enabled."""
    checks: dict[str, object] = {}
    certs = tls.paths()
    result, matches = lan.probe_matches(int(config.lan["port"]), certs.cert)
    checks["lan_listener"] = f"answers with TLS on port {config.lan['port']} (/health {result.health})" if result.tls else "not answering with TLS" if result.listening else "not listening"
    try:
        tls.check_pair(certs)
        checks["lan_certificate"] = "valid"
    except tls.TlsError as exc:
        checks["lan_certificate"] = f"unusable ({exc})"
    except PermissionError:
        checks["lan_certificate"] = "unreadable (run doctor with sudo)"
    checks["lan_pin_matches_file"] = matches
    if lan.public_interface_addresses():
        checks["lan_warning"] = "the local-network port may be reachable from the internet; restrict it in the firewall"
    return checks


def _duration(seconds: object) -> str:
    if seconds is None:
        return "never"
    total = int(float(str(seconds)))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


# `keys set NAME` -> variable in secrets.env.
KEY_NAMES = {"ollama": "OLLAMA_API_KEY", "openai": "OPENAI_COMPAT_API_KEY", "openrouter": "OPENROUTER_API_KEY"}
_MODEL_STATES = {"gpu": "on the GPU", "ram": "parked in RAM", "disk": "installed, not loaded", "loading": "loading", "failed": "failed to load (see the journal)", "missing": "not installed"}
_PROOF_REASONS = {
    "disabled": "turned off in config.toml ([proofread] enabled)",
    "no_api_key": "no API key: run sudo viska-server keys set ollama",
    "unreachable": "the provider does not answer",
}


def format_status(data: dict[str, Any]) -> str:
    def mb(value: object) -> str:
        return "unknown" if value is None else f"{value} MB"

    lines = [
        f"Viska Server {data['version']}",
        "",
        "Runtime",
        f"  Up for {_duration(data['uptime'])} on {data['device']} ({data['compute_type']})",
        f"  Sessions: {data['sessions']} active / {data['sessions_total']} total, {data['queue_depth']} waiting",
        "",
        "Models",
    ]
    on_cpu = data["device"] == "cpu"
    for model_id, row in data["models"].items():
        state = "loaded" if on_cpu and row["state"] == "gpu" else _MODEL_STATES.get(row["state"], row["state"])
        details = [state]
        if row["vram_mb"] is not None:
            details.append(f"{row['vram_mb']} MB VRAM")
        if row["leases"]:
            details.append(f"in use by {row['leases']}")
        elif row["idle_seconds"] is not None:
            details.append(f"idle for {_duration(row['idle_seconds'])}")
        lines.append(f"  {model_id}{' (home)' if row['home'] else ''}: {', '.join(details)}")
    vram = data["vram"]
    lines += [
        "",
        "GPU memory",
        "  Not used: the server runs on the CPU" if on_cpu else
        f"  {mb(vram['free_mb'])} free of {mb(vram['total_mb'])}; budget {data['gpu_budget_mb']} MB, reserve {data['reserve_mb']} MB",
        "",
        "Languages",
    ]
    for lang, row in data["languages"].items():
        lines.append(f"  {lang} -> {row['model'] or 'no model'}{'' if row['installed'] else ' (not installed)'}")
    proof = data["proofread"]
    reason = _PROOF_REASONS.get(proof["reason"], str(proof["reason"]))
    if proof["reason"] == "no_api_key" and proof["provider"] == "openrouter":
        reason = reason.replace("keys set ollama", "keys set openrouter")
    state = "available" if proof["available"] else "unavailable: " + reason
    limits = data["limits"]
    lines += [
        "",
        "Proofreading",
        f"  {proof['provider']} / {proof['model'] or 'default model'}{' via ' + proof['openrouter_provider'] if proof.get('openrouter_provider') else ''}: {state}",
        f"  Time limit: {proof['timeout_seconds']} s plus 1 s per 60 characters, at most {proof['max_timeout_seconds']} s",
        "",
        "Limits",
        f"  Audio: {_duration(limits['max_audio_seconds'])} per dictation; idle timeout {limits['idle_timeout_seconds']} s; progressive {'on' if limits['progressive'] else 'off'}",
        "",
        "Recent errors",
        f"  {data['errors_total']} since start" + ("" if data["recent_errors"] else "; none recorded"),
    ]
    for error in data["recent_errors"]:
        lines.append(f"  {error['time']}  {error['code']}")
    updates = data["updates"]
    lines += [
        "",
        "Updates",
        f"  Mode: {updates['mode']}; last check: {updates['last_check'] or 'never'}; result: {updates['result'] or 'none'}",
    ]
    return "\n".join(lines)


def print_link(link: str) -> None:
    print(link)
    import qrcode  # type: ignore[import-untyped]
    qr = qrcode.QRCode(border=1)
    qr.add_data(link)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


def print_lan_pairing(settings: Settings) -> None:
    """The pairing link for the local network, with the certificate pin."""
    print("\nLocal network")
    address = lan.detect_address(str(settings.lan["address"]))
    if address is None:
        print("No private IPv4 address was found for the default route.\nSet one with: sudo viska-server config set server.lan.address 192.168.x.y")
        return
    certs = tls.ensure(owner=state_owner())
    pin = tls.pin_of_file(certs.cert)
    print_link(lan.pairing_link(address, int(settings.lan["port"]), settings.token, pin))
    print(f"Address {address}, port {settings.lan['port']}; works on the same local network only. Keep the port closed to the internet.")


def lan_command(action: str, restart: bool) -> None:
    if action == "enable":
        settings = Settings.load()
        certs = tls.ensure(owner=state_owner())
        lan_set_enabled(True)
        if restart:
            restart_service()
        print(f"Local network enabled on port {settings.lan['port']}. Pin: {tls.pin_of_file(certs.cert)}")
        print("Run sudo viska-server pair to get the pairing link and QR code. Allow the port in your firewall for the local network only.")
    elif action == "disable":
        lan_set_enabled(False)
        if restart:
            restart_service()
        print("Local network disabled. The certificate is kept; firewall rules, if any, are not changed.")
    else:
        settings = Settings.load()
        certs = tls.paths()
        print(f"Local network: {'enabled' if settings.lan['enabled'] else 'disabled'}")
        address = lan.detect_address(str(settings.lan["address"]))
        print(f"Address: {address or 'none found; set server.lan.address'}")
        print(f"Port: {settings.lan['port']}")
        try:
            print(f"Pin: {tls.pin_of_file(certs.cert)}")
        except tls.TlsError:
            print("Pin: no certificate yet")
        if settings.lan["enabled"]:
            result, matches = lan.probe_matches(int(settings.lan["port"]), certs.cert)
            if result.tls:
                print(f"Listener: answers with TLS (/health {result.health}); certificate {'matches' if matches else 'DOES NOT match'} the file")
            else:
                print("Listener: not answering" + (" with TLS" if result.listening else ""))


def tls_renew(confirmed: bool, restart: bool) -> None:
    settings = Settings.load()
    certs = tls.paths()
    if not settings.lan["enabled"] and not certs.cert.exists():
        raise ValueError("The local network has not been enabled; run sudo viska-server lan enable")
    print("WARNING: renewing the certificate invalidates every local-network pairing; all clients must scan the new QR code.")
    if not confirmed:
        print("Run again with --yes to renew.")
        return
    certs = tls.renew(owner=state_owner())
    if restart and settings.lan["enabled"]:
        restart_service()
    print(f"Certificate renewed. New pin: {tls.pin_of_file(certs.cert)}")


def selftest_advice(result: dict[str, object]) -> str:
    detail = str(result.get("error", ""))
    if any(marker in detail.lower() for marker in ("cuda", "cudnn", "nvidia", "library", "nvidia-smi", "unable to load ct2")):
        return "Run sudo viska-server doctor; install/check the GPU driver and CUDA libraries."
    if "model" in detail.lower():
        return "Run sudo viska-server doctor and sudo viska-server models list; install the mapped model."
    if detail == "busy":
        return "Wait for active dictations to finish and retry."
    return "Run sudo viska-server doctor and check model/device configuration."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="viska-server")
    parser.add_argument("command", choices=["serve", "status", "selftest", "config", "models", "prompt", "token", "pair", "keys", "update", "doctor", "migrate", "lan", "tls", "version"])
    parser.add_argument("action", nargs="?")
    parser.add_argument("arguments", nargs="*")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--json", action="store_true", help="JSON output for status")
    parser.add_argument("--yes", action="store_true", help="confirm tls renew")
    parser.add_argument("--no-restart", action="store_true", help="lan enable/disable: leave the service as it is")
    args = parser.parse_args(argv)
    if args.json and args.command != "status":
        parser.error("--json is only valid with status")
    try:
        command, action, arguments = args.command, args.action, args.arguments
        if command == "serve":
            serve()
        elif command == "version":
            print(__version__)
        elif command == "doctor":
            doctor()
        elif command == "migrate":
            root_required()
            for change in migrate():
                print(f"migrated {change}")
        elif command == "status":
            if action or arguments:
                parser.error("invalid status command")
            data = asyncio.run(request({"cmd": "status"}))
            print(json.dumps(data, ensure_ascii=False) if args.json else format_status(data))
        elif command == "selftest":
            if action or arguments:
                parser.error("invalid selftest command")
            try:
                result = asyncio.run(request({"cmd": "selftest"}))
            except (OSError, ValueError):
                print("viska-server: Service is not running. Start it with sudo systemctl start viska-server.", file=sys.stderr)
                return 2
            if not result.get("ok"):
                print(f"viska-server: selftest failed ({result.get('error_class', 'Error')}): {result.get('error', 'unknown')}. {selftest_advice(result)}", file=sys.stderr)
                return 1
            print(f"Model: {result['model']}  Device: {result['device']}  Compute type: {result['compute_type']}")
            vram = f"  VRAM after load: {result['vram_after_load_mb']} MB" if result["vram_after_load_mb"] is not None else ""
            print(f"Load: {result['load_seconds']} s  Inference: {result['inference_seconds']} s{vram}")
            print("OK")
        elif command == "config":
            if action == "check":
                Settings.load()
                print("config valid")
            elif action == "show":
                print(root_path(CONFIG).read_text())
            elif action == "get" and len(arguments) == 1:
                print(config_get(arguments[0]))
            elif action == "set" and len(arguments) == 2:
                config_set(*arguments)
            elif action == "edit":
                root_required()
                path = root_path(CONFIG)
                before = path.read_bytes()
                edit(path)
                try:
                    Settings.load()
                except Exception:
                    path.write_bytes(before)
                    raise
                reload_service()
            else:
                parser.error("invalid config command")
        elif command == "models":
            if action == "list":
                settings = Settings.load()
                for lang in settings.languages:
                    model_id = settings.model_for(lang)
                    print(f"{lang}: {model_id or 'none'}\t{'installed' if model_id and installed(model_id) else 'missing'}\t{'home' if model_id and model_id == settings.memory['home_model'] else ''}")
                for model_id, spec in catalog().items():
                    print(f"{model_id}\t{sum(f['size_bytes'] for f in spec['files']) // 1048576}MB\t{'installed' if installed(model_id) else 'missing'}\t{'home' if model_id == settings.memory['home_model'] else ''}")
            elif action == "install":
                if not arguments:
                    raise ValueError("Expected at least one model ID. Run viska-server models list.")
                root_required()
                for model_id in arguments:
                    install(model_id)
            elif action == "remove" and len(arguments) == 1:
                root_required()
                settings = Settings.load()
                if arguments[0] in settings.languages.values() or arguments[0] == settings.memory["home_model"]:
                    raise ValueError("model is mapped or home")
                shutil.rmtree(model_path(arguments[0]), ignore_errors=True)
            elif action == "use" and len(arguments) == 2:
                root_required()
                install(arguments[1])
                config_set(f"languages.{arguments[0]}", arguments[1])
            elif action == "unuse" and len(arguments) == 1:
                config_set(f"languages.{arguments[0]}", "")
            elif action == "home" and len(arguments) == 1:
                config_set("memory.home_model", "" if arguments[0] == "none" else arguments[0])
            elif action == "budget" and len(arguments) == 1:
                config_set("memory.gpu_budget_mb", arguments[0])
            else:
                parser.error("invalid models command")
        elif command == "prompt":
            lang = arguments[0] if arguments else "sv"
            path = prompt_file(lang)
            if action == "show":
                print(server_prompt(lang) or bundled(lang)["intuitive"])
            elif action == "edit":
                root_required()
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_text(bundled(lang)["intuitive"], encoding="utf-8")
                edit(path)
                reload_service()
            elif action == "reset":
                root_required()
                path.unlink(missing_ok=True)
                reload_service()
            else:
                parser.error("invalid prompt command")
        elif command == "token":
            root_required()
            if action == "show":
                print("WARNING: token is a secret; do not share it except with paired clients.")
                print(read_secrets().get("VISKA_SERVER_TOKEN", ""))
            elif action == "rotate":
                secret_set("VISKA_SERVER_TOKEN", secrets.token_urlsafe(48))
                print("Token rotated. Clients must re-pair.")
            else:
                parser.error("invalid token command")
        elif command == "pair":
            root_required()
            settings = Settings.load()
            if not settings.server["public_url"] and not settings.lan["enabled"]:
                raise ValueError("server.public_url must be set")
            if settings.server["public_url"]:
                print_link(f"viska-voice://pair?url={quote(settings.server['public_url'], safe='')}&token={quote(settings.token, safe='')}")
            if settings.lan["enabled"]:
                print_lan_pairing(settings)
        elif command == "lan" and action in ("enable", "disable", "status") and not arguments:
            root_required()
            lan_command(action, restart=not args.no_restart)
        elif command == "tls" and action == "renew" and not arguments:
            root_required()
            tls_renew(confirmed=args.yes, restart=not args.no_restart)
            if not args.yes:
                return 1
        elif command == "keys" and action == "set" and len(arguments) == 1 and arguments[0] in KEY_NAMES:
            root_required()
            secret_set(KEY_NAMES[arguments[0]], getpass.getpass("API key: "))
        elif command == "update":
            root_required()
            if args.check:
                update_check = subprocess.run(["viska-server-updater", "--check"], capture_output=True, text=True, timeout=120, check=False)
                if update_check.returncode not in (0, 10):
                    raise subprocess.CalledProcessError(update_check.returncode, update_check.args, update_check.stdout, update_check.stderr)
                print(update_check.stdout.strip() if update_check.returncode == 10 else (update_check.stdout.strip() or "No update available"))
            else:
                marker = root_path("/run/viska-server-update.manual")
                marker.write_text("\n")
                try:
                    subprocess.run(["systemctl", "start", "viska-server-update.service"], check=True, timeout=900)
                except BaseException:
                    marker.unlink(missing_ok=True)
                    raise
                subprocess.run(["journalctl", "-fu", "viska-server-update.service", "--no-pager"], timeout=30, check=False)
        else:
            parser.error("invalid command")
        return 0
    except (ConfigError, ValueError, PermissionError, OSError, subprocess.CalledProcessError) as exc:
        print(f"viska-server: {exc}", file=sys.stderr)
        return 78 if isinstance(exc, ConfigError) else 1


if __name__ == "__main__":
    raise SystemExit(main())
