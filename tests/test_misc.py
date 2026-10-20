import pytest

from viska_remote.asr import pcm16_to_float32
from viska_remote.config import ConfigError, Settings
from viska_remote.textclean import join_segments


def test_settings_defaults():
    s = Settings.from_env({"VISKA_REMOTE_TOKEN": "x" * 20})
    assert (s.model, s.host, s.port, s.proofread_timeout) == (
        "KBLab/kb-whisper-large", "127.0.0.1", 8765, 4.0)
    assert s.model_revision and s.model_name == "kb-whisper-large"
    assert s.resolved_compute_type("cuda") == "int8_float16"
    assert s.resolved_compute_type("cpu") == "int8"


def test_token_required():
    with pytest.raises(ConfigError):
        Settings.from_env({})


def test_pcm_conversion_drops_odd_byte():
    a = pcm16_to_float32(b"\x00\x40\x00\xc0\x01")
    assert a.tolist() == [0.5, -0.5]


def test_join_segments_cleans():
    assert join_segments(["Tack för att du tittade.", "Hej [MUSIC] där", "Textning: SVT"]) == "Hej där"


def test_token_redaction_filter():
    import logging
    from viska_remote.__main__ import RedactToken
    rec = logging.LogRecord("uvicorn.error", logging.INFO, "", 0,
                            '%s - "WebSocket %s" [accepted]',
                            ("1.2.3.4:5", "/v1/dictate?token=SECRET123&x=1"), None)
    assert RedactToken().filter(rec)
    assert "SECRET123" not in rec.getMessage() and "token=***&x=1" in rec.getMessage()
