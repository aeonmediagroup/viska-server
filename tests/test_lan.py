"""Local-network listener: defaults stay untouched; the opt-in path speaks pinned TLS."""
from __future__ import annotations

import asyncio
import datetime
import os
import re
import signal
import socket
import ssl
import stat
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from viska_server import cli, lan, tls
from viska_server.app import create_app
from viska_server.config import ConfigError, Settings
from viska_server.scheduler import Scheduler

TOKEN = "a" * 40
OLD_SERVER_DEFAULTS = {"host": "127.0.0.1", "port": 8765, "public_url": "", "max_sessions": 4, "progressive": True}
OLD_UVICORN_OPTIONS = {"host": "127.0.0.1", "port": 8765, "workers": 1, "timeout_keep_alive": 5, "limit_concurrency": 64, "ws_max_size": 1048576, "ws_ping_interval": 20, "ws_ping_timeout": 20, "ws_per_message_deflate": False, "timeout_graceful_shutdown": 30, "proxy_headers": True, "forwarded_allow_ips": "127.0.0.1", "access_log": False}


class FakeEngine:
    def __init__(self, path, device, compute, index):
        self.loaded = True

    def transcribe(self, audio, lang, initial_prompt=""):
        return "words"

    def park(self):
        pass

    def restore(self):
        pass

    def unload(self):
        pass


class FakeProvider:
    def probe(self):
        return True

    def proofread(self, text, language, client_prompt, allow_client, timeout=None):
        return text, "default"

    def close(self):
        pass


async def aget(url: str, **kwargs):
    """Blocking requests would stall the servers that share this event loop."""
    return await asyncio.to_thread(httpx.get, url, **kwargs)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("VISKA_SERVER_ROOT", str(tmp_path))
    directory = tmp_path / "etc/viska-server"
    directory.mkdir(parents=True)
    (directory / "secrets.env").write_text(f"VISKA_SERVER_TOKEN={TOKEN}\n")
    (tmp_path / "var/lib/viska-server").mkdir(parents=True)
    return tmp_path


def write_config(root, body: str) -> None:
    (root / "etc/viska-server/config.toml").write_text("schema = 1\n" + body)


def tree(path) -> set[str]:
    return {str(p.relative_to(path)) for p in path.rglob("*")}


# ---- configuration -------------------------------------------------------------------------

def test_default_settings_have_lan_off_and_server_table_unchanged():
    settings = Settings()
    assert settings.lan == {"enabled": False, "port": 8766, "address": ""}
    assert settings.server == OLD_SERVER_DEFAULTS


def test_config_without_lan_section_loads_silently(root, caplog):
    write_config(root, "[server]\nport = 8765\npublic_url = \"https://x.example\"\n")
    with caplog.at_level("WARNING"):
        settings = Settings.load()
    assert settings.lan == {"enabled": False, "port": 8766, "address": ""}
    assert settings.server["public_url"] == "https://x.example" and "lan" not in settings.server
    assert "unknown_config_key" not in caplog.text


def test_lan_section_is_validated(root, caplog):
    write_config(root, "[server.lan]\nenabled = true\nport = 9000\naddress = \"192.168.1.20\"\n")
    with caplog.at_level("WARNING"):
        settings = Settings.load()
    assert settings.lan == {"enabled": True, "port": 9000, "address": "192.168.1.20"}
    assert "unknown_config_key" not in caplog.text
    for body in (
        "[server.lan]\nenabled = true\nport = 8765\n",  # same as server.port
        "[server]\nport = 8766\n[server.lan]\nenabled = true\n",  # collides with the default LAN port
        "[server.lan]\nport = 0\n",
        "[server.lan]\nport = 70000\n",
        "[server.lan]\nport = \"8766\"\n",
        "[server.lan]\nenabled = \"yes\"\n",
        "[server.lan]\naddress = \"8.8.8.8\"\n",
        "[server.lan]\naddress = \"fe80::1\"\n",
        "[server.lan]\naddress = \"not an address\"\n",
    ):
        write_config(root, body)
        with pytest.raises(ConfigError):
            Settings.load()
    write_config(root, "[server.lan]\nenabled = true\nunknown = 1\n")
    with caplog.at_level("WARNING"):
        Settings.load()
    assert "unknown_config_key section=server.lan key=unknown" in caplog.text


def test_migrate_leaves_a_config_without_lan_untouched(root):
    from viska_server.config import migrate
    write_config(root, "[server]\nport = 8765\nprogressive = true\n")
    before = (root / "etc/viska-server/config.toml").read_bytes()
    assert migrate() == []
    assert (root / "etc/viska-server/config.toml").read_bytes() == before


# ---- default behaviour is unchanged --------------------------------------------------------

def test_serve_without_lan_calls_uvicorn_run_exactly_as_before(root, monkeypatch):
    from unittest.mock import patch
    write_config(root, "[server]\nport = 8765\n")
    app = create_app(Settings(token=TOKEN), Scheduler(Settings(token=TOKEN), factory=FakeEngine), FakeProvider(), control_socket=False)
    calls = []
    boom = pytest.fail
    with patch("uvicorn.run", side_effect=lambda *a, **k: calls.append((a, k))), patch("viska_server.app.create_app", return_value=app), \
            patch.object(lan, "serve_both", side_effect=lambda *a, **k: boom("LAN path used")), patch.object(signal, "signal"):
        cli.serve()
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (app,) and kwargs == OLD_UVICORN_OPTIONS
    assert not (root / "var/lib/viska-server/tls").exists()
    assert tree(root / "var/lib/viska-server") == set()


def test_pair_without_lan_is_unchanged(root, capsys):
    import io

    import qrcode
    write_config(root, '[server]\npublic_url = "https://my-host.example:8443"\n')
    assert cli.main(["pair"]) == 0
    out = capsys.readouterr().out
    link = f"viska-voice://pair?url=https%3A%2F%2Fmy-host.example%3A8443&token={TOKEN}"
    qr = qrcode.QRCode(border=1)
    qr.add_data(link)
    qr.make(fit=True)
    buffer = io.StringIO()
    qr.print_ascii(out=buffer, invert=True)
    assert out == link + "\n" + buffer.getvalue()
    assert "pin=" not in out and "Local network" not in out
    assert not (root / "var/lib/viska-server/tls").exists()


def test_pair_without_lan_and_without_url_still_fails(root, capsys):
    write_config(root, "")
    assert cli.main(["pair"]) == 1
    assert "server.public_url must be set" in capsys.readouterr().err


def test_doctor_without_lan_prints_no_lan_lines(root, monkeypatch, capsys):
    write_config(root, "")
    monkeypatch.setattr(lan, "public_interface_addresses", lambda: pytest.fail("not without lan"))
    monkeypatch.setattr(cli.httpx, "get", lambda *a, **k: type("R", (), {"status_code": 200})())
    cli.doctor()
    assert "lan" not in capsys.readouterr().out.lower().replace("language", "")


# ---- certificate ---------------------------------------------------------------------------

def test_certificate_matches_the_protocol(tmp_path):
    paths = tls.ensure(tmp_path)
    cert = x509.load_pem_x509_certificate(paths.cert.read_bytes())
    key = serialization.load_pem_private_key(paths.key.read_bytes(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey) and cert.public_key().curve.name == "secp256r1"
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)
    assert cert.issuer == cert.subject
    assert cert.not_valid_after_utc == datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=datetime.timezone.utc)
    assert cert.not_valid_before_utc < datetime.datetime.now(datetime.timezone.utc)
    extensions = {type(e.value): e for e in cert.extensions}
    assert len(cert.extensions) == 5
    basic = extensions[x509.BasicConstraints]
    assert basic.critical and basic.value.ca is False
    usage = extensions[x509.KeyUsage]
    assert usage.critical and usage.value.digital_signature
    assert not any((usage.value.content_commitment, usage.value.key_encipherment, usage.value.data_encipherment, usage.value.key_agreement, usage.value.key_cert_sign, usage.value.crl_sign))
    eku = extensions[x509.ExtendedKeyUsage]
    assert not eku.critical and list(eku.value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    ski = extensions[x509.SubjectKeyIdentifier]
    assert ski.value == x509.SubjectKeyIdentifier.from_public_key(cert.public_key())
    san = extensions[x509.SubjectAlternativeName]
    assert not san.critical and list(san.value) == [x509.DNSName("viska-host.invalid")]
    assert x509.AuthorityKeyIdentifier not in extensions


def test_key_file_is_private_and_never_overwritten(tmp_path):
    paths = tls.ensure(tmp_path)
    assert stat.S_IMODE(paths.key.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.key.parent.stat().st_mode) == 0o700
    key_bytes, cert_bytes = paths.key.read_bytes(), paths.cert.read_bytes()
    assert tls.ensure(tmp_path) == paths
    assert (paths.key.read_bytes(), paths.cert.read_bytes()) == (key_bytes, cert_bytes)
    with pytest.raises(FileExistsError):
        tls._write_exclusive(paths.key, b"other", 0o600)
    assert paths.key.read_bytes() == key_bytes


def test_half_a_pair_is_an_error_not_an_overwrite(tmp_path):
    paths = tls.ensure(tmp_path)
    paths.cert.unlink()
    key_bytes = paths.key.read_bytes()
    with pytest.raises(tls.TlsError):
        tls.ensure(tmp_path)
    assert paths.key.read_bytes() == key_bytes


def test_pin_format():
    pin = tls.pin(b"certificate bytes")
    assert re.fullmatch(r"cert-sha256:[A-Za-z0-9_-]{43}", pin)
    import base64
    import hashlib
    assert pin == "cert-sha256:" + base64.urlsafe_b64encode(hashlib.sha256(b"certificate bytes").digest()).decode().rstrip("=")


def test_pin_of_file_uses_the_der_certificate(tmp_path):
    paths = tls.ensure(tmp_path)
    der = x509.load_pem_x509_certificate(paths.cert.read_bytes()).public_bytes(serialization.Encoding.DER)
    assert tls.pin_of_file(paths.cert) == tls.pin(der)


def test_renew_replaces_key_and_certificate(tmp_path):
    paths = tls.ensure(tmp_path)
    old_pin, old_key = tls.pin_of_file(paths.cert), paths.key.read_bytes()
    renewed = tls.renew(tmp_path)
    assert renewed == paths
    assert tls.pin_of_file(paths.cert) != old_pin and paths.key.read_bytes() != old_key
    assert stat.S_IMODE(paths.key.stat().st_mode) == 0o600
    assert sorted(p.name for p in paths.key.parent.iterdir()) == ["host.crt", "host.key"]
    tls.check_pair(paths)


def test_mismatched_pair_is_detected(tmp_path):
    paths = tls.ensure(tmp_path)
    other = tls.generate()[0]
    paths.key.write_bytes(other)
    with pytest.raises(tls.TlsError):
        tls.check_pair(paths)


# ---- middleware ----------------------------------------------------------------------------

async def run_scope(guard, scope, messages=None):
    sent = []
    queue = list(messages or [{"type": "websocket.connect"}])

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await guard(scope, receive, send)
    return sent


def http_scope(client, path="/health", headers=()):
    return {"type": "http", "method": "GET", "path": path, "client": client, "headers": list(headers)}


@pytest.mark.parametrize("host,allowed", [
    ("10.0.0.1", True), ("10.255.255.255", True), ("172.16.0.1", True), ("172.31.255.255", True), ("192.168.1.20", True),
    ("169.254.10.10", True), ("127.0.0.1", True), ("::ffff:192.168.1.5", True),
    ("8.8.8.8", False), ("172.32.0.1", False), ("172.15.255.255", False), ("100.64.0.1", False), ("11.0.0.1", False),
    ("192.169.0.1", False), ("::1", False), ("2001:db8::1", False), ("garbage", False), ("", False), (None, False),
])
def test_peer_allowed(host, allowed):
    assert lan.peer_allowed(host) is allowed


async def test_guard_refuses_public_http_peers_with_403():
    called = []

    async def inner(scope, receive, send):
        called.append(scope)

    sent = await run_scope(lan.LanGuard(inner), http_scope(("8.8.8.8", 5555)))
    assert not called
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 403
    assert sent[1]["type"] == "http.response.body"
    sent = await run_scope(lan.LanGuard(inner), http_scope(None))
    assert sent[0]["status"] == 403 and not called


async def test_guard_refuses_public_websocket_peers_before_accept():
    called = []

    async def inner(scope, receive, send):
        called.append(scope)

    sent = await run_scope(lan.LanGuard(inner), {"type": "websocket", "path": "/v1/dictate", "client": ("203.0.113.9", 1), "headers": []})
    assert not called
    assert [m["type"] for m in sent] == ["websocket.close"]


async def test_guard_hides_local_only_routes_and_strips_forwarding_headers():
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope)

    guard = lan.LanGuard(inner)
    sent = await run_scope(guard, http_scope(("192.168.1.9", 1), "/v1/local/proof"))
    assert sent[0]["status"] == 404 and not seen
    headers = [(b"authorization", b"Bearer x"), (b"X-Forwarded-For", b"10.9.9.9"), (b"forwarded", b"for=1.2.3.4"), (b"x-real-ip", b"1.1.1.1")]
    await run_scope(guard, http_scope(("192.168.1.9", 1), "/v1/models", headers))
    assert seen[0]["headers"] == [(b"authorization", b"Bearer x")]
    lifespan = {"type": "lifespan"}
    await run_scope(guard, lifespan)
    assert seen[-1] is lifespan


def test_detect_address(monkeypatch):
    class FakeSocket:
        address = "192.168.1.20"

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def connect(self, target):
            assert target == ("192.0.2.1", 9)

        def getsockname(self):
            return (FakeSocket.address, 1234)

    monkeypatch.setattr(lan.socket, "socket", FakeSocket)
    assert lan.detect_address("") == "192.168.1.20"
    for address in ("100.64.1.2", "100.127.255.254", "169.254.3.4", "127.0.0.1", "8.8.8.8"):
        FakeSocket.address = address
        assert lan.detect_address("") is None
    for address in ("10.1.2.3", "172.20.0.5"):
        FakeSocket.address = address
        assert lan.detect_address("") == address
    assert lan.detect_address("10.0.0.7") == "10.0.0.7"


def test_pairing_link_is_url_encoded():
    pin = "cert-sha256:" + "A" * 43
    link = lan.pairing_link("192.168.1.20", 8766, "tok/en+1", pin)
    assert link == f"viska-voice://pair?url=https%3A%2F%2F192.168.1.20%3A8766&token=tok%2Fen%2B1&pin=cert-sha256%3A{'A' * 43}"
    query = parse_qs(urlparse(link).query)
    assert query == {"url": ["https://192.168.1.20:8766"], "token": ["tok/en+1"], "pin": [pin]}


# ---- real listeners ------------------------------------------------------------------------

@pytest.fixture
def served(root, monkeypatch):
    """Start the loopback and LAN servers in this event loop; yields a handle."""
    monkeypatch.setattr("viska_server.app.installed", lambda _key: True)
    monkeypatch.setattr("viska_server.scheduler.installed", lambda _key: True)
    state = root / "var/lib/viska-server"

    class Handle:
        pass

    async def start(*, certs="ensure", lan_port=None, install_signals=False):
        handle = Handle()
        handle.loopback, handle.lan_port = free_port(), lan_port or free_port()
        handle.settings = Settings(token=TOKEN, languages={"sv": "kb-whisper-medium-ct2", "en": "whisper-medium-en-ct2", "auto": ""}, lan={"enabled": True, "port": handle.lan_port, "address": ""})
        handle.app = create_app(handle.settings, Scheduler(handle.settings, factory=FakeEngine), FakeProvider(), control_socket=False)
        handle.certs = tls.ensure(state) if certs == "ensure" else certs
        config = uvicorn.Config(handle.app, host="127.0.0.1", port=handle.loopback, log_level="warning", proxy_headers=True, forwarded_allow_ips="127.0.0.1")
        handle.stop = asyncio.Event()
        handle.task = asyncio.create_task(lan.serve_both(handle.app, config, handle.settings, handle.certs, install_signals=install_signals, stop=handle.stop))
        for _ in range(100):
            await asyncio.sleep(0.1)
            if handle.task.done():
                break
            try:
                if (await aget(f"http://127.0.0.1:{handle.loopback}/health", timeout=1)).status_code == 200:
                    break
            except httpx.HTTPError:
                continue
        return handle

    return start


async def stop(handle):
    handle.stop.set()
    await asyncio.wait_for(handle.task, timeout=20)


async def wait_lan(handle) -> lan.Probe:
    for _ in range(60):
        result = await asyncio.to_thread(lan.probe, handle.lan_port)
        if result.tls:
            return result
        await asyncio.sleep(0.1)
    return result


async def test_lan_listener_speaks_tls_with_the_pinned_certificate(served):
    handle = await served()
    try:
        result = await wait_lan(handle)
        assert result.tls and result.health == 200
        assert result.pin == tls.pin_of_file(handle.certs.cert)
        def negotiated() -> str | None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            with socket.create_connection(("127.0.0.1", handle.lan_port), timeout=3) as raw, context.wrap_socket(raw) as secure:
                return secure.version()

        assert await asyncio.to_thread(negotiated) in ("TLSv1.2", "TLSv1.3")
        config = lan.lan_config(handle.app, handle.settings, handle.certs)
        config.load()
        assert config.ssl.minimum_version == ssl.TLSVersion.TLSv1_2 and config.ssl.maximum_version == ssl.TLSVersion.TLSv1_3
    finally:
        await stop(handle)


async def test_lan_listener_refuses_plain_http_and_checks_the_token(served):
    handle = await served()
    try:
        await wait_lan(handle)
        with pytest.raises(httpx.HTTPError):
            (await aget(f"http://127.0.0.1:{handle.lan_port}/health", timeout=3))
        async with httpx.AsyncClient(verify=False, base_url=f"https://127.0.0.1:{handle.lan_port}", timeout=5) as client:
            assert (await client.get("/health")).json()["product"] == "viska-server"
            assert (await client.get("/v1/models")).status_code == 401
            assert (await client.get("/v1/models", headers={"Authorization": "Bearer wrong"})).status_code == 401
            assert (await client.get("/v1/models", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 200
            assert (await client.get("/v1/local/proof")).status_code == 404
    finally:
        await stop(handle)


async def test_forwarded_for_is_not_trusted_on_the_lan_listener(served):
    handle = await served()
    try:
        await wait_lan(handle)
        async with httpx.AsyncClient(verify=False, base_url=f"https://127.0.0.1:{handle.lan_port}", timeout=5) as client:
            codes = [(await client.get("/v1/models", headers={"Authorization": "Bearer wrong", "X-Forwarded-For": f"10.1.1.{n}"})).status_code for n in range(13)]
        # Every attempt counts against the real peer, so the rate limit trips whatever the header says.
        assert codes[-1] == 429
    finally:
        await stop(handle)


async def test_websocket_over_the_lan_listener_needs_the_token(served):
    import websockets
    handle = await served()
    try:
        await wait_lan(handle)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        async with websockets.connect(f"wss://127.0.0.1:{handle.lan_port}/v1/dictate", ssl=context, additional_headers={"Authorization": f"Bearer {TOKEN}"}) as ws:
            await ws.send('{"type": "start", "lang": "sv"}')
            assert '"ready"' in await ws.recv()
    finally:
        await stop(handle)


async def test_guard_in_a_real_server_answers_403_to_http_and_websocket(root):
    import websockets
    port = free_port()

    async def inner(scope, receive, send):
        raise AssertionError("must not be reached")

    config = uvicorn.Config(lan.LanGuard(inner, networks=()), host="127.0.0.1", port=port, log_level="warning", lifespan="off")
    server = uvicorn.Server(config)
    server.capture_signals = lambda: __import__("contextlib").nullcontext()  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            await asyncio.sleep(0.1)
            if server.started:
                break
        assert (await aget(f"http://127.0.0.1:{port}/health")).status_code == 403
        with pytest.raises(websockets.exceptions.InvalidStatus) as caught:
            async with websockets.connect(f"ws://127.0.0.1:{port}/v1/dictate"):
                pass
        assert caught.value.response.status_code == 403
    finally:
        server.should_exit = True
        await task


async def test_busy_lan_port_does_not_stop_the_loopback_listener(served, caplog):
    holder = socket.socket()
    holder.bind(("0.0.0.0", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        with caplog.at_level("ERROR"):
            handle = await served(lan_port=port)
        try:
            assert (await aget(f"http://127.0.0.1:{handle.loopback}/health", timeout=3)).status_code == 200
            assert not handle.task.done()
        finally:
            await stop(handle)
        assert "lan_listener_failed reason=port_in_use" in caplog.text
    finally:
        holder.close()


async def test_missing_or_broken_certificate_does_not_stop_the_loopback_listener(served, caplog, root):
    with caplog.at_level("ERROR"):
        handle = await served(certs=None)
        try:
            assert (await aget(f"http://127.0.0.1:{handle.loopback}/health", timeout=3)).status_code == 200
        finally:
            await stop(handle)
    assert "lan_listener_failed reason=certificate_unavailable" in caplog.text
    caplog.clear()
    broken = tls.TlsPaths(key=root / "missing.key", cert=root / "missing.crt")
    with caplog.at_level("ERROR"):
        handle = await served(certs=broken)
        try:
            assert (await aget(f"http://127.0.0.1:{handle.loopback}/health", timeout=3)).status_code == 200
        finally:
            await stop(handle)
    assert "lan_listener_failed reason=certificate_unavailable" in caplog.text


async def test_sigterm_stops_both_servers(served):
    handle = await served(install_signals=True)
    assert (await wait_lan(handle)).tls
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(handle.task, timeout=20)
    assert handle.task.exception() is None
    assert not (await asyncio.to_thread(lan.probe, handle.lan_port)).listening
    with pytest.raises(httpx.HTTPError):
        (await aget(f"http://127.0.0.1:{handle.loopback}/health", timeout=2))


async def test_sigint_stops_both_servers(served):
    handle = await served(install_signals=True)
    assert (await wait_lan(handle)).tls
    os.kill(os.getpid(), signal.SIGINT)
    await asyncio.wait_for(handle.task, timeout=20)
    assert not (await asyncio.to_thread(lan.probe, handle.lan_port)).listening


# ---- command line --------------------------------------------------------------------------

def test_lan_enable_status_disable_and_pair(root, capsys, monkeypatch):
    write_config(root, '# keep me\n[server]\nport = 8765\npublic_url = "https://my-host.example"\n\n[languages]\nsv = "kb-whisper-medium-ct2"\n')
    monkeypatch.setattr(lan, "detect_address", lambda configured="": configured or "192.168.1.20")
    assert cli.main(["lan", "status"]) == 0
    assert "Local network: disabled" in capsys.readouterr().out
    assert not (root / "var/lib/viska-server/tls").exists()

    assert cli.main(["lan", "enable"]) == 0
    out = capsys.readouterr().out
    assert "Local network enabled" in out
    config_text = (root / "etc/viska-server/config.toml").read_text()
    assert "# keep me" in config_text and "[server.lan]" in config_text and "enabled = true" in config_text
    assert Settings.load().lan["enabled"] is True
    key = root / "var/lib/viska-server/tls/host.key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    pin = tls.pin_of_file(root / "var/lib/viska-server/tls/host.crt")
    assert pin in out
    assert "BEGIN" not in out and key.read_text().splitlines()[1][:20] not in out

    assert cli.main(["pair"]) == 0
    out = capsys.readouterr().out
    assert out.count("viska-voice://pair?") == 2 and "\nLocal network\n" in out
    lan_link = next(line for line in out.splitlines() if "pin=" in line)
    query = parse_qs(urlparse(lan_link).query)
    assert query["url"] == ["https://192.168.1.20:8766"] and query["pin"] == [pin] and query["token"] == [TOKEN]
    assert f"pin={pin.replace(':', '%3A')}" in lan_link
    first = out.splitlines()[0]
    assert first == f"viska-voice://pair?url=https%3A%2F%2Fmy-host.example&token={TOKEN}"

    assert cli.main(["lan", "status"]) == 0
    status = capsys.readouterr().out
    assert "Local network: enabled" in status and pin in status and "Address: 192.168.1.20" in status and "not answering" in status

    assert cli.main(["lan", "disable"]) == 0
    assert Settings.load().lan["enabled"] is False
    assert (root / "var/lib/viska-server/tls/host.key").exists()


def test_pair_lan_only_without_public_url(root, capsys, monkeypatch):
    write_config(root, "[server.lan]\nenabled = true\naddress = \"10.0.0.7\"\n")
    assert cli.main(["pair"]) == 0
    out = capsys.readouterr().out
    assert out.count("viska-voice://pair?") == 1
    assert "url=https%3A%2F%2F10.0.0.7%3A8766" in out and "&pin=cert-sha256%3A" in out


def test_pair_without_a_private_address_asks_for_one(root, capsys, monkeypatch):
    write_config(root, "[server.lan]\nenabled = true\n")
    monkeypatch.setattr(lan, "detect_address", lambda configured="": None)
    assert cli.main(["pair"]) == 0
    out = capsys.readouterr().out
    assert "server.lan.address" in out and "viska-voice://" not in out


def test_tls_renew_needs_confirmation(root, capsys):
    write_config(root, "[server.lan]\nenabled = true\n")
    assert cli.main(["lan", "enable"]) == 0
    capsys.readouterr()
    certs = tls.paths()
    old = tls.pin_of_file(certs.cert)
    assert cli.main(["tls", "renew"]) == 1
    assert "pairing" in capsys.readouterr().out and tls.pin_of_file(certs.cert) == old
    assert cli.main(["tls", "renew", "--yes"]) == 0
    out = capsys.readouterr().out
    new = tls.pin_of_file(certs.cert)
    assert new != old and new in out


def test_tls_renew_refuses_when_lan_was_never_enabled(root, capsys):
    write_config(root, "")
    assert cli.main(["tls", "renew", "--yes"]) == 1
    assert "lan enable" in capsys.readouterr().err
    assert not (root / "var/lib/viska-server/tls").exists()


def test_config_set_reaches_the_lan_table(root, capsys):
    write_config(root, "[server]\nport = 8765\n[server.lan]\nenabled = true\n")
    assert cli.main(["config", "set", "server.lan.port", "9100"]) == 0
    assert Settings.load().lan["port"] == 9100
    assert cli.main(["config", "set", "server.lan.port", "8765"]) == 78  # an enabled listener collides with server.port; rolled back
    assert Settings.load().lan["port"] == 9100


def test_doctor_reports_the_lan_listener_and_public_interfaces(root, monkeypatch, capsys):
    write_config(root, "[server.lan]\nenabled = true\nport = 8766\n")
    paths = tls.ensure(root / "var/lib/viska-server")
    monkeypatch.setattr(cli.httpx, "get", lambda *a, **k: type("R", (), {"status_code": 200})())
    monkeypatch.setattr(lan, "probe", lambda port, **k: lan.Probe(listening=True, tls=True, health=200, pin=tls.pin_of_file(paths.cert)))
    monkeypatch.setattr(lan, "public_interface_addresses", list)
    cli.doctor()
    out = capsys.readouterr().out
    assert "lan_listener: answers with TLS on port 8766 (/health 200)" in out
    assert "lan_certificate: valid" in out and "lan_pin_matches_file: True" in out and "lan_warning" not in out
    monkeypatch.setattr(lan, "probe", lambda port, **k: lan.Probe(listening=True, tls=True, health=200, pin="cert-sha256:other"))
    monkeypatch.setattr(lan, "public_interface_addresses", lambda: ["203.0.113.5"])
    cli.doctor()
    out = capsys.readouterr().out
    assert "lan_pin_matches_file: False" in out
    assert "lan_warning: the local-network port may be reachable from the internet; restrict it in the firewall" in out
    assert "203.0.113.5" not in out


def test_configs_valid_before_lan_stay_valid(root, caplog):
    # A server already on port 8766, and an old unknown `lan` key, must keep starting.
    for body, port in (("[server]\nport = 8766\n", 8766), ("[server]\nlan = \"office\"\n", 8765),
                       ("[server]\nlan = 1\n", 8765), ("[server.lan]\nport = 8765\n", 8765)):
        write_config(root, body)
        with caplog.at_level("WARNING"):
            settings = Settings.load()
        assert settings.server["port"] == port
        assert settings.lan["enabled"] is False
