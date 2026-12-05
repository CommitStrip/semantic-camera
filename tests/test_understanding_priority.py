"""基线接进队列排序：只影响顺序，不减少任何被理解的机会。"""

from __future__ import annotations

import time

import numpy as np
import pytest

from scam.attention_baseline import (attention_for, priority_for)
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames, meta=None):
        return {"text": "一名穿白色上衣的人走过门口"}


def _event(db, *, when, run="r1", camera="cam1"):
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=when, frame_id="f-%s" % run))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


# -- 分数映射 ---------------------------------------------------------
def test_priority_mapping():
    assert priority_for("unusual") > 0
    assert priority_for("quiet") < 0
    assert priority_for("normal") == 0
    assert priority_for("unknown") == 0
    assert priority_for("garbage") == 0


def test_attention_zero_without_history(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    score, detail = attention_for(str(db))
    assert score == 0
    assert detail["level"] == "unknown"


def test_attention_zero_when_db_missing(tmp_path):
    score, detail = attention_for(str(tmp_path / "nope.db"))
    assert score == 0


def test_attention_uses_cache(tmp_path, monkeypatch):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    calls = {"n": 0}
    real_profile = attention_for.__globals__["profile"]

    def counting_profile(*args, **kwargs):
        calls["n"] += 1
        return real_profile(*args, **kwargs)

    monkeypatch.setitem(attention_for.__globals__, "profile", counting_profile)
    cache = {}
    attention_for(str(db), cache=cache)
    attention_for(str(db), cache=cache)
    assert calls["n"] == 1        # 第二次命中缓存
    assert cache["profile"] is not None


# -- 队列排序 ---------------------------------------------------------
def test_higher_priority_dequeued_first(tmp_path):
    db = tmp_path / "events.db"
    now = time.time()
    low = _event(db, when=now - 100, run="low")
    high = _event(db, when=now - 50, run="high")
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    frame = np.zeros((360, 640, 3), np.uint8)
    assert worker.submit(low, frame, priority=-20)
    assert worker.submit(high, frame, priority=60)
    first = worker._queue.get(timeout=2)
    assert first is not None
    assert first["event_id"] == high, "高优先级没有被先取出"
    second = worker._queue.get(timeout=2)
    assert second["event_id"] == low


def test_priority_merges_to_max(tmp_path):
    db = tmp_path / "events.db"
    now = time.time()
    event_id = _event(db, when=now - 10)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    frame = np.zeros((360, 640, 3), np.uint8)
    assert worker.submit(event_id, frame, priority=-20)
    assert worker.submit(event_id, frame, priority=60)
    item = worker._queue.get(timeout=2)
    assert item["priority"] == 60


def test_value_function_includes_priority():
    base = {"frames": [1], "object_facts": ()}
    plain = UnderstandingWorker._item_value(dict(base))
    boosted = UnderstandingWorker._item_value(dict(base, priority=60))
    penalised = UnderstandingWorker._item_value(dict(base, priority=-20))
    assert boosted == plain + 60
    assert penalised == plain - 20


def test_runtime_passes_priority_to_submit(tmp_path):
    """生产路径必须真的把优先级传下去，而不是只在测试里存在。"""
    from scam.win11_convergence import build_runtime

    db = tmp_path / "events.db"
    captured = []
    video = "C:/Users/Mr.X/AppData/Local/Temp/scam-ucfev-w99dhnh9/abuse_up.mp4"
    import os
    if not os.path.isfile(video):
        pytest.skip("测试视频不可用")
    cam = {"id": "cam", "enabled": True, "source": video,
           "source_kind": "file", "detector": {"engine": "none"}, "zones": []}
    venue = {"version": "0.3", "cameras": [cam], "l3": {"enabled": False}}
    runtime = build_runtime(venue, [cam], event_db=str(db), quiesce_s=1.0)
    real_submit = runtime.understanding.submit

    def spy(event_id, frame, *args, **kwargs):
        captured.append(kwargs.get("priority"))
        return real_submit(event_id, frame, *args, **kwargs)

    runtime.understanding.submit = spy
    runtime.start()
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and not captured:
            time.sleep(0.2)
    finally:
        runtime.stop()
    assert captured, "生产路径没有提交任何理解任务"
    assert all(isinstance(value, int) for value in captured)
