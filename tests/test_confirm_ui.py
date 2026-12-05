"""确认入口：旧「确认此描述（允许后续复用）」按钮退场。

新界面是「确认已看」，走 notification 的 user-confirm（见
``api.js``/``event-detail.js``）；旧的描述确认按钮页面断言已删除，
保留 ``/api/convergence/descriptions/confirm`` 的 HTTP 契约：点击链路
必须能真正写入经验缓存。
"""

from __future__ import annotations

import json
import threading
import urllib.request

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p4_habituation import HabituationCache
from scam.server import WorkbenchServer, WorkbenchState


def _seed(tmp_path):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        save_event_frame(str(db), "cam1", event,
                         np.full((360, 640, 3), 90, np.uint8),
                         observed_at=1000.0)
        store.add_description("d1", event, 1, "vlm", "画面中有一名人员",
                              "low", model_ref="m1", t_created=1001.0,
                              payload={"object_facts": ["person×1"]})
    return db, event


def _serve(tmp_path, db, cache):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0,
                             habituation=cache)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_confirm_via_http_populates_cache(tmp_path):
    db, event = _seed(tmp_path)
    cache = HabituationCache()
    server, thread = _serve(tmp_path, db, cache)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    request = urllib.request.Request(
        base + "/api/convergence/descriptions/confirm",
        data=json.dumps({"event_id": event,
                         "description_id": "d1"}).encode("utf-8"),
        method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert body["ok"] is True
    assert cache.status()["entries"] == 1
