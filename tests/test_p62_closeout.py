"""第 62 轮收口验收（模型边界桩：provider 是合成响应）。

三项都读**生产入库结果**（description_versions / events.payload）；
不使用辅助函数返回值代替入库。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker
from scam.p3_pipeline import EnhancementPipeline

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class Boundary:
    """模型边界桩：可阻塞、可计数。"""

    def __init__(self, pass_calls=10 ** 6):
        self.calls = []
        self.pass_calls = pass_calls
        self.entered = threading.Event()
        self.gate = threading.Event()
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
            index = len(self.calls)
        if index > self.pass_calls:
            self.entered.set()
            self.gate.wait(30)
        return {"text": "一名人员经过。"}


class L2Stub:
    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1",
          tag="a"):
    from scam.event_projector import EventProjector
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


def _worker(db, provider, *, budget=None):
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    worker.enhancement = EnhancementPipeline(
        l2_runner=L2Stub(), l4_fuser=lambda ctx, rel: None)
    if budget is not None:
        worker.enhancement.budget = budget
    return worker


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _versions(db, event):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event)]


def _event_ledger(db, event):
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"] or "{}").get("selection_ledger")


def _src(stamps, camera="cam1", run="run1"):
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, s),
             "observed_at": s, "camera_id": camera, "run_id": run,
             "facts": ()} for s in stamps]


# ===== 项 1：停机不改写已完成描述（必须多版本 + 库里真有 gap） =====

def test_stop_gap_does_not_rewrite_completed_version(tmp_path):
    """已 complete=True 的版本在停机保全后必须**逐字节**不变；
    停机 gap 写在事件作用域。

    口径要求：不能只用"只有一版、未开增量、库里没有 gap"的用例代替——
    这里先用真实增量落出**多版**，最后一版 complete=True，再停机。
    """
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="r1")
    provider = Boundary(pass_calls=2)      # 前两次放行，之后阻塞
    worker = _worker(db, provider)
    worker.start()
    thread = worker._thread
    try:
        # 前两次：落出多版本（每次不同源帧时刻）
        for index, stamp in enumerate((1000.0, 1000.5)):
            frames = [_frame(index * 10 + k) for k in range(2)]
            worker.submit(event, frames[-1], frames=frames,
                          observed_at=stamp, stage="onset",
                          source_frames=_src((stamp - 0.5, stamp)))
            assert _wait(lambda: worker.status()["ok"] >= index + 1)
        versions = _versions(db, event)
        assert len(versions) >= 2, [v["version"] for v in versions]
        last = versions[-1]
        last_selection = json.loads(last["payload"])["selection"]
        assert last_selection["complete"] is True, last_selection
        baseline = json.dumps(last_selection, sort_keys=True)

        # 现在阻塞：一条在执行、一条在排队 → 停机时必然留下 gap
        frames = [_frame(90), _frame(91)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1001.0,
                      stage="onset", source_frames=_src((1000.5, 1001.0)))
        assert provider.entered.wait(15.0), "桩未被调用到"
        frames2 = [_frame(92), _frame(93)]
        worker.submit(event, frames2[-1], frames=frames2,
                      observed_at=1001.5, stage="onset",
                      source_frames=_src((1001.0, 1001.5)))
        assert _wait(lambda: worker._queue.qsize() >= 1, timeout=10)
        abandoned = worker.close(timeout_s=1.0)
        assert abandoned, "停机应返回被丢弃条目"

        # 库证 1：事件作用域出现了停机的 gap
        ledger = _event_ledger(db, event)
        assert ledger is not None, "停机账目必须落在事件作用域"
        kinds = [g.get("kind") for g in ledger.get("gaps") or []]
        assert "abandoned_on_stop" in kinds, kinds
        assert ledger["complete"] is False, ledger

        # 库证 2：已 complete 的那一版原样可恢复，没被改写
        after = _versions(db, event)[-1]
        after_selection = json.loads(after["payload"])["selection"]
        assert json.dumps(after_selection, sort_keys=True) == baseline, (
            "停机保全省略不可变规则，改写了已完成的版本")
        assert after_selection["complete"] is True
        assert [r.get("stage") for r in after_selection["rounds"]] == \
            [r.get("stage") for r in last_selection["rounds"]]
    finally:
        provider.gate.set()
        if thread is not None:
            thread.join(15.0)


def test_live_persist_also_respects_completed_version(tmp_path):
    """即时落库（非停机）同样不得改写已完成版本。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="r1b")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        frames = [_frame(10), _frame(11)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src((999.5, 1000.0)))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        first = _versions(db, event)[-1]
        baseline = json.dumps(
            json.loads(first["payload"])["selection"], sort_keys=True)

        # 直接触发生成"新的、含 gap 的"快照并落库（模拟后续保全）。
        # 必须先等 worker 完全空闲：否则它随后会用**自己持有的** ledger
        # 释放并覆盖事件 payload，我这次写入就被抹掉（实测合跑偶发）。
        assert _wait(lambda: worker.status()["queued"] == 0
                     and worker.status()["deferred"] == 0
                     and not worker._event_ledgers, timeout=15), \
            ("worker 未空闲", worker.status(), list(worker._event_ledgers))
        ledger = worker._ledger_for_event(event)
        worker.record_gap(event, ledger, kind="budget_insufficient")
        worker._persist_ledger_snapshot(event, ledger)

        after = _versions(db, event)[-1]
        after_selection = json.loads(after["payload"])["selection"]
        assert json.dumps(after_selection, sort_keys=True) == baseline, (
            "即时落库改写了已完成版本")
        # 但 gap 必须能在事件作用域查到（不丢）
        scope = _event_ledger(db, event)
        kinds = [g.get("kind") for g in scope.get("gaps") or []]
        assert "budget_insufficient" in kinds, kinds
    finally:
        worker.close(timeout_s=5)


# ===== 项 2：预算不足当时入库 + 后续成功不洗白 =====

def test_budget_insufficient_recorded_at_the_time(tmp_path):
    """候选因预算被淘汰时，**当时**就把 budget_insufficient 写进事件账目。"""
    from scam.slow_path import L1Budget
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="b1")
    provider = Boundary()
    # 发送预算 1、材料 6 → 必然有候选被预算淘汰
    # 预算：发送 1 帧、材料只留 2 帧；提交 8 帧 → 交接阶段必然因预算淘汰候选
    worker = _worker(db, provider,
                     budget=L1Budget(max_frames=1, max_crops=0,
                                     material_frames=2))
    worker.start()
    try:
        frames = [_frame(i) for i in range(8)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src([999.2 + i * 0.1 for i in range(8)]))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        # 不等 close：当时就应在事件作用域可见。
        # 注意：ok 计数在 _understand 返回前自增，账目落库在之后的 finally
        # 释放路径里，因此这里轮询到落地完成（仍然不调 close）。
        assert _wait(lambda: _event_ledger(db, event) is not None, timeout=15),             "预算不足未在停机前落进事件账目"
        scope = _event_ledger(db, event)
    finally:
        worker.close(timeout_s=5)

    assert scope is not None, "预算不足必须落进事件账目"
    kinds = [g.get("kind") for g in scope.get("gaps") or []]
    assert "budget_insufficient" in kinds, kinds
    assert int(scope.get("budget_gaps") or 0) >= 1, scope
    assert scope["complete"] is False, scope


def test_later_success_does_not_whitewash_budget_gap(tmp_path):
    """预算不足之后再成功，也不得把该事件洗成 complete=True。"""
    from scam.slow_path import L1Budget
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="b2")
    provider = Boundary()
    # 预算：发送 1 帧、材料只留 2 帧；提交 8 帧 → 交接阶段必然因预算淘汰候选
    worker = _worker(db, provider,
                     budget=L1Budget(max_frames=1, max_crops=0,
                                     material_frames=2))
    worker.start()
    try:
        frames = [_frame(i) for i in range(8)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src([999.2 + i * 0.1 for i in range(8)]))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        # 再做一次**充足预算**的提交，让它成功
        worker.enhancement.budget = L1Budget(max_frames=3, max_crops=0,
                                             material_frames=3)
        frames2 = [_frame(50 + i) for i in range(2)]
        worker.submit(event, frames2[-1], frames=frames2,
                      observed_at=1001.0,
                      source_frames=_src((1000.5, 1001.0)))
        assert _wait(lambda: worker.status()["ok"] >= 2)
        latest = _versions(db, event)[-1]
        selection = json.loads(latest["payload"])["selection"]
    finally:
        worker.close(timeout_s=5)

    assert selection["complete"] is False, selection
    kinds = [g.get("kind") for g in selection.get("gaps") or []]
    assert "budget_insufficient" in kinds, selection.get("gaps")


# ===== 项 3：后段增量要带可用观察/框 =====

def test_late_increments_carry_usable_observations(tmp_path):
    """关闭前多版增量里，后几版不能全是空观察（L2 不得长期 skipped）。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="c1")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        # 对象观察只落在 1000.0；后续增量在更晚的时刻（无观察）
        for index, stamp in enumerate((1000.0, 1000.5, 1001.0, 1001.5)):
            frames = [_frame(index * 10 + k) for k in range(2)]
            worker.submit(event, frames[-1], frames=frames,
                          observed_at=stamp, stage="onset",
                          source_frames=_src((stamp - 0.5, stamp)))
            assert _wait(lambda: worker.status()["ok"] >= index + 1)
        versions = _versions(db, event)
    finally:
        worker.close(timeout_s=5)

    assert len(versions) >= 4, [v["version"] for v in versions]
    payloads = [json.loads(v["payload"]) for v in versions]
    l2_statuses = [(((p.get("layers") or {}).get("l2")) or {}).get("status")
                   for p in payloads]
    # 后段（最后两版）不得是 skipped_no_boxes
    assert l2_statuses[-1] != "skipped_no_boxes", l2_statuses
    assert l2_statuses[-2] != "skipped_no_boxes", l2_statuses
    # 后段必须真的有框（不是只追加轮次）
    tail_boxes = []
    for payload in payloads[-2:]:
        for entry in payload.get("source_frames") or []:
            tail_boxes.append(int(entry.get("n_boxes") or 0))
    assert any(count > 0 for count in tail_boxes), tail_boxes


def test_carried_forward_boxes_are_labelled_not_faked(tmp_path):
    """前向携带的框必须标注来源与陈旧度，不能冒充 source_frame。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, tag="c2")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        frames = [_frame(10), _frame(11)]
        # 第一次：恰好命中对象观察时刻
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=_src((999.5, 1000.0)))
        assert _wait(lambda: worker.status()["ok"] >= 1)
        # 第二次：更晚时刻无观察 → 走前向携带
        frames2 = [_frame(20), _frame(21)]
        worker.submit(event, frames2[-1], frames=frames2,
                      observed_at=1002.0,
                      source_frames=_src((1001.5, 1002.0)))
        assert _wait(lambda: worker.status()["ok"] >= 2)
        versions = _versions(db, event)
    finally:
        worker.close(timeout_s=5)

    latest = json.loads(versions[-1]["payload"])
    entries = latest.get("source_frames") or []
    carried = [e for e in entries
               if str(e.get("box_source") or "").startswith("carried")]
    assert carried, [e.get("box_source") for e in entries]
    for entry in carried:
        assert int(entry.get("match_delta_ms") or 0) > 0, entry
