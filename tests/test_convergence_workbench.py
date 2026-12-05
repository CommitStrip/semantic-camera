"""收敛事件工作台读取面测试：新库只读、未接线不冒充、HTTP 端点。

合成新事件库 + 真实 WorkbenchState/HTTP handler；不读旧库、不启动相机。
"""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchServer, WorkbenchState


def _seed(path):
    with EventStore(path) as store:
        projector = EventProjector(store)
        projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="change",
            observed_at=1002.0, frame_id="f2"))
        event_id = store.list_open_events()[0]["event_id"]
        store.add_notification("n1", event_id, "initial_fact",
                               "检测到画面变化", dedupe_key="initial",
                               t_event=1000.0, created_at=1000.1)
        store.add_description("d1", event_id, 1, "initial_observation",
                              "画面发生变化", "confirmed",
                              evidence_refs=(), t_created=1000.2)
        return event_id


def test_unwired_state_reports_unavailable(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    payload = state.convergence_events()
    assert payload["available"] is False
    assert payload["events"] == []
    assert state.convergence_event_detail("missing") is None


def test_reads_new_event_store_without_legacy_tables(tmp_path):
    db = tmp_path / "events-v3.db"
    event_id = _seed(db)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)

    payload = state.convergence_events()
    assert payload["available"] is True
    assert len(payload["events"]) == 1
    event = payload["events"][0]
    assert event["event_id"] == event_id
    assert event["camera_id"] == "cam1"
    assert sorted(event["kinds"]) == ["change", "motion"]
    assert event["initial_notification"] == "检测到画面变化"

    detail = state.convergence_event_detail(event_id)
    assert detail["state"] == "open"
    assert len(detail["observations"]) == 2
    assert detail["observations"][0]["role"] == "member"
    assert len(detail["notifications"]) == 1
    assert len(detail["descriptions"]) == 1


def test_filters_camera_and_state(tmp_path):
    db = tmp_path / "events-v3.db"
    _seed(db)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    assert state.convergence_events(camera="other")["events"] == []
    assert len(state.convergence_events(state="open")["events"]) == 1
    assert state.convergence_events(state="closed")["events"] == []


def test_http_endpoints_serve_convergence_events(tmp_path):
    db = tmp_path / "events-v3.db"
    event_id = _seed(db)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(base + "/api/convergence/events",
                                    timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["available"] is True
        assert payload["events"][0]["event_id"] == event_id
        with urllib.request.urlopen(
                base + "/api/convergence/events/" + event_id,
                timeout=5) as response:
            detail = json.loads(response.read().decode("utf-8"))
        assert detail["event_id"] == event_id
        assert len(detail["observations"]) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_serves_convergence_evidence_frame(tmp_path):
    db = tmp_path / "events-v3.db"
    event_id = _seed(db)
    import numpy as np
    from scam.convergence_evidence import save_event_frame
    evidence_id, error = save_event_frame(
        str(db), "cam1", event_id, np.zeros((16, 24, 3), dtype=np.uint8),
        observed_at=1000.0)
    assert error is None
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(
                base + "/api/convergence/evidence/" + evidence_id,
                timeout=5) as response:
            body = response.read()
        assert response.status == 200
        assert body[:2] == b"\xff\xd8"      # JPEG SOI
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_unavailable_is_empty_not_error(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(base + "/api/convergence/events",
                                    timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["available"] is False
        assert payload["events"] == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
