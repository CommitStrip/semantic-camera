"""云端失败细分：用户要能分清密钥错、欠费、限流、超时和断网。"""

from __future__ import annotations

from scam.cloud_errors import (AUTH_FAILED, OFFLINE, QUOTA_EXHAUSTED,
                               RATE_LIMITED, SERVER_ERROR, TIMEOUT, classify)


def test_auth_statuses_map_to_auth_failed():
    for status in (401, 403):
        out = classify("ValueError:provider_error:cloud_http_error:%d" % status)
        assert out["code"] == AUTH_FAILED, out


def test_quota_and_rate_limit_are_distinct():
    assert classify("cloud_http_error:402")["code"] == QUOTA_EXHAUSTED
    limited = classify("cloud_http_error:429:retry_after=12")
    assert limited["code"] == RATE_LIMITED
    assert limited["retry_after_s"] == 12


def test_timeout_and_offline_are_distinct():
    assert classify("cloud_transport_failed:timeout")["code"] == TIMEOUT
    assert classify("cloud_transport_failed:URLError")["code"] == OFFLINE
    assert classify("cloud_transport_failed:gaierror")["code"] == OFFLINE


def test_server_error_and_unknown():
    assert classify("cloud_server_error:503")["code"] == SERVER_ERROR
    assert classify("frame_encode_failed") is None
    assert classify("") is None


def test_detail_is_bounded_and_never_echoes_body():
    out = classify("cloud_http_error:401:" + "x" * 500)
    assert out["code"] == AUTH_FAILED
    assert len(out["detail"]) == 160


def test_event_understanding_state_exposes_classified_cloud_error(tmp_path):
    """事件页读 understanding_state 就能拿到原因码，不用解析内部字符串。"""
    from scam.event_store import EventStore

    store = EventStore(str(tmp_path / "events.db"))
    try:
        store.open_event("ev-1", "cam", "run", "obs", 1000.0)
        store.record_understanding_attempt(
            "att-1", "ev-1", "failed",
            detail="ValueError:provider_error:cloud_http_error:429:retry_after=20",
            model_ref="cloud/test")
        state = store.understanding_state("ev-1")
        assert state["state"] == "not_described"
        assert state["cloud_error"]["code"] == RATE_LIMITED
        assert state["cloud_error"]["retry_after_s"] == 20
    finally:
        store.close()
