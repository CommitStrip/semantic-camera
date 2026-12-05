"""理解 worker 测试：唯一调度、只写描述版本、失败不阻断事件。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class GoodProvider:
    def __init__(self):
        self.calls = 0

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls += 1
        return {"text": "画面中出现一名人员"}


class FailingProvider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise RuntimeError("model_timeout")


class EmptyProvider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "   "}


def _seed(path):
    with EventStore(path) as store:
        projector = EventProjector(store)
        decision = projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0]
        return decision.event_id


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_worker_writes_description_version_only(tmp_path):
    db = tmp_path / "events.db"
    event_id = _seed(db)
    provider = GoodProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="test-model")
    worker.start()
    try:
        assert worker.submit(event_id, np.zeros((360, 640, 3), dtype=np.uint8),
                             observed_at=1000.0)
        assert _wait_for(lambda: worker.status()["ok"] == 1)
    finally:
        worker.close()
    with EventStore(db) as store:
        versions = store.description_versions(event_id)
        assert len(versions) == 1
        assert versions[0]["source"] == "vlm"
        assert versions[0]["model_ref"] == "test-model"
        assert versions[0]["text"] == "画面中出现一名人员"
        event = store.get_event(event_id)
        assert event["state"] == "open"      # 事件边界未被理解改动
        assert store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0] == 1


def test_worker_without_provider_drops_and_keeps_event(tmp_path):
    db = tmp_path / "events.db"
    event_id = _seed(db)
    worker = UnderstandingWorker(str(db), None)
    worker.start()
    assert worker.submit(event_id, None) is False
    status = worker.status()
    assert status["dropped"] == 1
    assert status["last_error"] == "provider_unavailable"
    with EventStore(db) as store:
        assert store.get_event(event_id)["state"] == "open"
        assert store.description_versions(event_id) == []
    worker.close()


def test_failing_provider_does_not_touch_event(tmp_path):
    db = tmp_path / "events.db"
    event_id = _seed(db)
    worker = UnderstandingWorker(str(db), FailingProvider())
    worker.start()
    try:
        worker.submit(event_id, np.zeros((360, 640, 3), dtype=np.uint8))
        assert _wait_for(lambda: worker.status()["failed"] == 1)
    finally:
        worker.close()
    with EventStore(db) as store:
        assert store.description_versions(event_id) == []
        assert store.get_event(event_id)["state"] == "open"


def test_empty_description_is_not_persisted(tmp_path):
    db = tmp_path / "events.db"
    event_id = _seed(db)
    worker = UnderstandingWorker(str(db), EmptyProvider())
    worker.start()
    try:
        worker.submit(event_id, np.zeros((360, 640, 3), dtype=np.uint8))
        assert _wait_for(lambda: worker.status()["failed"] == 1)
    finally:
        worker.close()
    with EventStore(db) as store:
        assert store.description_versions(event_id) == []
