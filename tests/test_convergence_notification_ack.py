"""通知回执与人工确认：只改通知状态，不碰事件/描述。"""

from __future__ import annotations

import json
import threading
import urllib.request

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchServer, WorkbenchState


def _seed(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event_id = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0].event_id
        store.add_notification("n1", event_id, "initial_fact", "检测到变化",
                               dedupe_key="initial", t_event=1000.0,
                               created_at=1000.1)
        store.add_description("d1", event_id, 1, "vlm", "画面出现人员",
                              "low", t_created=1001.0)
    return db, event_id


def test_acknowledge_and_confirm_only_touch_notification(tmp_path):
    db, event_id = _seed(tmp_path)
    with EventStore(db) as store:
        before_event = dict(store.get_event(event_id))
        before_desc = [dict(r) for r in store.description_versions(event_id)]
        assert store.acknowledge_notification("n1") is True
        assert store.confirm_notification("n1") is True
        row = store.notifications_of(event_id)[0]
        assert row["state"] == "acknowledged"
        assert row["acknowledged_at"] is not None
        assert row["user_confirmed_at"] is not None
        after_event = store.get_event(event_id)
        for key in ("t_start", "t_last", "t_end", "state", "end_reason"):
            assert after_event[key] == before_event[key]
        assert [dict(r) for r in store.description_versions(event_id)] == \
            before_desc
        # 幂等：再次确认不改变首次时间
        first = row["user_confirmed_at"]
        store.confirm_notification("n1")
        assert store.notifications_of(event_id)[0]["user_confirmed_at"] == first


def test_http_notification_actions(tmp_path):
    db, event_id = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)

    def post(payload):
        request = urllib.request.Request(
            base + "/api/convergence/notifications/action",
            data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    try:
        assert post({"notification_id": "n1", "action": "ack"})["ok"] is True
        assert post({"notification_id": "n1",
                     "action": "confirm"})["ok"] is True
        with EventStore(db) as store:
            row = store.notifications_of(event_id)[0]
            assert row["state"] == "acknowledged"
            assert row["user_confirmed_at"] is not None
            assert store.get_event(event_id)["state"] == "open"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_invalid_action_rejected(tmp_path):
    db, _ = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    request = urllib.request.Request(
        base + "/api/convergence/notifications/action",
        data=json.dumps({"notification_id": "n1",
                         "action": "delete"}).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code = response.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert code == 400


def test_unknown_notification_returns_false(tmp_path):
    db, _ = _seed(tmp_path)
    with EventStore(db) as store:
        assert store.acknowledge_notification("missing") is False
        assert store.confirm_notification("missing") is False
