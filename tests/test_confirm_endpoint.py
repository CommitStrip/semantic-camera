"""用户确认入口：只有人工确认才写习惯化缓存。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p4_habituation import HabituationCache
from scam.server import WorkbenchServer, WorkbenchState


def _seed(tmp_path, *, with_frame=True, with_description=True):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if with_frame:
            save_event_frame(str(db), "cam1", event,
                             np.full((360, 640, 3), 90, np.uint8),
                             observed_at=1000.0)
        if with_description:
            store.add_description(
                "d1", event, 1, "vlm", "画面中有一名人员经过", "low",
                model_ref="m1", t_created=1001.0,
                payload={"object_facts": ["person×1"], "kind": "observation"})
    return db, event


def _serve(tmp_path, db, cache):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0,
                             habituation=cache)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _post(base, payload):
    request = urllib.request.Request(
        base + "/api/convergence/descriptions/confirm",
        data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_confirm_writes_cache(tmp_path):
    db, event = _seed(tmp_path)
    cache = HabituationCache()
    server, thread = _serve(tmp_path, db, cache)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        status, body = _post(base, {"event_id": event,
                                    "description_id": "d1"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 200 and body["ok"] is True, body
    assert cache.status()["entries"] == 1


def test_confirm_without_frame_refused(tmp_path):
    db, event = _seed(tmp_path, with_frame=False)
    cache = HabituationCache()
    server, thread = _serve(tmp_path, db, cache)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        status, body = _post(base, {"event_id": event,
                                    "description_id": "d1"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 409
    assert body["reason"] == "baseline_frame_missing"
    assert cache.status()["entries"] == 0


def test_confirm_unknown_description_refused(tmp_path):
    db, event = _seed(tmp_path)
    cache = HabituationCache()
    server, thread = _serve(tmp_path, db, cache)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        status, body = _post(base, {"event_id": event,
                                    "description_id": "nope"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 409
    assert body["reason"] == "description_not_found"


def test_confirm_invalid_payload_refused(tmp_path):
    db, _event = _seed(tmp_path)
    cache = HabituationCache()
    server, thread = _serve(tmp_path, db, cache)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        status, _body = _post(base, {"event_id": "", "description_id": "d1"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 400


def test_cache_key_differs_by_class_set(tmp_path):
    """类别集不同的两次确认必须落到不同键（不互相复用）。"""
    db, event = _seed(tmp_path)
    cache = HabituationCache()
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    first = state.convergence_confirm_description(event, "d1", cache=cache)
    assert first["ok"] is True
    with EventStore(db) as store:
        store.add_description(
            "d2", event, 2, "vlm", "画面中有人拿着杯子", "low",
            model_ref="m1", t_created=1002.0,
            payload={"object_facts": ["person×1", "cup×1"]})
    second = state.convergence_confirm_description(event, "d2", cache=cache)
    assert second["ok"] is True
    assert first["key"] != second["key"]
    assert cache.status()["entries"] == 2
