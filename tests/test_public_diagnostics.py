"""公开诊断脱敏回归（真实形态字符串，不使用真实凭据）。"""

from __future__ import annotations

import json

import pytest

# 刻意用**明显的假凭据**：a/b 这种短串不会与真实密钥混淆。
FAKE_URL = "rtsp://demo:notarealpw@192.0.2.10:554/Streaming/x?token=FAKE123"
FAKE_WIN = r"C:\Users\demo-user\AppData\Local\scam\events.db"
FAKE_POSIX = "/home/demo-user/.config/scam/venue.json"


@pytest.mark.parametrize("value,secret", [
    (FAKE_URL, "notarealpw"),
    (FAKE_URL, "FAKE123"),
    (FAKE_WIN, "demo-user"),
    (FAKE_POSIX, "demo-user"),
])
def test_no_secret_survives(value, secret):
    from scam.public_diagnostics import redact_payload, redact_text
    payload = {"source": value, "config_path": value, "note": value}
    dumped = json.dumps(redact_payload(payload), ensure_ascii=False)
    assert secret not in dumped, dumped
    assert secret not in redact_text(value)


def test_url_keeps_protocol_and_host():
    from scam.public_diagnostics import redact_payload
    out = redact_payload({"source": FAKE_URL})["source"]
    assert out.startswith("rtsp://")
    assert "192.0.2.10" in out


def test_path_keeps_filename_for_diagnosis():
    from scam.public_diagnostics import redact_path
    assert "events.db" in redact_path(FAKE_WIN)
    assert "venue.json" in redact_path(FAKE_POSIX)
    assert "Users" not in redact_path(FAKE_WIN)


def test_relative_paths_untouched():
    from scam.public_diagnostics import redact_path
    assert redact_path("models/rtmdet-n-person.onnx") == (
        "models/rtmdet-n-person.onnx")


def test_nondiagnostic_fields_preserved():
    from scam.public_diagnostics import redact_payload
    payload = {"camera_id": "front-door", "error": "open_failed",
               "frames": 42, "ok": False}
    assert redact_payload(payload) == payload


def test_path_token_in_url_masked():
    from scam.public_diagnostics import redact_payload
    out = redact_payload(
        {"source": "rtmp://h/live/TOKENABCDEF123456/stream"})["source"]
    assert "TOKENABCDEF123456" not in out


def test_redaction_is_recursive():
    from scam.public_diagnostics import redact_payload
    out = redact_payload({"a": {"b": [{"config_path": FAKE_WIN}]}})
    assert "demo-user" not in json.dumps(out, ensure_ascii=False)


def test_reuses_existing_redactor_not_a_third_one():
    """脱敏必须复用 stream_protocols，不另建实现。"""
    import inspect
    from scam import public_diagnostics
    src = inspect.getsource(public_diagnostics)
    assert "redact_source" in src