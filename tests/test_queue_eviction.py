"""队列满时按价值淘汰：有对象的高价值任务不该被空白任务挤掉。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class _SlowProvider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        time.sleep(0.5)
        return {"text": "画面中有一名人员"}


def _event(db, index=0):
    """每次用不同相机建立独立事件：同一相机的连续观察会并入同一事件。"""
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam%d" % index, run_id="r%d" % index,
            kind="motion", observed_at=1000.0 + index * 10,
            frame_id="f%d" % index))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_item_value_prefers_objects_and_frames():
    """有对象事实、帧更多的任务价值更高。"""
    low = {"object_facts": (), "frames": [1], "frame": 1}
    high = {"object_facts": ("person",), "frames": [1, 2, 3], "frame": 1}
    assert UnderstandingWorker._item_value(high) > \
        UnderstandingWorker._item_value(low)


def test_item_value_handles_empty():
    assert UnderstandingWorker._item_value(None) == 0
    assert UnderstandingWorker._item_value({}) == 0


def test_queue_full_retains_new_material_per_event(tmp_path):
    """就绪队列满时保留每事件唯一的合并待办槽，不丢素材。"""
    db = tmp_path / "e.db"
    worker = UnderstandingWorker(str(db), _SlowProvider(), model_ref="m")
    # 不启动线程，队列会一直积压。
    frame = np.full((360, 640, 3), 90, np.uint8)
    accepted = 0
    for index in range(UnderstandingWorker.MAX_QUEUE + 3):
        event = _event(db, index)
        if worker.submit(event, frame, frames=[frame],
                         object_facts=("person",)):
            accepted += 1
    assert accepted == UnderstandingWorker.MAX_QUEUE + 3, accepted
    status = worker.status()
    assert status["dropped"] == 0
    assert status["queued"] == UnderstandingWorker.MAX_QUEUE
    assert status["deferred"] == 3
    worker.start()
    try:
        assert worker.wait_idle(timeout=30)
        assert worker.status()["ok"] == accepted
        assert worker.status()["deferred"] == 0
    finally:
        worker.close()



def test_priority_queue_orders_by_value():
    """严格优先队列：价值高的先出队，同价值按提交顺序。"""
    from scam.understanding_worker import _ValueQueue

    q = _ValueQueue(maxsize=4)
    q.put(10, "low")
    q.put(100, "high")
    q.put(50, "mid")
    assert q.get(timeout=0.1) == "high"
    assert q.get(timeout=0.1) == "mid"
    assert q.get(timeout=0.1) == "low"


def test_priority_queue_evicts_lowest_when_full():
    """满了且新条目价值更高时，挤掉最低价值者并返回它。"""
    from scam.understanding_worker import _ValueQueue

    q = _ValueQueue(maxsize=2)
    q.put(10, "low")
    q.put(20, "mid")
    accepted, evicted = q.put(100, "high")
    assert accepted is True
    assert evicted == "low"
    assert q.qsize() == 2


def test_priority_queue_rejects_when_not_better():
    """新条目价值不更高时拒绝入队，不挤占任何在队任务。"""
    from scam.understanding_worker import _ValueQueue

    q = _ValueQueue(maxsize=2)
    q.put(50, "a")
    q.put(40, "b")
    accepted, evicted = q.put(10, "weaker")
    assert accepted is False
    assert evicted is None
    assert q.qsize() == 2


def test_priority_queue_same_value_is_fifo():
    """同价值时先提交的先出队。"""
    from scam.understanding_worker import _ValueQueue

    q = _ValueQueue(maxsize=4)
    q.put(10, "first")
    q.put(10, "second")
    assert q.get(timeout=0.1) == "first"
    assert q.get(timeout=0.1) == "second"
