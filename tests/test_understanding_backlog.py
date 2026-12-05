"""理解补漏：队列满丢掉的任务必须能补回来（滞后可以，遗漏不行）。

背景：为确保相机线程不被阻塞，队列满时任务会被丢弃。丢弃的代价是该事件
**永远没有描述**——对"用监控比对找人"的场景，这就是信息遗漏。
这里验证空闲时能凭已落库的证据帧把描述补回来。
"""

from __future__ import annotations

import time

import numpy as np
import pytest

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


class Provider:
    def __init__(self):
        self.calls = 0

    def understand_frames(self, prompt, frames, meta=None):
        self.calls += 1
        return {"text": "一名穿深色上衣的人站在门旁"}


def _seed(tmp_path, *, with_frame=True):
    db = tmp_path / "events.db"
    frame = np.zeros((360, 640, 3), np.uint8)
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
    if with_frame:
        save_event_frame(str(db), "cam1", event_id, frame, observed_at=1000.0)
    return db, event_id


def _descriptions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def test_event_without_description_is_recovered(tmp_path):
    """没有描述、但有证据帧的事件，空闲时应被补上描述。"""
    from scam.understanding_worker import UnderstandingWorker

    db, event_id = _seed(tmp_path)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.retry_interval_s = 0.0        # 测试里立即补
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if _descriptions(db, event_id):
                break
            time.sleep(0.05)
    finally:
        worker.close()
    rows = _descriptions(db, event_id)
    assert rows, "事件仍然没有描述：这正是要修的遗漏"
    assert provider.calls >= 1
    # 补出来的描述必须标明来自补漏，不能冒充正常流程。
    import json
    payload = json.loads(rows[0]["payload"] or "{}")
    assert payload.get("stage") == "backlog"


def test_recovered_event_marked_in_stats(tmp_path):
    from scam.understanding_worker import UnderstandingWorker

    db, event_id = _seed(tmp_path)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if _descriptions(db, event_id):
                break
            time.sleep(0.05)
    finally:
        worker.close()
    assert worker.status().get("recovered", 0) >= 1


def test_no_retry_without_stored_frame(tmp_path):
    """没有帧证据就补不了，不能假装补过。"""
    from scam.understanding_worker import UnderstandingWorker

    db, event_id = _seed(tmp_path, with_frame=False)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        time.sleep(1.0)
    finally:
        worker.close()
    assert _descriptions(db, event_id) == []
    assert provider.calls == 0


def test_retry_gives_up_after_max_attempts(tmp_path):
    """坏事件不能永久占用模型：尝试次数用完就停。"""
    from scam.understanding_worker import UnderstandingWorker

    db, event_id = _seed(tmp_path)
    with EventStore(str(db)) as store:
        for index in range(3):
            store.record_understanding_attempt(
                "att:%d" % index, event_id, "failed", detail="boom")
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.retry_interval_s = 0.0
    worker.retry_max_attempts = 3
    worker.start()
    try:
        time.sleep(1.0)
    finally:
        worker.close()
    assert provider.calls == 0, "尝试次数已满仍然重试"
    assert _descriptions(db, event_id) == []
