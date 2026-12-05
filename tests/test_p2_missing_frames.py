"""P2 验收：前帧缺失必须显式标注，不得静默只送 1 帧。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "画面中有一名人员"}


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _run(db, event, **submit_kwargs):
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.start()
    try:
        worker.submit(event, np.full((360, 640, 3), 90, np.uint8),
                      **submit_kwargs)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.02)
        time.sleep(0.2)
    finally:
        worker.close()


def _payload(db, event):
    with EventStore(db) as store:
        rows = store.description_versions(event)
        return json.loads(rows[0]["payload"])


def test_missing_pre_frame_recorded(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    _run(db, event, frames=[np.full((360, 640, 3), 90, np.uint8)],
         missing_frames=("pre_frame",))
    payload = _payload(db, event)
    assert payload["missing_frames"] == ["pre_frame"]


def test_no_missing_frames_empty_list(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    _run(db, event, frames=[np.full((360, 640, 3), 90, np.uint8)])
    payload = _payload(db, event)
    assert payload["missing_frames"] == []


def test_multi_frame_count_recorded(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    frames = [np.full((360, 640, 3), value, np.uint8) for value in (90, 120)]
    _run(db, event, frames=frames)
    payload = _payload(db, event)
    assert payload["frame_count"] == 2
