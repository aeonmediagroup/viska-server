"""Signed updater integration tests; no network, systemd, venv, or GPU needed."""
import base64
import hashlib
import json
from datetime import datetime

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from viska_server import updater


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv('VISKA_SERVER_ROOT', str(tmp_path))
    config = tmp_path / 'etc/viska-server/config.toml'
    config.parent.mkdir(parents=True)
    config.write_text('[memory]\nhome_model = "sample"\n[updates]\nmode = "auto"\nwindow = "03:00-05:00"\nmanifest_url = "https://example.test/manifest.json"\n')
    release = tmp_path / 'opt/viska-server/releases/0.2.0'
    release.mkdir(parents=True)
    current = release.parent.parent / 'current'
    current.symlink_to(release)
    events = []
    monkeypatch.setattr(updater, 'systemctl', lambda *args: events.append(('systemctl', args)))
    monkeypatch.setattr(updater, 'run', lambda cmd, **kw: events.append(('run', cmd)))
    def install(target, wheel, accel):
        (target / 'bin').mkdir(parents=True)
        (target / 'bin/viska-server').touch()
        events.append(('install', accel))
    monkeypatch.setattr(updater, 'install_wheel', install)
    monkeypatch.setattr(updater, 'control', lambda cmd, **kw: events.append(('control', cmd)) or ({'ok': True} if cmd == 'drain' else {'models': {'sample': {'state': 'gpu'}}}))
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(updater, 'public_key', lambda: key.public_key())
    wheel = b'fake wheel bytes'
    manifest = {'product': 'viska-server', 'seq': 1, 'version': '0.3.0', 'min_python': '3.10',
                'wheel': {'url': 'https://example.test/viska_server-0.3.0-py3-none-any.whl',
                          'size': len(wheel), 'sha256': hashlib.sha256(wheel).hexdigest()}}
    data = {'manifest': manifest, 'wheel': wheel, 'signature': None}
    def fetch(request):
        url = str(request.url)
        if url.endswith('manifest.json'):
            return httpx.Response(200, content=json.dumps(data['manifest']).encode())
        if url.endswith('manifest.json.sig'):
            raw = json.dumps(data['manifest']).encode()
            return httpx.Response(200, content=data['signature'] or base64.b64encode(key.sign(raw)))
        if url.endswith('.whl'):
            return httpx.Response(200, content=data['wheel'])
        if url.endswith('/health'):
            return httpx.Response(200, json={'ready': True})
        return httpx.Response(404)
    client = httpx.Client(transport=httpx.MockTransport(fetch))
    yield tmp_path, data, events, client, current, config
    client.close()


def test_good_signature_install_switch_prune(rig):
    root, _data, events, client, current, config = rig
    old = current.resolve()
    ancient = old.parent / '0.1.0'
    ancient.mkdir()
    assert updater.update(client=client) == 0
    assert current.resolve().name == '0.3.0'
    assert old.exists() and not ancient.exists()
    state = updater.load_state(root / 'var/lib/viska-server-updater/state.json')
    assert state['seq'] == 1
    assert state['result'] == 'installed: 0.3.0'
    assert datetime.fromisoformat(state['last_check']).utcoffset().total_seconds() == 0
    public = json.loads((root / 'var/lib/viska-server/updater-status.json').read_text())
    assert public == {'last_check': state['last_check'], 'result': state['result']}
    assert ('control', 'drain') in events
    assert ('systemctl', ('restart', 'viska-server')) in events
    # The release venv was moved after pip install, so its console script cannot run.
    assert ('run', [str(current.parent / 'releases/0.3.0/bin/python'), '-m', 'viska_server', 'migrate']) in events
    assert (config.parent / 'config.toml.bak-0.2.0').exists()


@pytest.mark.parametrize('damage', ['signature', 'product', 'seq', 'sha', 'size'])
def test_reject_invalid_release(rig, damage):
    root, data, events, client, current, _ = rig
    if damage == 'signature':
        data['signature'] = base64.b64encode(b'0' * 64)
    elif damage == 'product':
        data['manifest']['product'] = 'not-viska'
    elif damage == 'seq':
        updater.save_state(root / 'var/lib/viska-server-updater/state.json', {'seq': 2, 'bad_versions': []})
        assert updater.update(client=client) == 0
        assert current.resolve().name == '0.2.0'
        return
    elif damage == 'sha':
        data['wheel'] = b'changed wheel of same length'[:len(data['wheel'])].ljust(len(data['wheel']), b'x')
    else:
        data['wheel'] += b'0'
    with pytest.raises((ValueError, Exception)):
        updater.update(client=client)
    assert current.resolve().name == '0.2.0'
    assert not any(event[0] == 'install' for event in events)


def test_drain_refused_resumes_without_switch(rig, monkeypatch):
    _, _, events, client, current, _ = rig
    monkeypatch.setattr(updater, 'control', lambda cmd, **kw: events.append(('control', cmd)) or {'ok': False})
    assert updater.update(client=client) == 0
    assert current.resolve().name == '0.2.0'
    assert ('control', 'resume') in events


def test_health_failure_rolls_back_and_marks_bad(rig, monkeypatch):
    root, _, events, client, current, config = rig
    monkeypatch.setattr(updater, 'healthy', lambda *args: False)
    with pytest.raises(RuntimeError, match='Health gate'):
        updater.update(client=client)
    assert current.resolve().name == '0.2.0'
    assert updater.load_state(root / 'var/lib/viska-server-updater/state.json')['bad_versions'] == ['0.3.0']
    assert sum(1 for event in events if event == ('systemctl', ('restart', 'viska-server'))) == 2
    assert config.read_text() == (config.parent / 'config.toml.bak-0.2.0').read_text()


def test_notify_mode(rig, monkeypatch):
    _, _, events, client, current, config = rig
    monkeypatch.setenv('VISKA_UPDATE_TRIGGER', 'timer')
    config.write_text(config.read_text().replace('mode = "auto"', 'mode = "notify"'))
    assert updater.update(client=client) == 0
    assert current.resolve().name == '0.2.0'
    assert not events
    assert updater.update(check=True, client=client) == 10
    assert updater.load_state(rig[0] / 'var/lib/viska-server-updater/state.json')['result'] == 'available: 0.3.0'


def test_window_manual_override_and_force(rig, monkeypatch):
    _, _, events, client, current, _ = rig
    monkeypatch.setenv('VISKA_UPDATE_TRIGGER', 'timer')
    outside = datetime(2026, 10, 20, 12, 0)
    assert updater.update(client=client, now=outside) == 0
    assert current.resolve().name == '0.2.0'
    assert not events
    assert updater.update(client=client, now=outside, force_window=True) == 0
    assert current.resolve().name == '0.3.0'


def test_window_midnight():
    assert updater.in_window('23:00-02:00', datetime(2026, 10, 20, 1, 0))
    assert not updater.in_window('23:00-02:00', datetime(2026, 10, 20, 12, 0))


def test_health_uses_configured_address_and_port(rig):
    _root, _data, _events, _client, _current, _config = rig
    seen = []
    class HealthClient:
        def get(self, url, **kwargs):
            seen.append(url)
            return httpx.Response(200, json={"ready": True})
    assert updater.healthy(HealthClient(), {"server": {"host": "127.0.0.2", "port": 9876}}, timeout=0)
    assert seen == ["http://127.0.0.2:9876/health"]


def test_manual_marker_bypasses_timer_restrictions(rig, monkeypatch):
    root, _data, events, client, current, config = rig
    monkeypatch.setenv("VISKA_UPDATE_TRIGGER", "timer")
    config.write_text(config.read_text().replace('mode = "auto"', 'mode = "off"'))
    marker = root / "run/viska-server-update.manual"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert updater.update(client=client, now=datetime(2026, 10, 20, 12, 0)) == 0
    assert current.resolve().name == "0.3.0"
    assert not marker.exists()
    assert ("control", "drain") in events


def test_update_proceeds_when_the_service_is_not_running(rig, monkeypatch):
    _root, _data, events, client, current, _config = rig

    def control(cmd, **kw):
        events.append(('control', cmd))
        if cmd == 'drain':
            raise ConnectionRefusedError()
        return {'models': {'sample': {'state': 'gpu'}}}

    monkeypatch.setattr(updater, 'control', control)
    # A service that failed to start has no control socket: the update may be the repair.
    assert updater.update(client=client) == 0
    assert current.resolve().name == '0.3.0'
    assert ('control', 'resume') not in events


def test_update_without_lan_never_touches_the_lan_listener(monkeypatch):
    from viska_server import lan
    monkeypatch.setattr(lan, 'probe', lambda *a, **k: pytest.fail('LAN probed although it is off'))
    updater.lan_check({'server': {'port': 8765}})
    updater.lan_check({'server': {'lan': {'enabled': False}}})


def test_lan_failure_after_update_is_logged_and_does_not_roll_back(rig, monkeypatch, caplog):
    from viska_server import lan
    _root, _data, events, client, current, config = rig
    config.write_text(config.read_text() + '[server.lan]\nenabled = true\nport = 9876\n')
    monkeypatch.setattr(lan, 'probe', lambda port, **k: lan.Probe(listening=False, detail='connection_refused'))
    monkeypatch.setattr(updater.time, 'sleep', lambda _s: None)
    with caplog.at_level('WARNING'):
        assert updater.update(client=client) == 0
    assert current.resolve().name == '0.3.0'
    assert 'lan_listener_unhealthy port=9876' in caplog.text
    assert events.count(('systemctl', ('restart', 'viska-server'))) == 1
