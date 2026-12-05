"""习惯化接入理解链路：命中跳过模型，来源如实标注。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p4_habituation import (HabituationCache, motion_grid_signature,
                                 pattern_key, scene_baseline_hash)
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def __init__(self, text="画面中有一名人员"):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls += 1
        return {"text": self.text}


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _frame():
    return np.full((360, 640, 3), 90, np.uint8)


def _key_for(frame, facts=("person",)):
    return pattern_key(camera_id="cam1",
                       baseline_hash=scene_baseline_hash(frame),
                       grid_signature=motion_grid_signature([]),
                       classes=facts, model_ref="m1")


def _run(db, worker, event):
    worker.start()
    try:
        worker.submit(event, _frame(), object_facts=("person×1",))
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.01)
        time.sleep(0.1)
    finally:
        worker.close()


def test_cache_entry_without_signature_is_not_reused(tmp_path):
    """升级前的老条目没有事实指纹：**不复用**，宁可重新理解。

    原因：没有指纹就无法核对“是不是同一种情形”，复用等于赌。
    """
    db = tmp_path / "e.db"
    event = _event(db)
    frame = _frame()
    cache = HabituationCache()
    key = _key_for(frame)
    assert cache.put(key, "画面中有一名人员（已确认）", confirmed=True)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m1")
    worker.habituation = cache
    _run(db, worker, event)
    assert provider.calls == 1, "无指纹条目不应被复用"


def test_cache_hit_with_signature_skips_model(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    frame = _frame()
    cache = HabituationCache()
    key = _key_for(frame)
    from scam.experience import build_entry
    entry = build_entry(text="画面中有一名人员（已确认）", object_facts=("person×1",),
                        model_ref="m1")
    assert cache.put(key, entry["text"], confirmed=True, extra=entry)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m1")
    worker.habituation = cache
    _run(db, worker, event)
    assert provider.calls == 0, "命中缓存不得调用模型"
    with EventStore(db) as store:
        versions = store.description_versions(event)
        assert versions
        assert versions[0]["source"] == "pattern"
        payload = json.loads(versions[0]["payload"])
        assert payload["habituation_hit"] is True
    assert worker.status()["habituation_hits"] == 1


def test_cache_miss_calls_model(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    cache = HabituationCache()          # 空缓存
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m1")
    worker.habituation = cache
    _run(db, worker, event)
    assert provider.calls == 1
    with EventStore(db) as store:
        assert store.description_versions(event)[0]["source"] == "vlm"


def test_different_model_ref_misses(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    cache = HabituationCache()
    cache.put(_key_for(_frame()), "旧模型结论", confirmed=True)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m2")
    worker.habituation = cache
    _run(db, worker, event)
    assert provider.calls == 1, "模型版本不同必须重新推理"


def test_no_cache_calls_model(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m1")
    _run(db, worker, event)
    assert provider.calls == 1
