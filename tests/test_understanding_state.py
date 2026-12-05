"""理解状态可见：没有描述时必须能解释原因，不能沉默。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "画面变化"}


class Failing:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise RuntimeError("model_timeout")


def _event(db, run="r1", ts=1000.0):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id=run, kind="motion", observed_at=ts,
            frame_id="f-%s-%s" % (run, ts)))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_success_records_described(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.start()
    try:
        worker.submit(event, np.zeros((360, 640, 3), np.uint8))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and worker.status()["ok"] < 1:
            time.sleep(0.01)
    finally:
        worker.close()
    with EventStore(db) as store:
        state = store.understanding_state(event)
        assert state["state"] == "described"
        assert state["descriptions"] == 1


def test_provider_unavailable_is_explained(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), None)
    worker.start()
    worker.submit(event, None)
    worker.close()
    with EventStore(db) as store:
        state = store.understanding_state(event)
        assert state["state"] == "not_described"
        assert state["reason"] == "provider_unavailable"


def test_failure_is_explained(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Failing(), model_ref="m")
    worker.start()
    try:
        worker.submit(event, np.zeros((360, 640, 3), np.uint8))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and worker.status()["failed"] < 1:
            time.sleep(0.01)
    finally:
        worker.close()
    with EventStore(db) as store:
        state = store.understanding_state(event)
        assert state["state"] == "not_described"
        assert state["reason"] == "failed"
        assert store.get_event(event)["state"] == "open"   # 事件不受影响


def test_dense_submissions_are_never_throttled(tmp_path):
    """合并不排队（2026-11-14）：密集提交不产生 throttled 记录，事件照常理解。"""
    db = tmp_path / "e.db"
    first = _event(db, "r1", 1000.0)
    second = _event(db, "r2", 2000.0)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.start()
    try:
        assert worker.submit(first, np.zeros((360, 640, 3), np.uint8)) is True
        assert worker.submit(second, np.zeros((360, 640, 3), np.uint8)) is True
        worker.wait_idle(timeout=10)
    finally:
        worker.close()
    with EventStore(db) as store:
        for event in (first, second):
            assert store.description_versions(event), (
                "事件 %s 被间隔节流吞掉" % event)
    assert worker.status()["dropped"] == 0


def test_never_requested_is_distinct(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        state = store.understanding_state(event)
        assert state["state"] == "not_requested"
        assert state["reason"] is None
