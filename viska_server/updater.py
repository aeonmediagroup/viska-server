"""Transactional, signed side-by-side Viska Server updater."""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import importlib.resources
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # Ubuntu 22.04 ships Python 3.10.
    import tomli as tomllib  # type: ignore[no-redef]

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

LOG = logging.getLogger(__name__)
MAX_MANIFEST = 65536
MAX_WHEEL = 200 * 1024 * 1024


def rooted(path: str) -> Path:
    return Path(os.environ.get('VISKA_SERVER_ROOT', '') + path)


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, **kwargs)


def systemctl(*args: str) -> None:
    run(['systemctl', *args])


def control(command: str, **kwargs) -> dict:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(kwargs.get('timeout', 5) + 5)
    try:
        sock.connect(str(rooted('/run/viska-server/control.sock')))
        sock.sendall((json.dumps({'cmd': command, **kwargs}) + '\n').encode())
        chunks = bytearray()
        while b'\n' not in chunks:
            part = sock.recv(4096)
            if not part or len(chunks) + len(part) > MAX_MANIFEST:
                raise RuntimeError('Invalid control response')
            chunks.extend(part)
        return json.loads(chunks.split(b'\n', 1)[0])
    finally:
        sock.close()


def fetch(client: httpx.Client, url: str, limit: int) -> bytes:
    with client.stream('GET', url, follow_redirects=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > limit:
                raise ValueError('Download exceeds size limit')
            data.extend(chunk)
        return bytes(data)


def public_key():
    # Resource is loaded by the interpreter belonging to the active (root-owned) release.
    return serialization.load_pem_public_key(importlib.resources.files('viska_server').joinpath('keys/release-ed25519.pub').read_bytes())


def verified_manifest(client: httpx.Client, url: str) -> dict:
    raw = fetch(client, url, MAX_MANIFEST)
    signature = base64.b64decode(fetch(client, url + '.sig', 4096).strip(), validate=True)
    try:
        public_key().verify(signature, raw)
    except InvalidSignature as exc:
        raise ValueError('Invalid manifest signature') from exc
    manifest = json.loads(raw)
    if manifest.get('product') != 'viska-server':
        raise ValueError('Wrong manifest product')
    if not isinstance(manifest.get('seq'), int) or isinstance(manifest['seq'], bool) or manifest['seq'] < 1:
        raise ValueError('Invalid manifest sequence')
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:[a-zA-Z0-9.]*)?', manifest.get('version', '')):
        raise ValueError('Invalid release version')
    wheel = manifest['wheel']
    if not isinstance(wheel.get('size'), int) or not 0 < wheel['size'] <= MAX_WHEEL:
        raise ValueError('Invalid wheel size')
    if not re.fullmatch('[a-fA-F0-9]{64}', wheel.get('sha256', '')):
        raise ValueError('Invalid wheel checksum')
    if not isinstance(wheel.get('url'), str) or not wheel['url'].startswith('https://'):
        raise ValueError('Wheel URL must use HTTPS')
    minimum = manifest.get('min_python', '3.10')
    if not re.fullmatch(r'[0-9]+\.[0-9]+', minimum):
        raise ValueError('Invalid minimum Python version')
    if tuple(map(int, minimum.split('.'))) > sys.version_info[:2]:
        raise ValueError('Python is too old for this release')
    return manifest


def load_state(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {'seq': 0, 'bad_versions': []}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(state) + '\n')
    tmp.replace(path)


def in_window(window: str, now: datetime | None = None) -> bool:
    start, end = window.split('-')
    current = (now or datetime.now()).strftime('%H:%M')
    return start <= current < end if start <= end else current >= start or current < end


def switch(current: Path, destination: Path) -> None:
    temp = current.with_name('current.tmp')
    temp.unlink(missing_ok=True)
    temp.symlink_to(destination)
    os.replace(temp, current)


def install_wheel(target: Path, wheel: Path, accel: str) -> None:
    run(['python3', '-m', 'venv', str(target)])
    requirement = str(wheel) + ('[cuda]' if accel == 'cuda' else '')
    run([str(target / 'bin/python'), '-m', 'pip', 'install', requirement])


def healthy(client: httpx.Client, config: dict, timeout: float = 300) -> bool:
    home = config.get('memory', {}).get('home_model', '')
    deadline = time.monotonic() + timeout
    while True:
        try:
            server = config.get('server', {})
            host = server.get('host', '127.0.0.1')
            if host == '0.0.0.0':
                host = '127.0.0.1'
            response = client.get(f'http://{host}:{server.get("port", 8765)}/health', timeout=3)
            if response.status_code == 200 and response.json().get('ready') is True:
                if not home:
                    return True
                status = control('status')
                models = status.get('models', {})
                if (models.get(home, {}).get('state') if isinstance(models, dict) else next((m.get('state') for m in models if m.get('id') == home), None)) == 'gpu':
                    return True
        except (OSError, ValueError, httpx.HTTPError, RuntimeError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(3, max(0, deadline - time.monotonic())))


def lan_check(config: dict, attempts: int = 10, delay: float = 2.0) -> None:
    """Log whether the optional local-network listener answers; never decides a rollback."""
    lan = config.get('server', {}).get('lan', {})
    if not isinstance(lan, dict) or lan.get('enabled') is not True:
        return
    port = lan.get('port', 8766)
    try:
        from .lan import probe
        for attempt in range(attempts):
            result = probe(int(port))
            if result.tls and result.health == 200:
                LOG.info('lan_listener_ok port=%s', port)
                return
            if attempt + 1 < attempts:
                time.sleep(delay)
        LOG.warning('lan_listener_unhealthy port=%s detail=%s', port, result.detail or 'no_health')
    except Exception:  # noqa: BLE001 - a LAN fault must never trigger a rollback
        LOG.warning('lan_listener_check_failed port=%s', port)


@contextmanager
def lock():
    path = rooted('/run/viska-server-update.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as fd:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX)
        yield


def update(*, check: bool = False, force_window: bool = False, client: httpx.Client | None = None, now: datetime | None = None) -> int:
    with lock():
        config_path = rooted('/etc/viska-server/config.toml')
        config = tomllib.loads(config_path.read_text())
        settings = config.get('updates', {})
        manual_marker = rooted('/run/viska-server-update.manual')
        manual = manual_marker.exists()
        if manual:
            manual_marker.unlink()
        timer = os.environ.get('VISKA_UPDATE_TRIGGER') == 'timer' and not manual
        if settings.get('mode', 'auto') == 'off' and timer and not check:
            return 0
        state_path = rooted('/var/lib/viska-server-updater/state.json')
        state = load_state(state_path)

        def record_check(result: str) -> None:
            state['last_check'] = datetime.now(timezone.utc).isoformat()
            state['result'] = result
            save_state(state_path, state)
            # The service cannot read the root-only updater state directory.
            public = rooted('/var/lib/viska-server/updater-status.json')
            public.parent.mkdir(parents=True, exist_ok=True)
            temporary = public.with_suffix('.tmp')
            temporary.write_text(json.dumps({'last_check': state['last_check'], 'result': result}) + '\n')
            temporary.chmod(0o644)
            temporary.replace(public)

        owned_client = client is None
        if client is None:
            client = httpx.Client(timeout=httpx.Timeout(15, connect=5))
        try:
            manifest_url = settings.get('manifest_url', 'https://getviska.app/server/manifest.json')
            manifest = verified_manifest(client, manifest_url)
            seq, version = manifest['seq'], manifest['version']
            if seq <= state.get('seq', 0) or version in state.get('bad_versions', []):
                LOG.info('No eligible update')
                record_check('no_update')
                return 0
            print(f'Update available: {version}')
            if check:
                record_check(f'available: {version}')
                return 10
            if settings.get('mode') == 'notify':
                record_check(f'available: {version}')
                return 0
            if timer and not force_window and not in_window(settings.get('window', '03:00-05:00'), now):
                record_check(f'available: {version}')
                return 0
            releases = rooted('/opt/viska-server/releases')
            releases.mkdir(parents=True, exist_ok=True)
            destination = releases / version
            if destination.exists() and destination.resolve() == rooted('/opt/viska-server/current').resolve():
                raise ValueError('Manifest version is already active')
            wheel_info = manifest['wheel']
            wheel_data = fetch(client, wheel_info['url'], MAX_WHEEL)
            if len(wheel_data) != wheel_info['size']:
                raise ValueError('Wheel size mismatch')
            if hashlib.sha256(wheel_data).hexdigest() != wheel_info['sha256']:
                raise ValueError('Wheel sha256 mismatch')
            name = wheel_info['url'].split('?', 1)[0].rsplit('/', 1)[-1]
            if not re.fullmatch(r'[\w.+-]+\.whl', name):
                raise ValueError('Invalid wheel filename')
            downloads = rooted('/var/lib/viska-server-updater/downloads')
            downloads.mkdir(parents=True, exist_ok=True, mode=0o700)
            wheel_path = downloads / name
            wheel_path.write_bytes(wheel_data)
            temp = releases / (version + '.tmp')
            if temp.exists():
                shutil.rmtree(temp)
            profile = rooted('/etc/viska-server/install.env')
            accel = next((line.split('=', 1)[1].strip().strip('"') for line in profile.read_text().splitlines() if line.startswith('ACCEL=')), 'cpu') if profile.exists() else 'cpu'
            if accel not in {'cpu', 'cuda', 'rocm'}:
                raise ValueError('Invalid install profile')
            try:
                install_wheel(temp, wheel_path, accel)
                if destination.exists():
                    shutil.rmtree(destination)
                temp.rename(destination)
            except BaseException:
                shutil.rmtree(temp, ignore_errors=True)
                raise
            current = rooted('/opt/viska-server/current')
            previous = current.resolve(strict=True)
            drained = False
            try:
                result = control('drain', timeout=600)
                drained = True
            except (FileNotFoundError, ConnectionRefusedError):
                # The service is not running, for example because it failed to start:
                # there is nothing to drain, and the update may be what repairs it.
                LOG.warning('Service not running; updating without draining')
                result = {'ok': True}
            except BaseException:
                control('resume')
                raise
            if not result.get('ok'):
                control('resume')
                LOG.warning('Update postponed: active sessions remain')
                record_check(f'postponed: {version}')
                return 0
            backup = config_path.with_name(f'config.toml.bak-{previous.name}')
            switched = False
            try:
                shutil.copy2(config_path, backup)
                run([str(destination / 'bin/python'), '-m', 'viska_server', 'migrate'])
                switch(current, destination)
                switched = True
                systemctl('restart', 'viska-server')
                if not healthy(client, config):
                    raise RuntimeError('Health gate failed')
                lan_check(config)
            except BaseException:
                if switched:
                    switch(current, previous)
                if backup.exists():
                    shutil.copy2(backup, config_path)
                try:
                    systemctl('restart', 'viska-server')
                finally:
                    if drained:
                        try:
                            control('resume')
                        except OSError:
                            LOG.exception('Could not resume previous service after failed update')
                    state.setdefault('bad_versions', []).append(version)
                    record_check(f'failed: {version}')
                    LOG.error('Update to %s failed; restored previous release', version)
                raise
            state['seq'] = seq
            record_check(f'installed: {version}')
            for candidate in releases.iterdir():
                if candidate.is_dir() and candidate not in {previous, destination}:
                    shutil.rmtree(candidate)
            return 0
        finally:
            if owned_client:
                client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description='Signed Viska Server updater')
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--force-window', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        sys.exit(update(check=args.check, force_window=args.force_window))
    except Exception:
        LOG.exception('Update failed')
        sys.exit(1)


if __name__ == '__main__':
    main()
