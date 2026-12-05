"""分级授权与审计：谁能看统计、谁能看事件、谁能看原始证据，且拒绝要留痕。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import numpy as np
import pytest

from scam.access import ROLE_CAPABILITIES, allowed, resolve
from scam.audit import history, record
from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation

VIEWER = "tok-viewer-0001"
ANALYST = "tok-analyst-0001"
ADMIN = "tok-admin-0001"
TOKENS = {VIEWER: "viewer", ANALYST: "analyst", ADMIN: "admin"}


# -- 纯逻辑 -----------------------------------------------------------
def test_roles_have_expected_capabilities():
    assert ROLE_CAPABILITIES["viewer"] == frozenset({"stats"})
    assert "events" in ROLE_CAPABILITIES["analyst"]
    assert "evidence" not in ROLE_CAPABILITIES["analyst"]
    assert "evidence" in ROLE_CAPABILITIES["admin"]


def test_disabled_access_is_admin():
    session = resolve({}, {})
    assert session["role"] == "admin"
    assert allowed(session, "evidence") is True


def test_enabled_access_requires_token():
    session = resolve({"enabled": True, "tokens": TOKENS}, {})
    assert session["role"] is None
    assert session["reason"] == "missing_token"
    assert allowed(session, "stats") is False


def test_unknown_token_denied():
    session = resolve({"enabled": True, "tokens": TOKENS},
                      {"Authorization": "Bearer nope-nope-nope"})
    assert session["role"] is None
    assert session["reason"] == "unknown_token"


def test_bearer_token_resolves_role():
    session = resolve({"enabled": True, "tokens": TOKENS},
                      {"Authorization": "Bearer " + ANALYST})
    assert session["role"] == "analyst"
    assert allowed(session, "events") is True
    assert allowed(session, "evidence") is False


def test_token_env_avoids_plaintext(monkeypatch):
    monkeypatch.setenv("SCAM_TEST_TOKEN", ADMIN)
    session = resolve({"enabled": True,
                       "token_env": {"admin": "SCAM_TEST_TOKEN"}},
                      {"X-Api-Token": ADMIN})
    assert session["role"] == "admin"


# -- 审计 -------------------------------------------------------------
def test_audit_record_and_history(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        record(store, actor="analyst:to***01", role="analyst",
               action="read_evidence", target="/api/x", result="denied")
        record(store, actor="admin:ad***01", role="admin",
               action="write_config", target="/api/config", result="ok")
    entries = history(str(db))
    assert len(entries) == 2
    assert entries[0]["action"] == "write_config"      # 新的在前
    assert entries[1]["result"] == "denied"


def test_audit_history_filters(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        record(store, actor="a", role="admin", action="read_evidence",
               result="ok")
        record(store, actor="b", role="viewer", action="read_stats",
               result="ok")
    assert len(history(str(db), action="read_stats")) == 1
    assert len(history(str(db), actor="a")) == 1


def test_audit_does_not_store_content(tmp_path):
    """审计只记访问与操作，不能把画面或描述原文写进去。"""
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        record(store, actor="x", role="admin", action="read_evidence",
               target="/api/convergence/evidence/frame:abc", result="ok")
    text = json.dumps(history(str(db)), ensure_ascii=False)
    assert "frame:abc" in text          # 目标标识可以记
    assert "base64" not in text and "text" not in json.loads(text)[0]


# -- HTTP 门禁 ---------------------------------------------------------
def _seed(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                              "一名穿白色上衣的人走过门口", "low",
                              model_ref="m", t_created=1001.0)
    evidence_id, _err = save_event_frame(
        str(db), "cam1", event_id, np.full((360, 640, 3), 3, np.uint8),
        observed_at=1000.0)
    return db, event_id, evidence_id


def _serve(tmp_path, *, access_cfg):
    from scam.server import WorkbenchServer, WorkbenchState
    db, event_id, evidence_id = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    state.access = access_cfg
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]
    return server, base, db, event_id, evidence_id


def _get(url, token=None):
    request = urllib.request.Request(url)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.status, json.loads(response.read())


def test_disabled_access_keeps_working(tmp_path):
    server, base, db, event_id, evidence_id = _serve(tmp_path, access_cfg={})
    try:
        status, payload = _get(base + "/api/convergence/events")
        assert status == 200 and payload is not None
    finally:
        server.shutdown()
        server.server_close()


def test_viewer_can_read_stats_but_not_evidence(tmp_path):
    server, base, db, event_id, evidence_id = _serve(
        tmp_path, access_cfg={"enabled": True, "tokens": TOKENS})
    try:
        status, _payload = _get(base + "/api/health")
        assert status == 200
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(base + "/api/convergence/evidence/" + evidence_id, VIEWER)
        assert excinfo.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as excinfo2:
            _get(base + "/api/convergence/events", VIEWER)
        assert excinfo2.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_analyst_sees_events_not_evidence(tmp_path):
    server, base, db, event_id, evidence_id = _serve(
        tmp_path, access_cfg={"enabled": True, "tokens": TOKENS})
    try:
        status, _payload = _get(base + "/api/convergence/events", ANALYST)
        assert status == 200
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(base + "/api/convergence/evidence/" + evidence_id, ANALYST)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_admin_sees_evidence_and_audit(tmp_path):
    server, base, db, event_id, evidence_id = _serve(
        tmp_path, access_cfg={"enabled": True, "tokens": TOKENS})
    try:
        request = urllib.request.Request(
            base + "/api/convergence/evidence/" + evidence_id)
        request.add_header("Authorization", "Bearer " + ADMIN)
        with urllib.request.urlopen(request, timeout=15) as response:
            assert response.status == 200
        _status, payload = _get(base + "/api/audit", ADMIN)
        assert any(entry["action"] == "read_evidence"
                   for entry in payload["entries"])
    finally:
        server.shutdown()
        server.server_close()


def test_denied_access_is_audited(tmp_path):
    server, base, db, event_id, evidence_id = _serve(
        tmp_path, access_cfg={"enabled": True, "tokens": TOKENS})
    try:
        with pytest.raises(urllib.error.HTTPError):
            _get(base + "/api/convergence/evidence/" + evidence_id, VIEWER)
        _status, payload = _get(base + "/api/audit", ADMIN)
        denied = [entry for entry in payload["entries"]
                  if entry["result"] == "denied"]
        assert denied, "拒绝访问必须留下审计"
        assert denied[0]["action"] == "read_evidence"
    finally:
        server.shutdown()
        server.server_close()


def test_access_endpoint_reports_role(tmp_path):
    server, base, db, event_id, evidence_id = _serve(
        tmp_path, access_cfg={"enabled": True, "tokens": TOKENS})
    try:
        _status, payload = _get(base + "/api/access", ANALYST)
        assert payload["session"]["role"] == "analyst"
        assert "events" in payload["capabilities"]
        assert "evidence" not in payload["capabilities"]
    finally:
        server.shutdown()
        server.server_close()
