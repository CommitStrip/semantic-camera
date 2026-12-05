"""公开导出必须只含脱敏数据（端到端，虚构敏感串）。

重点：health 同时返回 runtime 与 runtime_public，**不代表整份 health 可公开**。
真正对外的是：日报导出、复制诊断信息。这两条路径都不得带原始 runtime。
"""

from __future__ import annotations

import json

import pytest

# 虚构敏感串：真实形态，假值。
FAKE_USER = "demo-operator"
FAKE_URL = "rtmp://demo:notarealpw@198.51.100.7:1935/live/TOKENABCD1234?a=b"
FAKE_DB = r"C:\Users\demo-operator\AppData\Local\scam\events-v3.db"


def _assert_clean(text):
    payload = text if isinstance(text, str) else json.dumps(text,
                                                         ensure_ascii=False)
    for secret in (FAKE_USER, "notarealpw", "TOKENABCD1234"):
        assert secret not in payload, (secret, payload[:400])


@pytest.mark.parametrize("builder", [
    lambda: {"db": FAKE_DB},
    lambda: {"source": FAKE_URL},
    lambda: {"nested": [{"config_path": FAKE_DB}]},
    lambda: {"note": "failed at " + FAKE_DB},
    lambda: {"error": "open_failed url=" + FAKE_URL},
])
def test_redact_payload_covers_shapes(builder):
    from scam.public_diagnostics import redact_payload
    _assert_clean(redact_payload(builder()))


def test_health_public_variant_has_no_original_runtime(tmp_path):
    """公开变体不得内嵌原始 runtime（否则整份 health 仍不可分享）。"""
    from scam.server import _public_health_payload
    payload = {
        "cameras": [{"id": "c1"}],
        "runtime": {"storage_root": FAKE_DB,
                    "cameras": [{"camera": "c1",
                                 "source": FAKE_URL}]},
        "maintenance": {"state": "ok"},
    }
    public = _public_health_payload(payload)
    # 关键不是"有没有 runtime 这个键"，而是**里面的值是否已脱敏**：
    # 公开导出可以保留运行时信息（有诊断价值），但绝不能是原始值。
    _assert_clean(public)
    runtime = public.get("runtime") or {}
    assert runtime, "公开导出应保留脱敏后的运行时信息"
    assert runtime.get("storage_root") != FAKE_DB, "原始路径不得透传"


def test_daily_report_db_is_redacted():
    from scam.daily_report import build
    from scam.public_diagnostics import redact_path
    report = build(FAKE_DB, since=0, until=1)
    _assert_clean(report)
    assert report["db"] == redact_path(FAKE_DB)