"""第 60 轮（线 C：长事件增量）——同一事件关闭前多次增量理解、账目连续可恢复、
以及"停机未完成"必须在库中可见。

真实链路：EventStore / EventProjector / UnderstandingWorker / EnhancementPipeline。
**模型边界桩**（provider 与 L2 关系推理）是唯一被替换的部分，其余全部走生产代码。
本文件所有断言只读数据库产物（description_versions.payload、events.payload），
不断言 helper 的返回值。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360


# ============ 基础构件（不用既有测试的 helper） ============

def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


class Boundary:
    """模型边界桩：可阻塞，用来制造"停机时仍有待处理材料"。

    前 ``pass_calls`` 次调用立即返回；之后的调用阻塞在 ``gate`` 上
    （超时兜底，避免测试卡死）。
    """

    def __init__(self, reply="画面中有一名人员经过。", pass_calls=None):
        self.reply = reply
        self.pass_calls = pass_calls
        self.calls = 0
        self.entered = threading.Event()
        self.gate = threading.Event()
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
            number = self.calls
        if self.pass_calls is not None and number > self.pass_calls:
            self.entered.set()
            self.gate.wait(30.0)
        return {"text": self.reply}


class L2Stub:
    """L2 关系推理桩（模型边界桩）：返回一条确定的候选关系。"""

    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1"):
    """造一个真实事件 + 两条对象观察（观察时刻与源帧时刻完全相同）。"""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        for index, (ref, box) in enumerate(
                (("p1", [0.10, 0.10, 0.20, 0.30]),
                 ("c1", [0.45, 0.45, 0.20, 0.20]))):
            oid = "p60:o%d" % index
            store.conn.execute(
                "insert into observations (observation_id, camera_id, run_id,"
                " frame_id, observed_at, time_kind, kind, object_ref, sub,"
                " payload, evidence_refs, received_at)"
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


def _src(stamp, camera="cam1", run="run1"):
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ()}


def _versions(db, event):
    """库里该事件的全部描述版本（按 version 升序），只读数据库。"""
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        rows = store.description_versions(event)
    return [(int(row["version"]), json.loads(row["payload"] or "{}"))
            for row in rows]


def _event_ledger(db, event):
    """库里事件 payload 保存的账目（尚无 description 时的落地位置）。"""
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?", (event,)).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"] or "{}").get("selection_ledger")


def _submit(worker, event, stamp):
    """一次增量提交：stage 均为 onset，只有源帧采样时刻不同。"""
    frame = _frame(int(stamp * 10) % 251)
    return worker.submit(
        event, frame, frames=[frame], observed_at=stamp, stage="onset",
        source_frames=[_src(stamp)])


def _rounds_signature(selection):
    """把一轮选材压成可比较的元组（用于判断"后一版包含前一版"）。"""
    return [(round_.get("stage"), round_.get("n_seen"),
             round_.get("n_kept"), round_.get("budget"))
            for round_ in (selection.get("rounds") or ())]


# ============ 1. 关闭前多次增量落库：4 次 submit → 4 条版本，轮次单调不减 ====

def test_four_increments_persist_four_monotonic_versions(tmp_path):
    """同一事件连续 4 次增量理解（不 close），库中产生 4 条版本，
    且每一版的累计轮次/候选**包含**前一版——后一版不是"从未发生"。"""
    db = str(tmp_path / "e.db")
    event = _seed(db)

    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        stamps = [1000.0, 1000.5, 1001.0, 1001.5]
        for index, stamp in enumerate(stamps, start=1):
            assert _submit(worker, event, stamp) is True
            assert _wait(lambda n=index: worker.status()["ok"] >= n), (
                "第 %d 次增量没有落库：%r" % (index, worker.status()))
    finally:
        worker.close(timeout_s=5)

    rows = _versions(db, event)
    assert len(rows) == 4, "4 次增量应产生 4 条版本，实际 %r" % (
        [version for version, _ in rows],)
    assert [version for version, _ in rows] == [1, 2, 3, 4]

    selections = []
    for version, payload in rows:
        selection = payload.get("selection")
        assert isinstance(selection, dict), (
            "版本 %d 的 payload 没有 selection：%r" % (version, payload))
        selections.append(selection)

    # 轮次/候选单调不减：后一版包含前一版，不是"从未发生"
    for previous, current in zip(selections, selections[1:]):
        assert len(current["rounds"]) >= len(previous["rounds"]), (
            "后一版轮次变少了：%r -> %r"
            % (previous["rounds"], current["rounds"]))
        assert int(current["candidates"]) >= int(previous["candidates"]), (
            "后一版候选变少了：%r -> %r"
            % (previous["candidates"], current["candidates"]))

    # 更强的一点：后一版的轮次**前缀**就是前一版（累计而非重来）
    for previous, current in zip(selections, selections[1:]):
        prefix = _rounds_signature(current)[:len(_rounds_signature(previous))]
        assert prefix == _rounds_signature(previous), (
            "后一版不是前一版的累计（前缀不等）：%r vs %r"
            % (_rounds_signature(previous), _rounds_signature(current)))

    # 另外证明这 4 条版本不是同一份快照被重复写：候选总量确实在增长
    assert int(selections[-1]["candidates"]) > int(selections[0]["candidates"])
    assert len(selections[-1]["rounds"]) > len(selections[0]["rounds"])


# ============ 2. 账目连续可恢复：从库里的中间版本恢复，条数/丢弃数一致 ========

def test_ledger_restores_from_mid_version_in_db(tmp_path):
    """取库中中间那一版（v2）的 payload["selection"] 用 SelectionLedger.from_dict
    恢复：rounds 条数与 dropped_count 与该版一致，且重启 worker 也能从库接上。"""
    from scam.l1_material import SelectionLedger

    db = str(tmp_path / "e.db")
    event = _seed(db)

    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        for index, stamp in enumerate([1000.0, 1000.5, 1001.0], start=1):
            _submit(worker, event, stamp)
            assert _wait(lambda n=index: worker.status()["ok"] >= n)
    finally:
        worker.close(timeout_s=5)

    rows = _versions(db, event)
    assert len(rows) >= 3, [version for version, _ in rows]
    middle_payload = rows[1][1]                   # 中间那一版（v2）
    stored = middle_payload["selection"]

    restored = SelectionLedger.from_dict(stored)
    assert restored is not None, "库里能恢复的账目不应为 None"
    assert len(restored.rounds) == len(stored["rounds"]), (
        len(restored.rounds), len(stored["rounds"]))
    assert len(restored.dropped) == int(stored["dropped_count"]), (
        len(restored.dropped), stored["dropped_count"])
    assert int(restored.candidates) == int(stored["candidates"])
    assert int(restored.kept) == int(stored["kept"])
    assert int(restored.overwritten) == int(stored["overwritten"])
    assert len(restored.gaps) == int(stored["gap_count"])
    # 恢复后落库形态与原样一致（可反复接续，不因恢复而变形）
    assert restored.as_dict()["complete"] == stored["complete"]

    # 重启后的 worker 从库接的是**最新一版**，同样与库一致
    fresh = _worker(db, Boundary())
    try:
        resumed = fresh._ledger_for_event(event).as_dict()
    finally:
        fresh.close(timeout_s=1)
    latest = rows[-1][1]["selection"]
    assert len(resumed["rounds"]) == len(latest["rounds"]), (
        len(resumed["rounds"]), len(latest["rounds"]))
    assert int(resumed["candidates"]) == int(latest["candidates"])


# ============ 3a. 未完成必须可见：还没有 description 时停机 ============

def test_stop_with_pending_and_no_description_leaves_gap_in_event_payload(
        tmp_path):
    """首次理解被卡住、后续材料仍在排队时停机：
    事件 payload 的 selection_ledger 必须出现 abandoned_on_stop gap，
    且 complete=False（库里看不到"从未发生"，而是"没做完"）。"""
    db = str(tmp_path / "e.db")
    event = _seed(db)

    provider = Boundary(pass_calls=0)          # 第一次调用即阻塞
    worker = _worker(db, provider)
    worker.start()
    thread = worker._thread
    try:
        _submit(worker, event, 1000.0)
        assert provider.entered.wait(15.0), "模型边界桩没有被调用到"
        # 第一条正在执行，第二条留在队列里 → 停机时仍有待处理
        _submit(worker, event, 1000.5)
        assert _wait(lambda: worker._queue.qsize() >= 1, timeout=10)
        abandoned = worker.close(timeout_s=1.0)
        # 读库时**仍让桩阻塞**：在途那次调用还没返回，不会替我们写一条
        # "看起来完成了"的描述——停机事实只能靠账目 gap 表达。
        assert abandoned, "停机时应明确返回被丢弃的条目"
        assert not _versions(db, event), "推理未完成，不应为存账目伪造描述"

        ledger = _event_ledger(db, event)
        assert isinstance(ledger, dict), "没有 description 时账目仍必须落库"
        kinds = [gap.get("kind") for gap in ledger["gaps"]]
        assert "abandoned_on_stop" in kinds, ledger["gaps"]
        abandoned_gap = [
            gap for gap in ledger["gaps"]
            if gap.get("kind") == "abandoned_on_stop"][0]
        assert int((abandoned_gap.get("detail") or {}).get("items") or 0) >= 1
        assert ledger["complete"] is False, ledger
        assert int(ledger["gap_count"]) >= 1
    finally:
        # 放行桩，让在途调用收尾（不再断言它写了什么）。
        provider.gate.set()
        if thread is not None:
            thread.join(15.0)


# ============ 3b. 未完成必须可见：已有一版描述后停机 ============

def test_stop_with_pending_after_one_version_marks_latest_gap(tmp_path):
    """先成功落一版（complete=True 的正常账目），再让材料卡住并停机：
    库里最后一版描述的 selection 必须出现 abandoned_on_stop gap 且
    complete=False——"上一版完整"不等于"这件事做完了"。"""
    db = str(tmp_path / "e.db")
    event = _seed(db)

    provider = Boundary(pass_calls=1)          # 第一次放行，之后阻塞
    worker = _worker(db, provider)
    worker.start()
    thread = worker._thread
    try:
        _submit(worker, event, 1000.0)
        assert _wait(lambda: worker.status()["ok"] >= 1, timeout=25)
        first = _versions(db, event)
        assert len(first) == 1
        assert first[0][1]["selection"]["complete"] is True, "首版本应完整"
        # 现在开始阻塞：一条在执行，一条在排队
        _submit(worker, event, 1000.5)
        assert provider.entered.wait(15.0), "模型边界桩没有被调用到"
        _submit(worker, event, 1001.0)
        assert _wait(lambda: worker._queue.qsize() >= 1, timeout=10)
        abandoned = worker.close(timeout_s=1.0)
        # 读库时仍让桩阻塞：这一版必须是**停机时落库的账目快照**
        assert abandoned, "停机时应明确返回被丢弃的条目"

        rows = _versions(db, event)
        assert rows, "已有一版描述，不能被停机抹掉"

        # 第 62 轮（验收口径）：停机留下的 gap 写在**事件作用域**，
        # 已经 complete=True 的描述版本**不得被改写**。
        # 这两件事必须同时成立：gap 可见 + 完整版本原样可恢复。
        event_ledger = _event_ledger(db, event)
        assert event_ledger is not None, "停机账目必须落在事件作用域"
        kinds = [gap.get("kind") for gap in event_ledger.get("gaps") or []]
        assert "abandoned_on_stop" in kinds, event_ledger.get("gaps")
        gap = [item for item in event_ledger["gaps"]
               if item.get("kind") == "abandoned_on_stop"][0]
        assert int((gap.get("detail") or {}).get("items") or 0) >= 1
        assert event_ledger["complete"] is False, event_ledger
        assert int(event_ledger["gap_count"]) >= 1

        # 完整版本必须原样：selection 与停机前逐字节相同
        assert json.dumps(rows[-1][1]["selection"], sort_keys=True) == \
            json.dumps(first[0][1]["selection"], sort_keys=True), (
                "已 complete=True 的描述版本被停机保全改写了")
        assert rows[-1][1]["selection"]["complete"] is True
    finally:
        provider.gate.set()
        if thread is not None:
            thread.join(15.0)
