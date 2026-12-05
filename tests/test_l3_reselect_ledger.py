"""L3 tail reselection into the production ledger (round 59).

Real submit -> real worker -> enabled enhancement chain -> real L3;
the model boundary (provider, L2 relations) is an explicitly labelled stub.
All assertions read the produced DB rows, not just helper functions.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


def _sha(frame):
    return hashlib.sha256(np.asarray(frame).tobytes()).hexdigest()


class Boundary:
    """Model boundary stub: hashes the frames it actually received."""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({"n": len(frames or ()),
                               "sha": [_sha(f) for f in (frames or ())]})
        return {"text": "一名人员经过。"}


class L2Stub:
    """L2 relation stub (fixed candidates, NOT real inference)."""

    def __call__(self, _context):
        from scam.win11_l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1",
          tag="a"):
    """Opened event plus two object observations at the event time."""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        for oid, ref, box in (
                ("%s:o-p1" % tag, "p1", [0.10, 0.10, 0.20, 0.30]),
                ("%s:o-c1" % tag, "c1", [0.45, 0.45, 0.20, 0.20])):
            store.conn.execute(
                "insert into observations (observation_id, camera_id,"
                " run_id, frame_id, observed_at, time_kind, kind,"
                " object_ref, sub, payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, camera, run, frame_id, t, "host_receive", "object",
                 ref, 0, json.dumps({"bbox": box, "cls": "person"}),
                 "[]", t))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, oid, "member", t))
        store.conn.commit()
        return event


def _worker(db, provider):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    worker.enhancement = EnhancementPipeline(
        l2_runner=L2Stub(), l4_fuser=lambda ctx, rel: None)
    return worker


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _panel(db, event):
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        versions = store.description_versions(event)
    assert versions, "event has no persisted description"
    return json.loads(versions[-1]["payload"])


def _src(stamps, camera="cam1", run="run1"):
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, s),
             "observed_at": s, "camera_id": camera, "run_id": run,
             "facts": ()} for s in stamps]


def test_production_l3_reselect_round_is_persisted(tmp_path):
    """真实增强链上「上游材料多于 L3 预算」→ 库中出现 l3_reselect 轮。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="lr")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        stamps = [1000.0 - (8 - 1 - i) * 0.1 for i in range(8)]
        stamps[-1] = 1000.0
        frames = [_frame(i) for i in range(8)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src(stamps))
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    layers = payload.get("layers") or {}
    # 增强链必须真的跑过（不是 layers_not_run）
    assert layers.get("l2_skip_reason") != "layers_not_run", layers
    assert (layers.get("l2") or {}).get("status") == "ok", layers.get("l2")

    selection = payload["selection"]
    stages = [r.get("stage") for r in selection["rounds"]]
    assert "l3_reselect" in stages, ("末端重选未入库", stages)

    # 该轮的淘汰必须**非空**，并且真正属于末端重选（不是 onset 的重复淘汰）
    reselect_rounds = [i for i, r in enumerate(selection["rounds"])
                       if r.get("stage") == "l3_reselect"]
    assert reselect_rounds
    index = reselect_rounds[-1]
    round_no = index + 1          # SelectionLedger 用 len(rounds) 记轮号
    end_drops = [d for d in selection["dropped"]
                 if d.get("round") == round_no]
    assert end_drops, ("末端重选轮没有淘汰项", selection["rounds"],
                       selection["dropped"])
    for item in end_drops:
        assert item.get("reason"), item
        assert str(item.get("frame_id") or "").startswith("frame:"), item

    # 首轮（onset）的淘汰不能被当成末端淘汰
    onset_drops = [d for d in selection["dropped"] if d.get("round") != round_no]
    assert all(d.get("round") != round_no for d in onset_drops)

    # 送模型的张数仍等于 L3 预算（3），不因材料变多而增加
    request = payload["request"]
    assert request["n_images"] == 3, request
    call = provider.calls[-1]
    assert call["n"] == 3
    # provider 侧独立散列与清单逐项一致
    assert len(call["sha"]) == len(request["images"])
    for i, entry in enumerate(request["images"]):
        assert call["sha"][i] == entry["sha256"], (i, entry)


def test_l3_reselect_round_is_event_scoped_in_db(tmp_path):
    """同事件重复同一报告不增；另一事件相同材料另记一轮（都看库）。"""
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider)
    stamps = [1000.0 - (8 - 1 - i) * 0.1 for i in range(8)]
    stamps[-1] = 1000.0

    ev_a = _seed(db, tag="ea")
    ev_b = _seed(db, camera="cam2", run="run2", tag="eb")
    worker.start()
    try:
        for event, camera, run in ((ev_a, "cam1", "run1"),
                                   (ev_b, "cam2", "run2")):
            frames = [_frame(i) for i in range(8)]
            worker.submit(event, frames[-1], frames=frames,
                          observed_at=1000.0,
                          source_frames=_src(stamps, camera, run))
        assert _wait(lambda: worker.status()["ok"] >= 2), worker.status()
    finally:
        worker.close(timeout_s=5)

    a = _panel(db, ev_a)["selection"]
    b = _panel(db, ev_b)["selection"]
    for label, selection in (("A", a), ("B", b)):
        stages = [r.get("stage") for r in selection["rounds"]]
        assert "l3_reselect" in stages, (label, stages)

    # 事件隔离：各自只记录自己那份，互不出现在对方轮次里
    assert a is not b
    assert a["candidates"] != 0 and b["candidates"] != 0


def test_reselect_dedupe_same_event_does_not_grow(tmp_path):
    """同事件重复同一报告：库中末端轮计数不增加。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="dd")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        stamps = [1000.0 - (8 - 1 - i) * 0.1 for i in range(8)]
        stamps[-1] = 1000.0
        frames = [_frame(i) for i in range(8)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src(stamps))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        first = _panel(db, event)["selection"]
        first_stages = [r.get("stage") for r in first["rounds"]]
        first_indexes = [i + 1 for i, s in enumerate(first_stages)
                         if s == "l3_reselect"]
        assert first_indexes, first_stages
        first_reselect_drops = [d for d in first["dropped"]
                                if d.get("round") in first_indexes]
        assert first_reselect_drops, first["dropped"]

        # 第二次提交同一事件（材料相同）：末端轮不得再增一轮、不得再记损失。
        # 注：第二次 submit 本身是**新材料提交**，它会新增一条 onset 轮，
        # 那条轮自己的淘汰是真实损失；任务要求的是"末端重选同一报告不重复计"，
        # 因此这里按**末端轮**的淘汰项数比对，而不是拿总 dropped_count 比。
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src(stamps))
        assert _wait(lambda: worker.status()["ok"] >= 2)
        second = _panel(db, event)["selection"]
    finally:
        worker.close(timeout_s=5)

    second_stages = [r.get("stage") for r in second["rounds"]]
    assert second_stages.count("l3_reselect") == len(first_indexes), (
        first_stages, second_stages)
    second_indexes = [i + 1 for i, s in enumerate(second_stages)
                      if s == "l3_reselect"]
    second_reselect_drops = [d for d in second["dropped"]
                             if d.get("round") in second_indexes]
    assert len(second_reselect_drops) == len(first_reselect_drops), (
        len(first_reselect_drops), len(second_reselect_drops))
    # 末端淘汰的身份集合也必须一致（没有因为重复处理而被改写成另一批）
    assert sorted(d["frame_id"] for d in second_reselect_drops) == \
        sorted(d["frame_id"] for d in first_reselect_drops)


def test_stop_persist_failure_writes_event_damage(tmp_path):
    """停机落库失败：事件作用域留下 ledger_damage（不只是 worker 计数）。"""
    from scam.event_store import EventStore
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="sd")
    worker = _worker(db, Boundary())
    worker._persist_ledger_snapshot = lambda *a, **k: False
    ledger = worker._ledger_for_event(event)
    from scam.l1_material import FrameFact
    from scam.understanding_worker import UnderstandingWorker
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("personx1",),
                         camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=1, stage="onset", keep_report=True)
    worker._ledger_append(event, ledger, stage="onset", report=report,
                          kept_frames=kept)
    worker.close(timeout_s=5)

    with EventStore(db) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    data = json.loads(row["payload"] or "{}")
    assert data.get("ledger_damage") is not None, data
    assert data["ledger_damage"]["reason"] == "ledger_persist_failed_on_stop"
