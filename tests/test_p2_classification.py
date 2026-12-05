"""P2-5：描述分级为 observation / inference / unknown（保守归类）。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def __init__(self, text):
        self.text = text

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": self.text}


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _frame():
    return np.zeros((360, 640, 3), np.uint8)


def test_plain_fact_is_observation():
    assert UnderstandingWorker.classify_text("画面中有一名人员走过") == \
        "observation"


def test_speculation_is_inference():
    assert UnderstandingWorker.classify_text("画面中可能有人经过") == \
        "inference"
    assert UnderstandingWorker.classify_text("大概是有人拿走了物品") == \
        "inference"


def test_uncertainty_is_unknown():
    assert UnderstandingWorker.classify_text("细节不足，无法判断") == "unknown"
    assert UnderstandingWorker.classify_text("不确定是否有人员") == "unknown"
    assert UnderstandingWorker.classify_text("") == "unknown"


def test_classification_written_into_payload(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider("画面中可能有人经过"),
                                 model_ref="m")
    worker.start()
    try:
        worker.submit(event, _frame())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and worker.status()["ok"] < 1:
            time.sleep(0.01)
    finally:
        worker.close()
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
        assert payload["kind"] == "inference"
        assert payload["stage"] == "onset"


def test_stage_recorded_for_close(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider("画面中有一名人员"),
                                 model_ref="m")
    worker.start()
    try:
        worker.submit(event, _frame(), stage="close")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and worker.status()["ok"] < 1:
            time.sleep(0.01)
    finally:
        worker.close()
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
        assert payload["stage"] == "close"
