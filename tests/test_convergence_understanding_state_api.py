"""工作台理解状态：列表与详情都要能解释“为什么没有描述”。"""

from __future__ import annotations

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "画面出现变化"}


def _two_events(db):
    with EventStore(db) as store:
        projector = EventProjector(store)
        first = projector.observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        second = projector.observe(Observation.build(
            camera_id="cam1", run_id="r2", kind="motion",
            observed_at=2000.0, frame_id="f2"))
        return ([d.event_id for d in first if d.action == "opened"][-1],
                [d.event_id for d in second if d.action == "opened"][-1])


def test_list_distinguishes_described_and_not_requested(tmp_path):
    db = tmp_path / "e.db"
    described, untouched = _two_events(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.start()
    worker.submit(described, np.zeros((360, 640, 3), np.uint8))
    import time
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and worker.status()["ok"] < 1:
        time.sleep(0.01)
    worker.close()

    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    payload = state.convergence_events(limit=10)
    by_id = {row["event_id"]: row for row in payload["events"]}
    assert by_id[described]["understanding"] == "described"
    assert by_id[untouched]["understanding"] == "not_requested"


def test_detail_explains_failure_reason(tmp_path):
    db = tmp_path / "e.db"
    event, _ = _two_events(db)
    with EventStore(db) as store:
        store.record_understanding_attempt(
            "att1", event, "failed", detail="model_timeout", model_ref="m")
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["understanding"]["state"] == "not_described"
    assert detail["understanding"]["reason"] == "failed"
    assert detail["understanding"]["detail"] == "model_timeout"
    assert len(detail["understanding_attempts"]) == 1


def test_detail_described_state(tmp_path):
    db = tmp_path / "e.db"
    event, _ = _two_events(db)
    with EventStore(db) as store:
        store.add_description("d1", event, 1, "vlm", "有变化", "low",
                              t_created=1001.0)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["understanding"]["state"] == "described"
    assert detail["understanding"]["descriptions"] == 1
