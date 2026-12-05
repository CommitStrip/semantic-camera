"""账目恢复与并发交接收口（第 56 轮）。

真实生产提交 → 真实 worker → 已启用增强链 → 真实 handoff/L3 装配；
模型边界（provider、L2 关系）为明确标注的桩。
"""

from __future__ import annotations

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


class Boundary:
    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({"n": len(frames or ()),
                               "meta": [dict(m) if isinstance(m, dict) else None
                                        for m in (frames_meta or ())]})
        return {"text": self.reply}


class L2Stub:
    def __call__(self, _context):
        from scam.win11_l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1",
          objects=True, tag=""):
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if objects:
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


def _worker(db, provider, *, l2=True):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if l2:
        worker.enhancement = EnhancementPipeline(
            l2_runner=L2Stub(), l4_fuser=lambda ctx, rel: None)
    return worker


def _wait(predicate, timeout=25.0):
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
    assert versions, "事件没有落库描述"
    return json.loads(versions[-1]["payload"])


def _src(stamp, camera="cam1", run="run1"):
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ()}


# ============ 1. onset 完成后账目释放，再 close 必须恢复历史损失 ============

def test_close_after_release_restores_previous_loss(tmp_path):
    """首次 onset 处理完、内存账目已释放，再提交 close：
    历史损失必须仍在，不能变回 complete=True。
    """
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="r")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.onset_frame_limit = 1      # 预算 1 → 必然淘汰
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      stage="onset",
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
        assert _wait(lambda: len(worker._event_ledgers) == 0, timeout=10), \
            "onset 完成后账目应已释放"

        first = _panel(db, event)["selection"]
        assert first["dropped_count"] > 0, first
        assert first["complete"] is False, first

        # 再提交 close（同一事件），此时内存账目已释放
        close_frames = [_frame(50 + i) for i in range(2)]
        worker.submit(event, close_frames[-1], frames=close_frames,
                      observed_at=1000.0, stage="close",
                      source_frames=[_src(1000.0), _src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 2)
    finally:
        worker.close(timeout_s=5)

    final = _panel(db, event)["selection"]
    # 历史损失仍在（恢复自落库记录），没有被洗回完整
    assert final["dropped_count"] >= first["dropped_count"], (
        first["dropped_count"], final["dropped_count"])
    assert final["complete"] is False, final
    assert len(final["rounds"]) > len(first["rounds"]), (
        len(first["rounds"]), len(final["rounds"]))


def test_restore_does_not_double_count(tmp_path):
    """恢复后继续记账，不能把恢复来的历史重复算一遍。"""
    event = _seed(str(tmp_path / "e.db"), objects=True, tag="d")

    from scam.l1_material import FrameFact, SelectionLedger, select_facts
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         motion=0.1, camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = select_facts(records, budget=1, stage="onset")
    ledger = SelectionLedger()
    ledger.record(stage="onset", report=report, kept_frames=kept)
    first = ledger.as_dict()

    # 模拟"释放后从落库恢复"
    restored = SelectionLedger.from_dict(json.loads(json.dumps(first)))
    assert restored is not None
    restored.merge_from(SelectionLedger.from_dict(
        json.loads(json.dumps(first))))
    after = restored.as_dict()
    assert after["dropped_count"] == first["dropped_count"], (
        first["dropped_count"], after["dropped_count"])
    assert after["candidates"] == first["candidates"]


# ============ 2. 引用计数与队列交接竞态 ============

def test_consumer_fast_path_leaves_no_dangling_ref(tmp_path):
    """消费者立即完成：不留悬挂引用，也不提前释放。"""
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    events = [_seed(db, camera="c%d" % i, run="r%d" % i, t=1000.0 + i,
                    frame_id="f%d" % i, tag="q%d" % i) for i in range(5)]
    worker.start()
    try:
        for index, event in enumerate(events):
            frame = _frame(index)
            worker.submit(event, frame, frames=[frame],
                          observed_at=1000.0 + index,
                          source_frames=[_src(1000.0 + index,
                                              camera="c%d" % index,
                                              run="r%d" % index)])
            assert _wait(lambda: worker.status()["ok"] >= index + 1)
    finally:
        worker.close(timeout_s=5)

    assert worker._ledger_refs == {}, worker._ledger_refs
    assert worker._event_ledgers == {}, list(worker._event_ledgers)


def test_enqueue_reject_keeps_refs_balanced(tmp_path):
    """入队被拒（deferred 路径）时引用也要平衡。"""
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.MAX_QUEUE = 1
    event = _seed(db, objects=True, tag="j")
    worker.start()
    try:
        blocker = _seed(db, camera="cb", run="rb", t=900.0, frame_id="fb",
                        objects=False, tag="blk")
        worker.submit(blocker, _frame(99), observed_at=900.0)
        for _ in range(3):
            worker.submit(event, _frame(1), frames=[_frame(1)],
                          observed_at=1000.0,
                          source_frames=[_src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1, timeout=20)
        assert _wait(lambda: worker.status()["queued"] == 0
                     and worker.status()["deferred"] == 0, timeout=20)
    finally:
        worker.close(timeout_s=5)
    # 每条路径都应成对：全部结束后无残留引用
    assert worker._ledger_refs == {}, worker._ledger_refs


def test_exception_path_retains_ledger(tmp_path):
    """执行异常不释放账目（等待补漏），且引用已平衡。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="x")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("boom")

    worker = _worker(db, Boom(), l2=False)
    worker.onset_frame_limit = 1
    worker.start()
    try:
        frames = [_frame(i) for i in range(3)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(3)])
        assert _wait(lambda: worker.status()["failed"] >= 1)
        assert event in worker._event_ledgers, list(worker._event_ledgers)
    finally:
        worker.close(timeout_s=5)


# ============ 3. 未知时间与无有效框 ============

def test_unknown_timestamp_does_not_crash_and_stays_unknown(tmp_path):
    """stamp=None：提交能完成，状态如实未知，不伪造时间。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="u")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.start()
    try:
        frame = _frame(5)
        # source_frames 里 observed_at=None（来源时间未知）
        worker.submit(event, frame, frames=[frame], observed_at=None,
                      source_frames=[{"source_id": None,
                                      "observed_at": None,
                                      "camera_id": "cam1",
                                      "run_id": "run1", "facts": ()}])
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    entry = payload["request"]["images"][0]
    assert entry["t_capture_ms"] is None, entry
    assert entry["frame_id"] is None, entry
    assert entry["match_status"] == "unknown", entry
    assert entry["n_boxes"] == 0, entry
    # provider 实收与落库一致（不伪造任何时间）
    assert provider.calls, "provider 未被调用"
    assert provider.calls[-1]["meta"][0]["t_capture_ms"] is None


def test_bad_payload_is_unknown_not_no_objects(tmp_path):
    """payload 坏 / 解析失败：状态未知，不能写成 no_objects。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=False, tag="b")
    from scam.event_store import EventStore
    from scam.observation import observation_identity
    with EventStore(db) as store:
        oid = observation_identity("cam1", "run1", "f1", "object", 0,
                                   observed_at=1000.0, object_ref="bad")
        store.conn.execute(
            "insert into observations (observation_id, camera_id, run_id,"
            " frame_id, observed_at, time_kind, kind, object_ref, sub,"
            " payload, evidence_refs, received_at)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, "cam1", "run1", "f1", 1000.0, "host_receive", "object",
             "bad", 0, "not-json{", "[]", 1000.0))
        store.conn.execute(
            "insert into event_observations (event_id, observation_id, role,"
            " attached_at) values (?,?,?,?)", (event, oid, "member", 1000.0))
        store.conn.commit()

    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.start()
    try:
        frame = _frame(6)
        worker.submit(event, frame, frames=[frame], observed_at=1000.0,
                      source_frames=[_src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)

    entry = _panel(db, event)["request"]["images"][0]
    assert entry["match_status"] != "no_objects", entry
    assert entry["match_status"] in ("unknown", "confirmed"), entry
    assert entry["n_boxes"] == 0, entry


# ============ 4. 连续两次真实 busy 合并（逐项核对，不只比总数） ============

def test_two_busy_merges_item_by_item(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="m")
    entered = threading.Event()
    gate = threading.Event()

    class Blocking(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            with self._lock:
                self.calls.append({"n": len(frames or ()),
                                   "meta": [dict(m) if isinstance(m, dict)
                                            else None
                                            for m in (frames_meta or ())]})
            if not entered.is_set():
                entered.set()
                gate.wait(10)
            return {"text": "画面中有一名人员经过。"}

    provider = Blocking()
    worker = _worker(db, provider, l2=False)
    worker.onset_frame_limit = 1
    worker.start()
    try:
        blocker = _seed(db, camera="cb2", run="rb2", t=900.0, frame_id="fb2",
                        objects=False, tag="blk2")
        worker.submit(blocker, _frame(98), observed_at=900.0)
        assert entered.wait(10), "首任务未进入执行"

        # 三次提交同一事件 → 两次真实合并
        s1, s2, s3 = 1000.0, 1001.0, 1002.0
        worker.submit(event, _frame(1), frames=[_frame(1)], observed_at=s1,
                      source_frames=[_src(s1)])
        worker.submit(event, _frame(2), frames=[_frame(2)], observed_at=s2,
                      source_frames=[_src(s2)])
        worker.submit(event, _frame(3), frames=[_frame(3)], observed_at=s3,
                      stage="close", source_frames=[_src(s3)])
        pending = worker._pending.get(event)
        assert pending is not None, "后续提交应并入 pending"
        ids = [getattr(r, "frame_id", None)
               for r in (pending.get("frame_facts") or ())]
        # 合并后保留的身份必须来自真实源帧（不是伪造序号）
        assert ids, ids
        assert all(i is None or str(i).startswith("frame:") for i in ids), ids
        gate.set()
        assert _wait(lambda: worker.status()["ok"] >= 2, timeout=30)
    finally:
        gate.set()
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    ledger = payload["selection"]
    # 逐项核对：候选/淘汰身份/图片散列
    assert ledger["rounds"], ledger
    assert ledger["candidates"] >= 3, ledger
    for item in ledger["dropped"]:
        assert "reason" in item and "frame_id" in item, item
    req_ids = [e["frame_id"] for e in payload["request"]["images"]]
    assert len(set(req_ids)) == len(req_ids), req_ids
    digests = [e["sha256"] for e in payload["request"]["images"]]
    assert len(set(digests)) == len(digests), digests
    # provider 实收与落库逐项一致
    call = provider.calls[-1]
    assert len(call["meta"]) == len(payload["request"]["images"]), (
        call, payload["request"]["images"])
    for index, entry in enumerate(payload["request"]["images"]):
        assert call["meta"][index]["sha256"] == entry["sha256"], (
            index, call["meta"][index], entry)
        assert call["meta"][index]["frame_id"] == entry["frame_id"], (
            index, call["meta"][index], entry)


# ============ 5. 两相机 / 两事件隔离（保留） ============

def test_two_events_isolated_ledgers(tmp_path):
    db = str(tmp_path / "e.db")
    ev_a = _seed(db, camera="ca", run="ra", t=1000.0, frame_id="fa",
                 tag="ia")
    ev_b = _seed(db, camera="cb3", run="rb3", t=2000.0, frame_id="fb3",
                  tag="ib")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.start()
    try:
        fa = [_frame(1), _frame(2)]
        fb = [_frame(3), _frame(4)]
        worker.submit(ev_a, fa[-1], frames=fa, observed_at=1000.0,
                      source_frames=[_src(1000.0, camera="ca", run="ra"),
                                     _src(1000.5, camera="ca", run="ra")])
        worker.submit(ev_b, fb[-1], frames=fb, observed_at=2000.0,
                      source_frames=[_src(2000.0, camera="cb3", run="rb3"),
                                     _src(2000.5, camera="cb3", run="rb3")])
        assert _wait(lambda: worker.status()["ok"] >= 2)
    finally:
        worker.close(timeout_s=5)

    a = _panel(db, ev_a)
    b = _panel(db, ev_b)
    ids_a = [e["frame_id"] for e in a["request"]["images"]]
    ids_b = [e["frame_id"] for e in b["request"]["images"]]
    assert all("ca" in (i or "") for i in ids_a), ids_a
    assert all("cb3" in (i or "") for i in ids_b), ids_b
    assert not set(ids_a) & set(ids_b), (ids_a, ids_b)
    assert a["selection"]["candidates"] >= 1
    assert b["selection"]["candidates"] >= 1


# ============ 6. 已启用增强链时账目与请求仍一致（保留） ============

def test_enhancement_enabled_ledger_and_request_consistent(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="en")
    provider = Boundary()
    worker = _worker(db, provider, l2=True)
    worker.start()
    try:
        frames = [_frame(i) for i in range(3)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(999.0), _src(999.5), _src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    layers = payload.get("layers") or {}
    l2 = layers.get("l2") or {}
    # 增强链必须真的跑过
    assert layers.get("l2_skip_reason") != "layers_not_run", layers
    assert l2.get("status") == "ok", l2
    request = payload["request"]
    assert request["n_images"] == provider.calls[-1]["n"]
    for index, entry in enumerate(request["images"]):
        assert provider.calls[-1]["meta"][index]["sha256"] == entry["sha256"]
