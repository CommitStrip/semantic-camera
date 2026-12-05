"""理解调度：同事件合并不排队（2026-11-14 改版，取代旧"节流跳过"语义）。

- 新素材并入该事件尚未开始的调用；
- 一次调用已在执行时，后续素材塌缩成该事件**唯一**一条跟进调用；
- 没有固定间隔节流：提交永不因"间隔"被丢弃。
"""

from __future__ import annotations

import json
import time
import threading

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def __init__(self, delay_s=0.0):
        self.delay_s = delay_s
        self.calls = []
        self.started = threading.Event()

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append(len(frames_bgr))
        self.started.set()
        if self.delay_s:
            time.sleep(self.delay_s)
        return {"text": "画面变化"}


def _event(db, run_id="run1", observed_at=1000.0, frame_id=None):
    """取本次观察真正**打开**的事件 id。

    observe() 在新运行到来时会返回 [closed(旧), opened(新)]；直接取 [0]
    会拿到旧事件 id（曾因此误判为身份冲突）。
    """
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id=run_id, kind="motion",
            observed_at=observed_at,
            frame_id=frame_id or ("f-%s-%s" % (run_id, observed_at))))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, [d.action for d in decisions]
        return opened[-1]


def _frame(value=0):
    return np.full((360, 640, 3), value, np.uint8)


def _worker(db, delay_s=0.0):
    return UnderstandingWorker(str(db), Provider(delay_s), model_ref="m")


def test_no_interval_throttle_submissions_all_accepted(tmp_path):
    """不存在间隔节流：密集提交一律接受，没有 throttled 丢弃。"""
    db = tmp_path / "e.db"
    first = _event(db, "run1", 1000.0)
    second = _event(db, "run2", 2000.0)
    third = _event(db, "run3", 2001.0)
    worker = _worker(db)
    try:
        assert worker.submit(first, _frame()) is True
        assert worker.submit(second, _frame()) is True
        assert worker.submit(third, _frame()) is True
        status = worker.status()
        assert status["submitted"] == 3
        assert status["dropped"] == 0
        assert "throttled" not in status
        assert not hasattr(worker, "min_interval_s")
    finally:
        worker.close()


def test_busy_call_collapses_into_one_followup(tmp_path):
    """调用执行期间的新素材塌缩成该事件唯一一条跟进调用。"""
    db = tmp_path / "e.db"
    event = _event(db, "run1", 1000.0)
    provider = Provider(delay_s=0.5)
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        assert worker.submit(event, _frame(1), frames=[_frame(1)]) is True
        assert provider.started.wait(10)
        assert worker.submit(event, _frame(2), frames=[_frame(2)]) is True
        assert worker.submit(event, _frame(3), frames=[_frame(3)]) is True
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(provider.calls) < 2:
            time.sleep(0.02)
    finally:
        worker.close()
    assert len(provider.calls) == 2, provider.calls
    assert provider.calls[1] >= 2, "跟进调用必须带上合并后的多帧"
    status = worker.status()
    assert status["merged"] >= 1


def test_close_merges_into_not_started_onset(tmp_path):
    """开始调用还没执行时闭合材料并入：一次调用同时覆盖开始与结束。"""
    db = tmp_path / "e.db"
    event = _event(db, "run1", 1000.0)
    worker = _worker(db)
    try:
        assert worker.submit(event, _frame(1), stage="onset") is True
        assert worker.submit(event, _frame(2), stage="close") is True
        worker.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and worker.status()["ok"] < 1:
            time.sleep(0.02)
    finally:
        worker.close()
    assert worker.status()["ok"] == 1
    assert worker.status()["merged_close"] == 1
    with EventStore(db) as store:
        versions = store.description_versions(event)
    assert len(versions) == 1
    payload = json.loads(versions[0]["payload"])
    assert payload["covers_close"] is True


def test_merge_is_per_event_not_per_stage(tmp_path):
    """跟进槽按事件唯一：close 排队后，同事件的新 onset 材料也并入它。"""
    db = tmp_path / "e.db"
    event = _event(db, "run1", 1000.0)
    provider = Provider(delay_s=0.5)
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        assert worker.submit(event, _frame(1), stage="onset") is True
        assert provider.started.wait(10)
        assert worker.submit(event, _frame(2), stage="close") is True
        # close 已排队（唯一跟进槽）：再来的 onset 材料必须并入它，而不是
        # 又多排一条调用。
        assert worker.submit(event, _frame(3), stage="onset") is True
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and len(provider.calls) < 2:
            time.sleep(0.02)
        time.sleep(0.3)
    finally:
        worker.close()
    assert len(provider.calls) == 2, provider.calls


def test_dense_events_all_get_descriptions(tmp_path):
    """事件风暴下没有素材被间隔节流吞掉：每件事最终都有描述。"""
    db = tmp_path / "e.db"
    events = [_event(db, "r%d" % index, 1000.0 + index)
              for index in range(4)]
    worker = _worker(db)
    worker.start()
    try:
        for event in events:
            assert worker.submit(event, _frame()) is True
        worker.wait_idle(timeout=20)
    finally:
        worker.close()
    with EventStore(db) as store:
        for event in events:
            assert store.description_versions(event), (
                "事件 %s 没有描述（被丢弃）" % event)


def test_merge_keeps_latest_frame_and_evidence(tmp_path):
    worker = _worker(tmp_path / "e.db")
    a, b = _frame(1), _frame(2)
    assert worker.submit("event", a, ["a"], 0)
    assert worker.submit("event", b, ["b"], 5, stage="close")
    item = worker._pending["event"]
    assert item["evidence_refs"] == ("a", "b")
    assert item["frames"][0] is a and item["frames"][-1] is b
    assert item["observed_at"] == 5
    assert item["merged_close"]
    worker.close()


def test_saturated_queue_keeps_one_followup_per_event(tmp_path):
    worker = _worker(tmp_path / "e.db")
    for i in range(worker.MAX_QUEUE + 3):
        assert worker.submit(str(i), _frame(i))
    assert worker.submit("18", _frame(99), ["latest"], stage="close")
    assert worker._queue.qsize() == worker.MAX_QUEUE
    assert len(worker._deferred) == 3
    assert len(worker._pending) == worker.MAX_QUEUE + 3
    assert worker._pending["18"]["evidence_refs"] == ("latest",)
    assert worker.status()["dropped"] == 0
    abandoned = worker.close()
    assert len(abandoned) == worker.MAX_QUEUE + 3
