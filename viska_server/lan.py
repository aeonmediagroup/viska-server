"""Local-network HTTPS listener: peer filter, address choice, pairing link and probes.

The listener is off unless `[server.lan] enabled = true`. It serves the same app and token
rules as the loopback listener, over TLS 1.2/1.3 only, for peers on private networks.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import ipaddress
import logging
import signal
import socket
import ssl
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from .config import Settings
from .tls import TlsError, TlsPaths, check_pair, pin, pin_of_file

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

# Peers allowed on the listener (HOST_PROTOCOL.md): private, link-local and loopback.
ALLOWED_PEERS = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8"))
# Addresses worth putting in a pairing link: private ranges only.
_PRIVATE_LINK_NETWORKS = tuple(ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
# Routes that exist only on the loopback listener (the desktop host's /v1/local/proof has no
# counterpart in Viska Server, but the guard answers 404 for it all the same).
LOCAL_ONLY_PATHS = frozenset({"/v1/local/proof"})
# Forwarding headers are client-controlled here: the peer address is the only truth.
_FORWARD_HEADERS = frozenset({b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host", b"forwarded", b"x-real-ip"})


def peer_allowed(host: str | None, networks: tuple[ipaddress.IPv4Network, ...] = ALLOWED_PEERS) -> bool:
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is None:
            return False
        address = address.ipv4_mapped
    return any(address in network for network in networks)


class LanGuard:
    """ASGI middleware for the LAN listener only: private peers, no forwarding headers, no local-only routes."""

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]], networks: tuple[ipaddress.IPv4Network, ...] = ALLOWED_PEERS) -> None:
        self.app = app
        self.networks = networks

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        if not peer_allowed(client[0] if client else None, self.networks):
            await _reject(kind, 403, b'{"error":"forbidden"}', receive, send)
            return
        if scope.get("path") in LOCAL_ONLY_PATHS:
            await _reject(kind, 404, b'{"error":"not_found"}', receive, send)
            return
        scope = dict(scope)
        scope["headers"] = [(k, v) for k, v in scope.get("headers", ()) if k.lower() not in _FORWARD_HEADERS]
        await self.app(scope, receive, send)


async def _reject(kind: str, status: int, body: bytes, receive: Receive, send: Send) -> None:
    if kind == "websocket":
        # Closing before accept makes the server answer the upgrade with HTTP 403.
        await receive()
        await send({"type": "websocket.close", "code": 1008 if status == 403 else 1000})
        return
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def detect_address(configured: str = "") -> str | None:
    """The IPv4 address for the pairing link, or None when none can be chosen.

    A configured address wins. Otherwise: the default-route interface's address, unless it
    is loopback, link-local, carrier-grade NAT (Tailscale) or not private.
    """
    if configured:
        return configured
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            candidate = str(sock.getsockname()[0])
        address = ipaddress.IPv4Address(candidate)
    except (OSError, ValueError):
        return None
    return candidate if any(address in network for network in _PRIVATE_LINK_NETWORKS) else None


def pairing_link(address: str, port: int, token: str, pin_value: str) -> str:
    url = quote(f"https://{address}:{port}", safe="")
    return f"viska-voice://pair?url={url}&token={quote(token, safe='')}&pin={quote(pin_value, safe='')}"


def public_interface_addresses() -> list[str]:
    """IPv4 addresses on this machine that are neither private, loopback, link-local nor CGNAT."""
    import shutil
    import subprocess

    found: list[str] = []
    if shutil.which("ip"):
        try:
            output = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, timeout=4, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return found
        for line in output.splitlines():
            fields = line.split()
            if "inet" in fields and fields.index("inet") + 1 < len(fields):
                try:
                    address = ipaddress.IPv4Interface(fields[fields.index("inet") + 1]).ip
                except ValueError:
                    continue
                if address.is_global:
                    found.append(str(address))
    return found


@dataclass(frozen=True)
class Probe:
    listening: bool
    tls: bool = False
    health: int | None = None
    pin: str | None = None
    detail: str = ""


def probe(port: int, host: str = "127.0.0.1", timeout: float = 3.0) -> Probe:
    """Connect over TLS without verification (the pin is compared by the caller) and read /health."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    try:
        try:
            connection.connect()
        except ConnectionRefusedError:
            return Probe(listening=False, detail="connection_refused")
        except (ssl.SSLError, ConnectionError):
            return Probe(listening=True, tls=False, detail="tls_failed")
        except OSError as exc:
            return Probe(listening=False, detail=type(exc).__name__)
        der = connection.sock.getpeercert(binary_form=True) if isinstance(connection.sock, ssl.SSLSocket) else None
        found_pin = pin(der) if der else None
        try:
            connection.request("GET", "/health")
            status: int | None = connection.getresponse().status
        except (OSError, http.client.HTTPException):
            status = None
        return Probe(listening=True, tls=True, health=status, pin=found_pin)
    finally:
        connection.close()


def probe_matches(port: int, cert_path: Any) -> tuple[Probe, bool]:
    result = probe(port)
    try:
        return result, result.pin is not None and result.pin == pin_of_file(cert_path)
    except TlsError:
        return result, False


def bind_socket(port: int) -> socket.socket:
    """Bind the IPv4 wildcard address for the LAN listener; raises OSError when it is busy."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
        sock.listen(128)
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def lan_config(app: Any, settings: Settings, certs: TlsPaths) -> Any:
    import uvicorn

    class LanConfig(uvicorn.Config):
        def load(self) -> None:
            super().load()
            if self.ssl is not None:
                # Plain TLS 1.2/1.3 only, whatever the OpenSSL defaults are.
                self.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
                self.ssl.maximum_version = ssl.TLSVersion.TLSv1_3

    config = LanConfig(
        LanGuard(app), host="0.0.0.0", port=int(settings.lan["port"]), workers=1, lifespan="off", timeout_keep_alive=5,
        limit_concurrency=64, ws_max_size=1048576, ws_ping_interval=20, ws_ping_timeout=20, ws_per_message_deflate=False,
        timeout_graceful_shutdown=30, proxy_headers=False, access_log=False,
        ssl_certfile=str(certs.cert), ssl_keyfile=str(certs.key),
    )
    return config


def build_server(config: Any) -> Any:
    import uvicorn

    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[no-untyped-def]
            # serve_both() owns SIGTERM and SIGINT for both servers.
            yield

    return Server(config)


async def serve_both(app: Any, primary_config: Any, settings: Settings, certs: TlsPaths | None, *, install_signals: bool = True, stop: asyncio.Event | None = None) -> None:
    """Run the loopback server and the LAN server in this event loop until a signal stops them.

    The LAN listener is optional: when its port is busy or the certificate cannot be read,
    `lan_listener_failed reason=...` is logged and the loopback server carries on alone.
    """
    primary = build_server(primary_config)
    lan_server: Any = None
    lan_task: asyncio.Task[None] | None = None
    sock: socket.socket | None = None
    try:
        if certs is None:
            log.error("lan_listener_failed reason=certificate_unavailable")
        else:
            try:
                check_pair(certs)
                sock = bind_socket(int(settings.lan["port"]))
            except TlsError:
                log.error("lan_listener_failed reason=certificate_unavailable")
            except OSError as exc:
                log.error("lan_listener_failed reason=%s", "port_in_use" if exc.errno in (98, 48, 10048) else "bind_failed")
        if sock is not None and certs is not None:
            try:
                lan_server = build_server(lan_config(app, settings, certs))
                # Load now so a bad certificate is reported here and not inside the task.
                lan_server.config.load()
            except (OSError, ssl.SSLError, ValueError):
                log.error("lan_listener_failed reason=certificate_unavailable")
                sock.close()
                sock, lan_server = None, None
        if lan_server is not None:
            lan_task = asyncio.create_task(_run_lan(primary, lan_server, sock))
        def stop_all() -> None:
            primary.should_exit = True
            if lan_server is not None:
                lan_server.should_exit = True

        watcher: asyncio.Task[Any] | None = None
        if stop is not None:
            async def wait_for_stop() -> None:
                await stop.wait()
                stop_all()
            watcher = asyncio.create_task(wait_for_stop())
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.add_signal_handler(sig, stop_all)
        try:
            await primary.serve()
        finally:
            if watcher is not None:
                watcher.cancel()
            if lan_server is not None:
                lan_server.should_exit = True
            if lan_task is not None:
                await asyncio.gather(lan_task, return_exceptions=True)
    finally:
        if sock is not None:
            sock.close()
        if install_signals:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(sig)


async def _run_lan(primary: Any, lan_server: Any, sock: socket.socket | None) -> None:
    # The app is only ready once the loopback server has finished its lifespan startup.
    while not primary.started and not primary.should_exit:
        await asyncio.sleep(0.05)
    if primary.should_exit and not primary.started:
        return
    try:
        await lan_server.serve(sockets=[sock])
    except (OSError, ssl.SSLError, SystemExit):
        log.error("lan_listener_failed reason=listener_stopped")
    except Exception:  # noqa: BLE001 - the LAN listener must never take the service down
        log.error("lan_listener_failed reason=listener_error")


def summary(settings: Settings, certs: TlsPaths) -> dict[str, object]:
    """Non-secret facts for `lan status` and `doctor`."""
    result: dict[str, object] = {"enabled": settings.lan["enabled"], "port": settings.lan["port"], "address": detect_address(str(settings.lan["address"])) or ""}
    try:
        result["pin"] = pin_of_file(certs.cert)
    except TlsError:
        result["pin"] = ""
    return result

