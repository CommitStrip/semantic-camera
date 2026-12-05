"""经验层：人工确认要能复用，但绝不能张冠李戴。"""

from __future__ import annotations

import pytest

from scam.experience import (build_entry, can_reuse, experience_key,
                             fact_signature, needs_review, record_reuse)


LYING = {"people_count": 1, "postures": ["躺"], "relations": "无"}
STANDING = {"people_count": 1, "postures": ["站"], "relations": "无"}


def test_fact_signature_distinguishes_postures():
    assert fact_signature(LYING) != fact_signature(STANDING)


def test_fact_signature_stable_for_same_facts():
    assert fact_signature(dict(LYING)) == fact_signature(dict(LYING))


def test_fact_signature_ignores_description_wording():
    """同一情形换个说法不该改变指纹（指纹只看结构化事实）。"""
    assert fact_signature(dict(LYING, description="甲")) == \
        fact_signature(dict(LYING, description="乙"))


def test_experience_key_requires_all_parts():
    assert experience_key(camera_id=None, baseline_hash="b", model_ref="m",
                          structured=LYING) is None
    assert experience_key(camera_id="c", baseline_hash=None, model_ref="m",
                          structured=LYING) is None
    assert experience_key(camera_id="c", baseline_hash="b", model_ref=None,
                          structured=LYING) is None


def test_experience_key_differs_by_facts():
    a = experience_key(camera_id="c", baseline_hash="b", model_ref="m",
                       structured=LYING)
    b = experience_key(camera_id="c", baseline_hash="b", model_ref="m",
                       structured=STANDING)
    assert a and b and a != b


def test_can_reuse_requires_matching_facts():
    entry = build_entry(text="已确认是休息", structured=LYING, model_ref="m")
    assert can_reuse(entry, structured=LYING) is True
    assert can_reuse(entry, structured=STANDING) is False


def test_can_reuse_rejects_entry_without_signature():
    """没有指纹的旧条目一律不复用：宁可重新理解，也不套用错结论。"""
    assert can_reuse({"text": "旧条目"}, structured=LYING) is False
    assert can_reuse(None, structured=LYING) is False


def test_build_entry_marks_source_and_time():
    entry = build_entry(text="x", structured=LYING, model_ref="m", now=123.0)
    assert entry["confirmed_by"] == "human"
    assert entry["confirmed_at"] == 123.0
    assert entry["reuse_count"] == 0
    assert entry["fact_signature"] == fact_signature(LYING)


def test_reuse_counting_and_review_threshold():
    entry = build_entry(text="x", structured=LYING, model_ref="m")
    for _ in range(19):
        record_reuse(entry)
    assert needs_review(entry, threshold=20) is False
    record_reuse(entry)
    assert needs_review(entry, threshold=20) is True


# -- 生产路径：复用要真的发生，且不同情形要被拒 ---------------------
def test_worker_reuses_confirmed_pattern_with_matching_facts(tmp_path):
    import time as _time

    import numpy as np

    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    from scam.p4_habituation import HabituationCache, motion_grid_signature, pattern_key, scene_baseline_hash
    from scam.understanding_worker import UnderstandingWorker

    db = tmp_path / "events.db"
    # 帧必须达到最小像素要求，否则理解侧直接拒收（不会产生描述）
    frame = np.zeros((360, 640, 3), np.uint8)
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
    cache = HabituationCache()
    baseline = scene_baseline_hash(frame)
    # 键必须与 Worker 侧完全一致：它用事件的对象事实推导 classes，
    # 这里给空事实对应空 classes。
    key = pattern_key(camera_id="cam1", baseline_hash=baseline,
                      grid_signature=motion_grid_signature([]),
                      classes=(), model_ref="m")
    from scam.experience import build_entry
    # 首次提交时还没有结构化事实（模型尚未看过这一帧），因此条目也用
    # “无事实”指纹：这才能验证“同场景同情形”的复用路径。
    entry = build_entry(text="已确认是休息，不是摔倒", structured=None,
                        object_facts=(), model_ref="m")
    assert cache.put(key, entry["text"], confirmed=True, extra=entry)

    calls = []

    class P:
        def understand_frames(self, prompt, frames, meta=None):
            calls.append(prompt)
            return {"text": "描述：x\n人：1人，躺卧\n关系：无\n关注：否\n"
                            "等级：提示\n类别：其他\n依据：y\n不确定：无"}

    worker = UnderstandingWorker(str(db), P(), model_ref="m")
    worker.habituation = cache
    worker.start()
    try:
        worker.submit(event_id, frame)
        deadline = _time.monotonic() + 8
        while _time.monotonic() < deadline:
            if worker.status().get("ok") or worker.status().get("failed"):
                break
            _time.sleep(0.02)
    finally:
        worker.close()
    with EventStore(str(db)) as store:
        rows = [dict(r) for r in store.description_versions(event_id)]
    assert rows, "没有产生描述"
    assert rows[0]["source"] == "pattern", "命中的确认结论没有被复用"
    assert calls == [], "命中经验时不应再调用模型"


# -- 经验记忆的可见与可撤销 -------------------------------------------
def test_list_and_delete_pattern(tmp_path):
    from scam.event_store import EventStore
    from scam.experience import build_entry
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        entry = build_entry(text="已确认是休息", object_facts=("person×1",),
                            model_ref="m")
        store.upsert_pattern("k1", entry["text"], model_ref="m",
                             fact_signature=entry["fact_signature"],
                             camera_id="cam1")
        listed = store.list_patterns(camera_id="cam1")
        assert len(listed) == 1
        assert listed[0]["fact_signature"] == entry["fact_signature"]
        assert store.delete_pattern("k1") is True
        assert store.delete_pattern("k1") is False
        assert store.list_patterns() == []


def test_signature_survives_restart(tmp_path):
    """重启后指纹必须还在：否则经验会整体失效（或更糟，被错误复用）。"""
    from scam.event_store import EventStore
    from scam.experience import build_entry
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        entry = build_entry(text="x", object_facts=("person×1",), model_ref="m")
        store.upsert_pattern("k1", "x", model_ref="m",
                             fact_signature=entry["fact_signature"])
    with EventStore(str(db)) as store:
        row = store.get_pattern("k1", touch=False)
        assert row["fact_signature"] == entry["fact_signature"]


def test_http_experience_list_and_revoke(tmp_path):
    import json as _json
    import threading
    import urllib.request
    from scam.event_store import EventStore
    from scam.experience import build_entry
    from scam.server import WorkbenchServer, WorkbenchState
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        entry = build_entry(text="已确认是休息", object_facts=("person×1",),
                            model_ref="m")
        store.upsert_pattern("k1", entry["text"], model_ref="m",
                             fact_signature=entry["fact_signature"])
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]
    try:
        with urllib.request.urlopen(base + "/api/experience", timeout=15) as r:
            payload = _json.loads(r.read())
        assert payload["count"] == 1
        body = _json.dumps({"pattern_key": "k1"}).encode()
        request = urllib.request.Request(base + "/api/experience", data=body,
                                        method="POST",
                                        headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as r:
            assert _json.loads(r.read())["ok"] is True
        with urllib.request.urlopen(base + "/api/experience", timeout=15) as r:
            assert _json.loads(r.read())["count"] == 0
    finally:
        server.shutdown()
        server.server_close()


# -- 来源事件：回答“这条经验是从哪件事学会的” -------------------------
def test_source_event_id_round_trip(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        store.upsert_pattern("k1", "已确认是休息", model_ref="m",
                             fact_signature="sig1", camera_id="cam1",
                             source_event_id="ev-123")
        row = store.get_pattern("k1", touch=False)
        assert row["source_event_id"] == "ev-123"
        listed = store.list_patterns()
        assert listed[0]["source_event_id"] == "ev-123"


def test_http_experience_exposes_source_event(tmp_path):
    import json as _json
    import threading
    import urllib.request
    from scam.event_store import EventStore
    from scam.server import WorkbenchServer, WorkbenchState
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        store.upsert_pattern("k1", "已确认是休息", model_ref="m",
                             fact_signature="sig1", camera_id="cam1",
                             source_event_id="ev-123")
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(
                "http://%s:%d/api/experience" % server.server_address[:2],
                timeout=15) as response:
            payload = _json.loads(response.read())
        assert payload["entries"][0]["source_event_id"] == "ev-123"
    finally:
        server.shutdown()
        server.server_close()

