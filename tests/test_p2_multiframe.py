"""P2：三帧理解、同事件单飞合并、对象事实注入、缺帧不伪造。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class RecordingProvider:
    def __init__(self, delay_s=0.0, text="画面中有人走动"):
        self.delay_s = delay_s
        self.text = text
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append({"prompt": prompt,
                           "frames": len(frames_bgr),
                           "shapes": [getattr(f, "shape", None)
                                      for f in frames_bgr]})
        if self.delay_s:
            time.sleep(self.delay_s)
        return {"text": self.text}


def _event(db, run="r1", ts=1000.0):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id=run, kind="motion",
            observed_at=ts, frame_id="f-%s-%s" % (run, ts)))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _frame(value=0):
    return np.full((360, 640, 3), value, dtype=np.uint8)


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_multi_frame_is_passed_to_provider(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        frames = [_frame(1), _frame(2), _frame(3)]
        assert worker.submit(event, frames[1], frames=frames) is True
        assert _wait(lambda: worker.status()["ok"] >= 1)
        assert provider.calls[-1]["frames"] == 3
    finally:
        worker.close()
    with EventStore(db) as store:
        version = store.description_versions(event)[-1]
        payload = __import__("json").loads(version["payload"])
        assert payload["frame_count"] == 3


def test_object_facts_injected_into_prompt(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        worker.submit(event, _frame(), object_facts=("person×1", "cup×1"))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        prompt = provider.calls[-1]["prompt"]
        assert "person×1" in prompt and "cup×1" in prompt
    finally:
        worker.close()


def test_single_flight_merges_queued_frames(tmp_path):
    """同一事件在模型忙碌期间再次提交，必须合并而不是排队两次。"""
    db = tmp_path / "e.db"
    event = _event(db)
    provider = RecordingProvider(delay_s=0.6)
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        assert worker.submit(event, _frame(1), frames=[_frame(1)]) is True
        time.sleep(0.15)                    # 让第一个进入执行
        assert worker.submit(event, _frame(2), frames=[_frame(2)]) is True
        assert worker.submit(event, _frame(3), frames=[_frame(3)]) is True
        assert _wait(lambda: worker.status()["ok"] >= 2, timeout=15)
        assert worker.status()["merged"] >= 1
        # 第二次调用应带上合并后的多帧，而不是单帧。
        assert provider.calls[-1]["frames"] >= 2
    finally:
        worker.close()


def test_missing_frames_rejected_without_fabrication(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        worker.submit(event, None)
        assert _wait(lambda: worker.status()["failed"] >= 1)
        assert provider.calls == []          # 没有帧就绝不调用模型
    finally:
        worker.close()
    with EventStore(db) as store:
        assert store.description_versions(event) == []


def test_merge_frames_keeps_head_and_tail():
    merged = UnderstandingWorker._merge_frames(
        [_frame(1), _frame(2)], [_frame(3), _frame(4), _frame(5)])
    assert len(merged) == 3
    assert int(merged[0].mean()) == 1        # 保留最早帧
    assert int(merged[-1].mean()) == 5       # 保留最新帧
