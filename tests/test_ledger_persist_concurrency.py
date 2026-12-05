"""首次失败保全、并发交接与末端淘汰收口（第 57 轮）。

真实生产提交 → 真实 worker → 已启用增强链 → 真实 handoff/L3 装配；
模型边界（provider、L2 关系）为明确标注的桩。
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
    """模型边界桩：**自己算**实收图片的 SHA-256（不依赖回传元数据）。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({
                "n": len(frames or ()),
                "sha": [_sha(f) for f in (frames or ())],
                "meta": [dict(m) if isinstance(m, dict) else None
                         for m in (frames_meta or ())],
            })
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


def _worker(db, provider, *, l2=True, max_queue=None, onset_limit=None):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(
        str(db), provider, model_ref="synthetic", max_queue=max_queue)
    worker.block_when_full = True
    if onset_limit is not None:
        worker.onset_frame_limit = onset_limit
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
    if not versions:
        return None
    return json.loads(versions[-1]["payload"])


def _event_ledger(db, event):
    """读事件 payload 里保存的账目（首次失败、无 description 时用）。"""
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"] or "{}").get("selection_ledger")


def _src(stamp, camera="cam1", run="run1"):
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ()}


# ============ 1. 首次推理失败：无 description 也能保全并恢复 ============

def test_first_failure_persists_ledger_without_description(tmp_path):
    """首次推理失败 → 没有 description → 账目仍保存在事件 payload。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="ff")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("first_inference_failed")

    worker = _worker(db, Boom(), l2=False, onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["failed"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        assert not store.description_versions(event), "不应为存账目伪造描述"
    ledger = _event_ledger(db, event)
    assert ledger is not None, "首次失败也要能保全账目"
    assert ledger["dropped_count"] > 0, ledger


def test_ledger_recoverable_after_recreating_worker(tmp_path):
    """重新创建 worker 后，仍能从事件 payload 恢复首次失败的累计损失。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="re")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("first_inference_failed")

    worker = _worker(db, Boom(), l2=False, onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["failed"] >= 1)
    finally:
        worker.close(timeout_s=5)

    saved = _event_ledger(db, event)
    assert saved["dropped_count"] > 0

    # 新建 worker（全新内存），确认能恢复
    provider = Boundary()
    worker2 = _worker(db, provider, l2=False)
    try:
        restored = worker2._ledger_for_event(event)
        snapshot = restored.as_dict()
    finally:
        worker2.close(timeout_s=5)
    assert snapshot["dropped_count"] == saved["dropped_count"], (
        saved["dropped_count"], snapshot["dropped_count"])
    assert snapshot["complete"] is False


def test_stop_persists_pending_ledger(tmp_path):
    """停止时先保全再释放：账目不会随 shutdown 静默消失。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="sp")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("boom")

    worker = _worker(db, Boom(), l2=False, onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(3)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(3)])
        assert _wait(lambda: worker.status()["failed"] >= 1)
        # 停止**前**账目在内存里
        assert event in worker._event_ledgers
    finally:
        worker.close(timeout_s=5)

    ledger = _event_ledger(db, event)
    assert ledger is not None, "停机前必须保全"
    assert ledger["dropped_count"] > 0


def test_persist_failure_is_bounded_and_counted(tmp_path):
    """落库持续失败时：有界处置（到上限后释放）且明确计数，不静默。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="pf")
    provider = Boundary()
    worker = _worker(db, provider, l2=False, onset_limit=1)

    # 让落库必然失败（模拟磁盘/DB 故障）。
    # 第 58 轮：释放路径走 _persist_ledger_frozen（冻结快照），两个入口都打桩。
    worker._persist_ledger_frozen = lambda *a, **k: False
    worker._persist_ledger_snapshot = lambda *a, **k: False
    ledger = worker._ledger_for_event(event)
    from scam.l1_material import FrameFact
    from scam.understanding_worker import UnderstandingWorker
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=1, stage="onset", keep_report=True)
    ledger.record(stage="onset", report=report, kept_frames=kept)
    ledger.record(stage="onset", report=report, kept_frames=kept)

    for _ in range(worker.MAX_LEDGER_PERSIST_FAILURES):
        worker._release_ledger(event)
    worker.close(timeout_s=5)

    # 到达上限后允许释放，但必须明确记录
    assert worker._stats.get("ledger_persist_dropped", 0) >= 1, worker._stats
    assert worker._stats.get("ledger_persist_failed", 0) >= 1, worker._stats


# ============ 2. 保存期间新提交：不能删掉仍在使用的账目 ============

def test_new_submit_during_persist_is_not_deleted(tmp_path):
    """保存期间有新提交接管：释放线程不能删除新账目。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="ns")
    provider = Boundary()
    worker = _worker(db, provider, l2=False, onset_limit=1)

    entered = threading.Event()
    release = threading.Event()

    original = worker._persist_ledger_frozen

    def slow_persist(event_id, frozen):
        entered.set()
        release.wait(10)          # 卡在保存中间，制造确定的交错
        return original(event_id, frozen)

    worker._persist_ledger_frozen = slow_persist

    from scam.l1_material import FrameFact
    from scam.understanding_worker import UnderstandingWorker
    old_ledger = worker._ledger_for_event(event)
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         camera_id="cam1", run_id="run1")
               for i in range(3)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=1, stage="onset", keep_report=True)
    old_ledger.record(stage="onset", report=report, kept_frames=kept)

    released = []
    thread = threading.Thread(
        target=lambda: released.append(worker._release_ledger(event)))
    thread.start()
    assert entered.wait(10), "释放线程未进入保存"

    # 保存卡住期间：真实新提交到达（同一事件），它会 retain 引用。
    # 这正是「保存期间有新提交」的真实形态：账目对象可能仍是同一个，
    # 但引用计数与 pending 状态已变，释放线程据此必须放弃删除。
    worker._retain_ledger(event)
    same_ledger = worker._ledger_for_event(event)
    assert same_ledger is old_ledger, "内存已有账目时复用同一对象"
    release.set()
    thread.join(timeout=10)
    worker.close(timeout_s=5)

    # 释放线程必须放弃删除（否则新账目被抹掉）
    assert released == [False], released


# ============ 3. 真实小队列：构造时即小容量 ============

def test_small_queue_at_construction_triggers_deferred(tmp_path):
    """构造时就把队列设为 1，确定性触发拒绝/deferred 分支。"""
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider, l2=False, max_queue=1)
    assert worker._queue.maxsize == 1, "队列容量必须在构造时生效"
    # block_when_full=True 会在满队列时**等待**而非拒绝，那样永远
    # 走不到 deferred 分支。要覆盖拒绝/延后必须关掉阻塞等待。
    worker.block_when_full = False

    entered = threading.Event()
    gate = threading.Event()

    class Blocking(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            with self._lock:
                self.calls.append({"n": len(frames or ()),
                                   "sha": [_sha(f) for f in (frames or ())]})
            if not entered.is_set():
                entered.set()
                gate.wait(10)
            return {"text": "画面中有一名人员经过。"}

    worker.provider = Blocking()
    blocker = _seed(db, camera="cq", run="rq", t=900.0, frame_id="fq",
                    objects=False, tag="cq")
    events = [_seed(db, camera="cm%d" % i, run="rm%d" % i, t=1000.0 + i,
                    frame_id="fm%d" % i, objects=False, tag="cm%d" % i)
              for i in range(4)]
    worker.start()
    try:
        worker.submit(blocker, _frame(97), observed_at=900.0)
        assert entered.wait(10), "首任务未进入执行"
        for index, event in enumerate(events):
            worker.submit(event, _frame(index), frames=[_frame(index)],
                          observed_at=1000.0 + index,
                          source_frames=[_src(1000.0 + index,
                                              camera="cm%d" % index,
                                              run="rm%d" % index)])
        # 队列容量 1 且执行位被占 → 必然出现 deferred/evicted（在阻塞期间采样）
        seen = {"deferred": 0, "evicted": 0}
        for _ in range(200):
            st = worker.status()
            seen["deferred"] = max(seen["deferred"], st.get("deferred", 0))
            seen["evicted"] = max(seen["evicted"], st.get("evicted", 0))
            if seen["deferred"] or seen["evicted"]:
                break
            time.sleep(0.01)
        gate.set()
        assert seen["deferred"] >= 1 or seen["evicted"] >= 1, (
            seen, worker.status())
        assert _wait(lambda: worker.status()["deferred"] == 0,
                     timeout=30), worker.status()
    finally:
        gate.set()
        worker.close(timeout_s=5)


# ============ 4. 双方预损失 + 两次真实 busy 合并 ============

def test_two_sided_preloss_and_two_busy_merges(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="bm")
    entered = threading.Event()
    gate = threading.Event()

    class Blocking(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            with self._lock:
                self.calls.append({"n": len(frames or ()),
                                   "sha": [_sha(f) for f in (frames or ())]})
            if not entered.is_set():
                entered.set()
                gate.wait(10)
            return {"text": "画面中有一名人员经过。"}

    provider = Blocking()
    worker = _worker(db, provider, l2=False, onset_limit=1)
    worker.start()
    try:
        blocker = _seed(db, camera="cb9", run="rb9", t=900.0, frame_id="fb9",
                        objects=False, tag="cb9")
        worker.submit(blocker, _frame(96), observed_at=900.0)
        assert entered.wait(10), "首任务未进入执行"

        # 双方各自有 2 帧、预算 1 → 双方**各自**必然产生损失
        f1 = [_frame(10), _frame(11)]
        worker.submit(event, f1[-1], frames=f1, observed_at=1000.0,
                      source_frames=[_src(1000.0), _src(1000.5)])
        f2 = [_frame(20), _frame(21)]
        worker.submit(event, f2[-1], frames=f2, observed_at=1001.0,
                      source_frames=[_src(1001.0), _src(1001.5)])
        f3 = [_frame(30)]
        worker.submit(event, f3[-1], frames=f3, observed_at=1002.0,
                      stage="close", source_frames=[_src(1002.0)])

        pending = worker._pending.get(event)
        assert pending is not None, "后续提交应并入 pending（合并成立）"
        pre_ledger = pending.get("selection_ledger")
        assert pre_ledger is not None
        pre = pre_ledger.as_dict()
        # 合并前双方预损失都非空
        assert pre["dropped_count"] >= 2, pre
        assert pre["candidates"] >= 4, pre

        gate.set()
        assert _wait(lambda: worker.status()["ok"] >= 2, timeout=30)
    finally:
        gate.set()
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    assert payload is not None
    ledger = payload["selection"]
    # 逐条核对：每项淘汰都有身份与原因，且都来自真实源帧
    assert ledger["dropped_count"] >= 2, ledger
    for item in ledger["dropped"]:
        assert item.get("reason"), item
        assert item.get("frame_id") is not None, item
        assert str(item["frame_id"]).startswith("frame:"), item
        assert item.get("observed_at") is not None, item
    # 累计结果与累计轮次自洽
    assert ledger["candidates"] >= 5, ledger
    assert len(ledger["rounds"]) >= 2, ledger

    # provider 侧**独立计算** SHA，与落库清单逐项比较
    request = payload["request"]
    call = provider.calls[-1]
    assert len(call["sha"]) == len(request["images"]), (call, request)
    for index, entry in enumerate(request["images"]):
        assert call["sha"][index] == entry["sha256"], (index, entry)
    # 落库独立保存的请求散列也一致
    assert payload["request_digests"] == [e["sha256"]
                                          for e in request["images"]]


# ============ 5. 末端重选：真实产生淘汰、重复处理不重记 ============

def test_reselect_records_real_drops_idempotently():
    from scam.l1_material import FrameFact, SelectionLedger
    from scam.understanding_worker import UnderstandingWorker

    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i,
                         facts=("person×%d" % (i + 1),),
                         motion=0.2 * (i + 1),
                         camera_id="cam1", run_id="run1")
               for i in range(6)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=2, stage="close", keep_report=True)
    assert report["dropped"], "必须真实产生淘汰（非空）"
    assert len(kept) <= 2

    class Harness:
        _lock = threading.Lock()
        _pending_lock = threading.Lock()
        _stats = {}
        _event_ledgers = {}
        _ledger_gen = {}
        _l3_event_ledger = None
        _l3_event_id = "ev-harness"

        _ledger_for_event = lambda self, eid: self._ledger
        _record_reselect = UnderstandingWorker._record_reselect
        # 第 58 轮：追加走统一入口（递增代次），harness 需要等价实现
        _ledger_append = UnderstandingWorker._ledger_append

    harness = Harness()
    harness._ledger = SelectionLedger()
    harness._l3_event_ledger = harness._ledger

    harness._record_reselect(records, kept, report, stage="close")
    first = harness._ledger.as_dict()
    assert first["dropped_count"] == len(report["dropped"]), first
    assert len(first["rounds"]) == 1

    # 重复处理同一报告：不异常、不重记
    harness._record_reselect(records, kept, report, stage="close")
    again = harness._ledger.as_dict()
    assert again["dropped_count"] == first["dropped_count"], (
        first["dropped_count"], again["dropped_count"])
    assert len(again["rounds"]) == 1

    # 事件间隔离：另一个 harness 从空账目开始
    harness2 = Harness()
    harness2._ledger = SelectionLedger()
    harness2._l3_event_ledger = harness2._ledger
    assert harness2._ledger.as_dict()["dropped_count"] == 0


def test_reselect_enters_database(tmp_path):
    """末端账目必须真的进数据库，且 request 仍是 provider 实收口径。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="rs")
    provider = Boundary()
    worker = _worker(db, provider, l2=True)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(999.0), _src(999.5),
                                     _src(999.8), _src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    assert payload is not None
    layers = payload.get("layers") or {}
    assert layers.get("l2_skip_reason") != "layers_not_run", layers
    # 落库有 selection（累计）与 request（实收）两段，且口径不同
    assert "selection" in payload and "request" in payload
    request = payload["request"]
    assert "images" in request
    # request 逐项散列 == provider 实收散列（独立计算）
    call = provider.calls[-1]
    assert len(call["sha"]) == len(request["images"])
    for index, entry in enumerate(request["images"]):
        assert call["sha"][index] == entry["sha256"], (index, entry)
