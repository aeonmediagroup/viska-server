from viska_server.config import Settings, migrate

TEMPLATE = 'schema = 1\n\n[server]\n# Progressive transcription is opt-in.\nprogressive = false\nport = 8765\n'


def test_progressive_is_switched_on_once(tmp_path, monkeypatch):
    monkeypatch.setenv('VISKA_SERVER_ROOT', str(tmp_path))
    secrets = tmp_path / 'etc/viska-server/secrets.env'
    secrets.parent.mkdir(parents=True)
    secrets.write_text('VISKA_SERVER_TOKEN=' + 't' * 40 + '\n')
    config = tmp_path / 'config.toml'
    config.write_text(TEMPLATE)
    config.chmod(0o640)
    assert migrate(config) == ['server.progressive=true']
    text = config.read_text()
    assert 'progressive = true' in text and '# Progressive transcription is opt-in.' in text
    assert oct(config.stat().st_mode & 0o777) == '0o640'
    assert Settings.load(config).server['progressive'] is True
    # An administrator who turns it off again keeps that choice.
    config.write_text(TEMPLATE)
    assert migrate(config) == []
    assert Settings.load(config).server['progressive'] is False


def test_config_without_the_key_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv('VISKA_SERVER_ROOT', str(tmp_path))
    secrets = tmp_path / 'etc/viska-server/secrets.env'
    secrets.parent.mkdir(parents=True)
    secrets.write_text('VISKA_SERVER_TOKEN=' + 't' * 40 + '\n')
    config = tmp_path / 'config.toml'
    config.write_text('schema = 1\n')
    assert migrate(config) == []
    assert config.read_text() == 'schema = 1\n'
