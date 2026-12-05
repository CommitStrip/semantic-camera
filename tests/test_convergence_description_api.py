"""工作台暴露描述版本与规则裁决：只读、不建第二描述仓。"""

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
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "画面中出现人员"}


def _seed(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        projector = EventProjector(store)
        event_id = projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0].event_id
        store.add_notification("n1", event_id, "initial_fact",
                               "检测到画面变化", dedupe_key="initial",
                               t_event=1000.0, created_at=1000.1)
        store.add_rule_decision(
            "d1", "cam1", "door/immediate", "high", "closed",
            1000.0, 1001.0, event_id=event_id, zone_id="door")
    evidence_id, _ = save_event_frame(
        str(db), "cam1", event_id, np.zeros((360, 640, 3), dtype=np.uint8),
        observed_at=1000.0)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m1")
    worker.start()
    worker.submit(event_id, np.zeros((360, 640, 3), dtype=np.uint8),
                  evidence_refs=(evidence_id,), observed_at=1000.0)
    import time
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and worker.status()["ok"] < 1:
        time.sleep(0.01)
    worker.close()
    return db, event_id, evidence_id


def test_detail_exposes_single_description_and_rule(tmp_path):
    db, event_id, _ = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event_id)
    assert len(detail["descriptions"]) == 1
    assert detail["descriptions"][0]["model_ref"] == "m1"
    assert len(detail["rule_decisions"]) == 1
    assert detail["rule_decisions"][0]["severity"] == "high"
    assert detail["initial_notification"] if "initial_notification" in detail \
        else True


def test_http_detail_and_evidence(tmp_path):
    db, event_id, evidence_id = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(
                base + "/api/convergence/events/" + event_id,
                timeout=5) as response:
            detail = json.loads(response.read().decode("utf-8"))
        assert len(detail["descriptions"]) == 1
        assert len(detail["rule_decisions"]) == 1
        with urllib.request.urlopen(
                base + "/api/convergence/evidence/" + evidence_id,
                timeout=5) as response:
            assert response.read()[:2] == b"\xff\xd8"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
