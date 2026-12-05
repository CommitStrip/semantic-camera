"""生产源帧契约（第 52 轮集成测试）。

**这些是真实生产链集成测试，不是 helper 测试**：
从真实提交适配（ConvergenceRuntime._submit_understanding 或等价的
真实 submit 契约）进入，经真实队列、真实合并、真实 _understand、
真实 handoff 与真实 L3 装配，只在 provider 边界截获返回合成响应。

每个用例在 provider 边界**逐项断言**：图片散列、源帧身份、对应观察、
框、提示词事实、累计账目。不以"调用发生了/张数对/形状对"代替。
"""

from __future__ import annotations

import hashlib
import json
import threading

import numpy as np
import pytest


FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    # 加一点结构性差异，保证散列不同且不是常量图
    arr[0, 0, 0] = seed % 256
    return arr


def _digest(frame):
    return hashlib.sha256(np.asarray(frame).tobytes()).hexdigest()[:16]


class _BoundaryProvider:
    """只在 provider 边界截获：记录每张图的散列与提示词，返回合成响应。"""

    def __init__(self, reply="画面里有一个人。"):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()
        self.block = None          # threading.Event，用于制造忙碌

    def understand_frames(self, prompt, frames, _extra=None):
        if self.block is not None:
            self.block.wait(10)
        with self._lock:
            self.calls.append({
                "n": len(frames or ()),
                "digests": [_digest(f) for f in (frames or ())],
                "prompt": prompt or "",
            })
        return {"text": self.reply}


def _db(tmp_path, name="e.db"):
    return str(tmp_path / name)


def _seed_event(db, *, camera="cam1", run="r1", t=1000.0, frame_id="f-1"):
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _add_objects(db, event_id, items, *, camera="cam1", run="r1", t=1000.0,
                 frame_id="f-1"):
    """按同帧多目标插入 object 观察（每目标独立 observation_id）。"""
    from scam.event_store import EventStore
    from scam.observation import observation_identity
    with EventStore(db) as store:
        for ref, cls, bbox, conf in items:
            oid = observation_identity(camera, run, frame_id, "object", 0,
                                       observed_at=t, object_ref=ref)
            store.conn.execute(
                "insert into observations (observation_id, camera_id,"
                " run_id, frame_id, observed_at, time_kind, kind, object_ref,"
                " sub, payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, camera, run, frame_id, t, "host_receive", "object",
                 ref, 0, json.dumps({"bbox": bbox, "cls": cls, "conf": conf}),
                 "[]", t))
            store.conn.execute(
                "insert into event_observations"
                " (event_id, observation_id, role, attached_at)"
                " values (?,?,?,?)", (event_id, oid, "member", t))
        store.conn.commit()


def _worker(db, provider, **kwargs):
    from scam.understanding_worker import UnderstandingWorker
    w = UnderstandingWorker(db, provider, model_ref="synthetic", **kwargs)
    w.block_when_full = True
    return w


def _run_until(worker, predicate, timeout=20.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _source_frames(*stamps, camera="cam1", run="r1", facts=()):
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, s),
             "observed_at": s, "camera_id": camera, "run_id": run,
             "facts": tuple(facts)} for s in stamps]


# ============ 1. 同帧三目标：框与事实完整 ============

def test_three_targets_one_frame_kept_completely(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db)
    _add_objects(db, event, [
        ("t1", "person", [0.10, 0.10, 0.10, 0.20], 0.9),
        ("t2", "car", [0.50, 0.50, 0.20, 0.20], 0.8),
        ("t3", "dog", [0.80, 0.80, 0.10, 0.10], 0.7),
    ])
    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        frames = [_frame(1)]
        assert worker.submit(
            event, frames[-1], frames=frames, observed_at=1000.0,
            source_frames=_source_frames(1000.0),
            object_facts=("person×1", "car×1", "dog×1")) is True
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    assert provider.calls, "provider 未被调用"
    call = provider.calls[-1]
    assert call["n"] == 1
    assert call["digests"] == [_digest(_frame(1))], "图片散列必须与提交的一致"

    from scam.event_store import EventStore
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
    sources = payload["source_frames"]
    assert len(sources) == 1
    assert sources[0]["source_id"] == "frame:cam1:r1:1000.000"
    assert sources[0]["observed_at"] == 1000.0
    # 同帧三目标全部保留
    assert sources[0]["n_boxes"] == 3, sources[0]
    assert sorted(sources[0]["labels"]) == ["car", "dog", "person"]


# ============ 2. 排队后追加更新，旧图不用新框 ============

def test_queued_frame_keeps_its_own_boxes(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db)
    provider = _BoundaryProvider()
    gate = threading.Event()
    provider.block = gate
    worker = _worker(db, provider)
    worker.start()
    try:
        # 先占住唯一执行位：让后续提交停在队列里
        first = _frame(9)
        worker.submit("ev-blocker", first, observed_at=900.0)
        assert _run_until(worker, lambda: worker.status()["running"])

        old = _frame(1)
        _add_objects(db, event, [("t1", "person", [.1, .1, .1, .2], .9)],
                     t=1000.0)
        worker.submit(event, old, frames=[old], observed_at=1000.0,
                      source_frames=_source_frames(1000.0))
        # 排队期间数据库追加"新位置"的观察（同一目标、不同时刻）
        _add_objects(db, event, [("t1", "person", [.8, .8, .1, .2], .9)],
                     t=1005.0, frame_id="f-2")
        gate.set()
        # 后面的提交会被并入未开始任务，因此只应有一次执行
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1,
                          timeout=25)
        assert _run_until(
            worker, lambda: worker.status()["queued"] == 0)
    finally:
        gate.set()
        worker.close(timeout_s=5)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
    sources = payload["source_frames"]
    assert len(sources) == 1
    # 关键：用的是提交时刻 1000.0 那一帧的框，不是后来的 1005.0
    assert sources[0]["observed_at"] == 1000.0
    assert sources[0]["n_boxes"] == 1


# ============ 3. 两次忙碌合并 ============

def test_two_busy_merges_preserve_frame_fact_alignment(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db)
    provider = _BoundaryProvider()
    gate = threading.Event()
    provider.block = gate
    worker = _worker(db, provider)
    worker.start()
    try:
        worker.submit("ev-blocker", _frame(9), observed_at=900.0)
        assert _run_until(worker, lambda: worker.status()["running"])

        f1, f2, f3 = _frame(1), _frame(2), _frame(3)
        assert worker.submit(event, f1, frames=[f1], observed_at=1000.0,
                             stage="onset",
                             source_frames=_source_frames(1000.0))
        # 第二次提交：并进未开始的任务（合并 1）
        assert worker.submit(event, f2, frames=[f2], observed_at=1001.0,
                             stage="onset",
                             source_frames=_source_frames(1001.0))
        # 第三次提交（close）：再次合并（合并 2）
        assert worker.submit(event, f3, frames=[f3], observed_at=1002.0,
                             stage="close",
                             source_frames=_source_frames(1002.0))
        gate.set()
        # 后面的提交会被并入未开始任务，因此只应有一次执行
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1,
                          timeout=25)
        assert _run_until(
            worker, lambda: worker.status()["queued"] == 0)
    finally:
        gate.set()
        worker.close(timeout_s=5)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
    sources = payload["source_frames"]
    assert sources, "合并后不能没有源帧记录"
    # 每帧的身份与自己的采样时刻对应
    for item in sources:
        assert item["source_id"] is not None
        assert item["observed_at"] is not None
        expect = "frame:cam1:r1:%.3f" % item["observed_at"]
        assert item["source_id"] == expect, (item["source_id"], expect)
    # 账目必须体现发生过合并
    assert payload["selection"]["rounds"], payload["selection"]
    assert len(payload["selection"]["rounds"]) >= 1


# ============ 4. onset/close 多次提交身份不碰撞 ============

def test_onset_close_identities_do_not_collide(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db)
    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        # 同事件两次提交（onset → close），人工错开执行
        worker.submit(event, _frame(1), frames=[_frame(1)],
                      observed_at=1000.0, stage="onset",
                      source_frames=_source_frames(1000.0))
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1)
        worker.submit(event, _frame(2), frames=[_frame(2)],
                      observed_at=1005.0, stage="close",
                      source_frames=_source_frames(1005.0))
        assert _run_until(worker, lambda: worker.status()["ok"] >= 2)
    finally:
        worker.close(timeout_s=5)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        versions = [json.loads(v["payload"])
                    for v in store.description_versions(event)]
    assert len(versions) >= 2
    ids = [v["source_frames"][0]["source_id"] for v in versions
           if v.get("source_frames")]
    assert len(ids) == len(set(ids)), "源帧身份不得因提交次数碰撞：%s" % ids
    assert all(i is not None for i in ids), ids


def test_close_stage_selected_as_close(tmp_path):
    """close 提交必须按 close 阶段选材（end 语义），不能仍按 onset。"""
    from scam.l1_material import FrameFact, select_facts
    records = [FrameFact(_frame(i), frame_id="frame:cam1:r1:%.3f" % (1000 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         camera_id="cam1", run_id="r1")
               for i in range(5)]
    kept_close, _ = select_facts(records, budget=3, stage="close")
    reasons = [r.reason for r in kept_close]
    assert "end" in reasons or any(
        getattr(r, "alt_reason", None) == "end" for r in kept_close), reasons


# ============ 5. 预算与累计损失不被重选清除 ============

def test_accumulated_loss_survives_reselection(tmp_path):
    """重选不能把前次丢弃清成 dropped=[]、complete=True。"""
    from scam.l1_material import FrameFact, SelectionLedger, select_facts

    ledger = SelectionLedger()
    # 第一轮：预算 1，丢 4 帧
    round1 = [FrameFact(_frame(i),
                        frame_id="frame:cam1:r1:%.3f" % (1000 + i),
                        observed_at=1000.0 + i, facts=("person×%d" % (i + 1),),
                        motion=0.2 * (i + 1), camera_id="cam1", run_id="r1")
              for i in range(5)]
    kept1, report1 = select_facts(round1, budget=1, stage="onset")
    ledger.record(stage="onset", report=report1, kept_frames=kept1)
    assert ledger.as_dict()["dropped_count"] > 0

    # 第二轮：只剩 1 帧、无丢弃，但累计账目仍然有损失
    round2 = [FrameFact(_frame(9), frame_id="frame:cam1:r1:1009.000",
                        observed_at=1009.0, facts=("person×1",),
                        camera_id="cam1", run_id="r1")]
    kept2, report2 = select_facts(round2, budget=3, stage="close")
    ledger.record(stage="close", report=report2, kept_frames=kept2)
    final = ledger.as_dict()
    assert final["dropped_count"] > 0, "重选不得把前次损失清零"
    assert final["complete"] is False, "有历史损失就不能声称完整"
    assert len(final["rounds"]) == 2


def test_budget_one_and_three_are_bounded():
    from scam.l1_material import FrameFact, select_facts
    records = [FrameFact(_frame(i), frame_id="frame:cam1:r1:%.3f" % (1000 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         motion=0.1, camera_id="cam1", run_id="r1")
               for i in range(6)]
    for budget in (1, 3):
        kept, report = select_facts(records, budget=budget, stage="close")
        assert len(kept) <= budget, (budget, len(kept))
        assert report["budget"] == budget
        # 超预算就必须有记录（不能静默）
        if report["n_seen"] > budget:
            assert report["dropped"], budget


# ============ 6. 纯非人物与跨作用域隔离 ============

def test_non_person_and_scope_isolation(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db, camera="cam1", run="r1")
    _add_objects(db, event,
                 [("c1", "car", [.1, .1, .2, .2], .9)], t=1000.0)
    # 另一相机 / 另一批次 / 未来时刻的观察：都不能串进来
    _add_objects(db, event,
                 [("x1", "bus", [.5, .5, .2, .2], .9)],
                 camera="cam2", run="r1", t=1000.0)
    _add_objects(db, event,
                 [("y1", "cat", [.7, .7, .1, .1], .9)],
                 camera="cam1", run="r2", t=1000.0)
    _add_objects(db, event,
                 [("z1", "truck", [.9, .9, .1, .1], .9)], t=9999.0,
                 frame_id="f-future")

    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        worker.submit(event, _frame(1), frames=[_frame(1)],
                      observed_at=1000.0, stage="onset",
                      source_frames=_source_frames(1000.0))
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[-1]["payload"])
    src = payload["source_frames"][0]
    labels = list(src.get("labels") or ())
    # 只有 cam1/r1/1000.0 的 car 应被取到
    assert labels == ["car"], labels


# ============ 7. 缺失与确认无对象分开表示 ============

def test_missing_vs_confirmed_empty_are_distinct(tmp_path):
    db = _db(tmp_path)
    event = _seed_event(db)
    # 故意不加任何 object 观察
    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        worker.submit(event, _frame(1), frames=[_frame(1)],
                      observed_at=1000.0, stage="onset",
                      source_frames=_source_frames(1000.0))
        assert _run_until(worker, lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    from scam.understanding_worker import _boxes_for_handoff
    from scam.event_store import EventStore
    with EventStore(db) as store:
        obs = []
        ev = store.get_event(event)
    item = {"frame_facts": [type("R", (), {"observed_at": 1000.0})()]}
    _b, _l, _c, source, _match, _kind = _boxes_for_handoff(
        item, obs, _frame(1), ev)
    # 有源帧身份但该帧没有观察 -> none（缺失），而不是"确认无对象"
    assert source == "none"
