# -*- coding: utf-8 -*-
"""第 61 轮（C3）独立审计：折叠可审计、多次折叠不被合并、队列挤出当时可见、
后续成功不得洗白。

本文件是**新增的独立用例**，不修改 scam/ 与既有 tests/。
所有断言都读**生产入库结果**或**真实账目对象**（SelectionLedger /
worker 持有的 ledger / description_versions.payload），不构造 helper 空转。

模型边界桩：需要走真实提交路径的用例只给一个"可阻塞的固定回复" provider
（`_BlockingBoundary`）。它只返回一句静态文本，不参与任何语义判定；L2/L4
不启用。其余全部走生产代码（EventStore / EventProjector / UnderstandingWorker）。

被测生产语义（读代码确认，非猜测）：
  - `_trim_lists` 折叠时 `folded_rounds += n` / `folded_dropped += n`；
  - `merge_from` 对 folded_rounds / folded_dropped 取 **max**（同一历史的两
    个视图，不相加）；
  - `merge_from` 只对带明确轮号的 gap 按 (kind, round) 去重，round=None 的
    折叠类 gap **一律追加**；
  - `submit` 在挤出发生的**当时**调 record_gap(
    kind="material_evicted_from_queue") 并 evicted_materials += 1；
  - `as_dict()["complete"]` 只在「无 dropped 且无 damage 且无 gaps」时为 True。
"""

from __future__ import annotations

import json
import threading

import numpy as np

FRAME_W, FRAME_H = 640, 360


# ============ 基础构件 ============


def _frame(seed=0):
    """一张 640x360 的合成帧：只为满足生产入口的最小像素门槛。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


def _records(count, base=1000.0):
    """逐帧材料记录：每帧事实不同，真实选帧器因此会产出淘汰。"""
    from scam.l1_material import FrameFact

    return [FrameFact(
        _frame(i),
        frame_id="frame:cam1:run1:%.3f" % (base + i),
        observed_at=base + i,
        facts=("person×%d" % (i + 1),),
        motion=0.1,
        camera_id="cam1", run_id="run1")
        for i in range(count)]


def _real_report(count=5, limit=2, stage="onset"):
    """用**真实**选帧器产出一轮 report（不手写账目字段）。"""
    from scam.understanding_worker import UnderstandingWorker

    kept, report = UnderstandingWorker._select_frame_facts(
        _records(count), [], limit=limit, stage=stage, keep_report=True)
    assert report, "真实选帧器没有返回账目"
    return kept, report


class _BlockingBoundary:
    """模型边界桩：第 1 次调用阻塞在 gate 上，之后立即返回固定文本。

    只用来制造"执行位被占住"这一时序，不参与任何判读。
    """

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = 0
        self.entered = threading.Event()
        self.gate = threading.Event()
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
            number = self.calls
        if number == 1:
            self.entered.set()
            self.gate.wait(30.0)
        return {"text": self.reply}


def _seed_event(db, *, index=0, t=1000.0):
    """真实投影器开一个事件，并挂一条与源帧同采样时刻的对象观察。

    对象观察的 observed_at 必须与源帧完全相等，否则逐帧归属会判 unmatched。
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    camera = "cam%d" % index
    run = "run%d" % index
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id="f%d" % index))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        event = opened[-1]
        observation_id = "p61:o%d" % index
        store.conn.execute(
            "insert into observations (observation_id, camera_id, run_id,"
            " frame_id, observed_at, time_kind, kind, object_ref, sub,"
            " payload, evidence_refs, received_at)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (observation_id, camera, run, "f%d" % index, t, "host_receive",
             "object", "person", 0,
             json.dumps({"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}),
             "[]", t))
        store.conn.execute(
            "insert into event_observations (event_id, observation_id,"
            " role, attached_at) values (?,?,?,?)",
            (event, observation_id, "member", t))
        store.conn.commit()
    return event, camera, run, t


def _src(stamp, camera, run):
    """生产提交入口要的源帧描述（身份、采样时刻、相机、批次、事实）。"""
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ("person",)}


def _event_payload(db, event):
    from scam.event_store import EventStore

    with EventStore(db) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?", (event,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event,)
    return json.loads(row["payload"] or "{}")


def _versions(db, event):
    """库里该事件的全部描述版本（version 升序），只读数据库。"""
    from scam.event_store import EventStore

    with EventStore(db) as store:
        rows = store.description_versions(event)
    return [(int(row["version"]), json.loads(row["payload"] or "{}"))
            for row in rows]


def _wait(predicate, timeout=30.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _folded_gaps(snapshot, kind):
    """round=None 的折叠类 gap（无轮号 → 不该被去重合并）。"""
    return [gap for gap in snapshot.get("gaps") or ()
            if gap.get("kind") == kind and gap.get("round") is None]


# ============ 1. 折叠可审计：总量严格等于实际折叠掉的轮数 ============


def test_folding_is_auditable_by_counter_and_gaps(tmp_path):
    """把 MAX_ROUNDS 临时调小触发**真实**折叠路径，核对三件事：

      1) 内存端 rounds 有界（<= MAX_ROUNDS）；
      2) as_dict()["folded_rounds"] **严格等于**实际折叠掉的总轮数
         （= 真实 record 次数 - 内存里剩下的轮数，一条不多一条不少）；
      3) gaps 里有 ledger_rounds_folded 且 as_dict()["complete"] is False。
    """
    from scam.l1_material import SelectionLedger

    original = SelectionLedger.MAX_ROUNDS
    recorded = 0
    try:
        SelectionLedger.MAX_ROUNDS = 4
        ledger = SelectionLedger()
        for index in range(7):
            kept, report = _real_report(stage="f%03d" % index)
            ledger.record(stage="f%03d" % index, report=report,
                          kept_frames=kept)
            recorded += 1
        snapshot = ledger.as_dict()
        limit = SelectionLedger.MAX_ROUNDS
    finally:
        SelectionLedger.MAX_ROUNDS = original

    # 配置已恢复，不污染其他用例。
    assert SelectionLedger.MAX_ROUNDS == original

    # 1) 有界
    assert len(ledger.rounds) <= limit, (len(ledger.rounds), limit)
    assert len(snapshot["rounds"]) <= limit, (len(snapshot["rounds"]), limit)

    # 2) 折叠总量严格等于"真实记录数 - 内存剩余轮数"
    expected_folded = recorded - len(ledger.rounds)
    assert expected_folded > 0, "本用例必须真的触发折叠：%r" % (expected_folded,)
    assert snapshot["folded_rounds"] == expected_folded, (
        snapshot["folded_rounds"], expected_folded, recorded,
        len(ledger.rounds))
    # 单调累计：只增不减，且不会被"清零重来"。
    assert isinstance(snapshot["folded_rounds"], int)
    assert snapshot["folded_rounds"] > 0

    # 3) 折叠在 gaps 里可查，且明细之和与累计量一致
    folds = _folded_gaps(snapshot, "ledger_rounds_folded")
    assert folds, snapshot["gaps"]
    detail_total = sum(int((gap.get("detail") or {}).get("folded") or 0)
                       for gap in folds)
    assert detail_total == expected_folded, (detail_total, expected_folded,
                                             snapshot["gaps"])
    for gap in folds:
        assert (gap.get("detail") or {}).get("limit") == limit, gap
        assert (gap.get("detail") or {}).get("folded", 0) > 0, gap

    # 折叠过就不再声称完整
    assert snapshot["gap_count"] >= len(folds), snapshot["gap_count"]
    assert snapshot["complete"] is False, snapshot

    # 折叠是"保留最近 N 条"：最新一轮仍在，最旧那几轮已被折叠掉。
    assert snapshot["rounds"][-1]["stage"] == "f%03d" % (recorded - 1), (
        snapshot["rounds"][-1],)

    # 4) 落库端同构：折叠后的账目写进事件 payload 再读回，累计量与缺口都在。
    from scam.event_store import EventStore

    event, _, _, _ = _seed_event(str(tmp_path / "fold.db"))
    with EventStore(str(tmp_path / "fold.db")) as store:
        assert store.merge_event_payload(
            event, {"selection_ledger": snapshot}) is True
    on_disk = _event_payload(str(tmp_path / "fold.db"),
                             event)["selection_ledger"]
    assert on_disk["folded_rounds"] == expected_folded, (
        on_disk["folded_rounds"], expected_folded)
    assert len(_folded_gaps(on_disk, "ledger_rounds_folded")) == len(folds)
    assert on_disk["complete"] is False, on_disk

    # 恢复端把累计量带回来（不因恢复而丢失折叠审计量）
    restored = SelectionLedger.from_dict(on_disk)
    assert restored is not None, "落库账目无法恢复"
    restored_dict = restored.as_dict()
    assert restored_dict["folded_rounds"] == expected_folded, restored_dict
    assert restored_dict["complete"] is False, restored_dict


# ============ 2. merge_from 不把多次折叠合成一次 ============


def test_merge_from_keeps_each_fold_visible(tmp_path):
    """A、B 各自折叠过：A.merge_from(B) 后

      - A.folded_rounds 按生产实现的语义是 **max**（同一历史的两视图不相加）；
      - A.gaps 里 round=None 的折叠 gap 条数 = A 原有 + B 原有（不被去重合并）。
    """
    from scam.l1_material import SelectionLedger

    original = SelectionLedger.MAX_ROUNDS
    try:
        SelectionLedger.MAX_ROUNDS = 3

        def _folded(times, prefix):
            ledger = SelectionLedger()
            for index in range(times):
                kept, report = _real_report(stage="%s%03d" % (prefix, index))
                ledger.record(stage="%s%03d" % (prefix, index),
                              report=report, kept_frames=kept)
            return ledger

        left = _folded(5, "a")     # 记录 5 轮、上限 3 → 折叠 2 轮
        right = _folded(6, "b")    # 记录 6 轮、上限 3 → 折叠 3 轮
        left_before = left.as_dict()
        right_before = right.as_dict()
    finally:
        SelectionLedger.MAX_ROUNDS = original

    assert SelectionLedger.MAX_ROUNDS == original
    # 两侧都确实折叠过（否则用例没验到目标）
    assert left_before["folded_rounds"] == 2, left_before["folded_rounds"]
    assert right_before["folded_rounds"] == 3, right_before["folded_rounds"]
    left_folds = len(_folded_gaps(left_before, "ledger_rounds_folded"))
    right_folds = len(_folded_gaps(right_before, "ledger_rounds_folded"))
    assert left_folds == 2, left_before["gaps"]
    assert right_folds == 3, right_before["gaps"]

    left.merge_from(right)
    merged = left.as_dict()

    # 累计量取 max（读代码确认的实现语义：同一历史的两视图不得相加）
    assert merged["folded_rounds"] == max(left_before["folded_rounds"],
                                          right_before["folded_rounds"]), (
        merged["folded_rounds"], left_before["folded_rounds"],
        right_before["folded_rounds"])
    assert merged["folded_rounds"] == 3, merged["folded_rounds"]
    assert merged["folded_rounds"] != (
        left_before["folded_rounds"] + right_before["folded_rounds"]), (
        "累计量不应相加：%r" % (merged["folded_rounds"],))

    # round=None 的折叠 gap 一律追加，不被 (kind, round) 去重合成一次
    merged_folds = _folded_gaps(merged, "ledger_rounds_folded")
    assert len(merged_folds) == left_folds + right_folds, (
        len(merged_folds), left_folds, right_folds, merged["gaps"])
    assert len(merged_folds) == 5, len(merged_folds)
    # 关键反例：修复前会被合成 1 条
    assert len(merged_folds) != 1, "多次折叠被合并成一次：%r" % (merged["gaps"],)

    # 合并后的账目仍然不允许声称完整
    assert merged["complete"] is False, merged

    # 对照：带明确轮号的 gap 仍按 (kind, round) 去重（没有回退成一律追加）
    from scam.l1_material import SelectionLedger as _L

    template = _L()
    template.gaps.append({"kind": "budget_exhausted", "round": 1, "at": None,
                          "detail": {}})
    other = _L()
    other.gaps.append({"kind": "budget_exhausted", "round": 1, "at": None,
                       "detail": {}})
    other.gaps.append({"kind": "budget_exhausted", "round": 2, "at": None,
                       "detail": {}})
    template.merge_from(other)
    numbered = [gap for gap in template.gaps
                if gap.get("kind") == "budget_exhausted"]
    assert len(numbered) == 2, numbered


# ============ 3. 队列挤出当时可见（close() 之前就断言） ============


def _eviction_worker(db):
    from scam.understanding_worker import UnderstandingWorker

    provider = _BlockingBoundary()
    worker = UnderstandingWorker(db, provider, model_ref="synthetic",
                                 max_queue=1)
    # 关键：非阻塞模式（满了按价值淘汰），并关掉空闲回补的干扰。
    # retry_max_attempts=0 让 _maybe_retry_missing 不提交任何回补任务
    # （尝试数 0 >= 上限 0 即跳过），否则空队列时的回补会抢占本用例要
    # 观察的唯一队列槽位，时序就不由本用例决定了。
    worker.block_when_full = False
    worker.retry_interval_s = 1000.0
    worker.retry_max_attempts = 0
    return worker, provider


def _submit(worker, event, camera, run, stamp, *, facts=()):
    frame = _frame(int(stamp) % 251)
    return worker.submit(event, frame, frames=[frame], observed_at=stamp,
                         stage="onset",
                         object_facts=facts,
                         source_frames=[_src(stamp, camera, run)])


def test_queue_eviction_is_visible_immediately(tmp_path):
    """真实 worker（max_queue=1，block_when_full=False）：首任务占住执行位后
    再提交更高价值事件，低价值事件被挤出——挤出**当时**账目就该可见。

    断言时机在 close() 之前：既读 worker 持有的真实账目对象，也主动保全后
    读库（events.payload.selection_ledger）。
    """
    db = str(tmp_path / "e.db")
    worker, provider = _eviction_worker(db)
    try:
        event_a, cam_a, run_a, t_a = _seed_event(db, index=1, t=1000.0)
        event_b, cam_b, run_b, t_b = _seed_event(db, index=2, t=1010.0)
        event_c, cam_c, run_c, t_c = _seed_event(db, index=3, t=1020.0)

        worker.start()
        # 首任务占住执行位（provider 第 1 次调用阻塞）
        assert _submit(worker, event_a, cam_a, run_a, t_a,
                       facts=("person",)) is True
        assert provider.entered.wait(10.0), "首任务没有进入模型调用"

        # 低价值（无对象事实）进队：value = 10*1 + 1 = 11
        assert _submit(worker, event_b, cam_b, run_b, t_b) is True
        # 更高价值（有对象事实）：value = 100 + 11，挤掉低价值者
        assert _submit(worker, event_c, cam_c, run_c, t_c,
                       facts=("person",)) is True

        status = worker.status()
        assert status["evicted"] >= 1, status

        # ---- close() 之前：真实账目对象 ----
        ledger_b = worker._ledger_for_event(event_b)
        assert ledger_b.evicted_materials >= 1, ledger_b.evicted_materials
        kinds = [gap.get("kind") for gap in ledger_b.gaps]
        assert "material_evicted_from_queue" in kinds, ledger_b.gaps
        gap = [g for g in ledger_b.gaps
               if g.get("kind") == "material_evicted_from_queue"][0]
        assert gap.get("detail", {}).get("stage") == "onset", gap
        live = ledger_b.as_dict()
        assert live["complete"] is False, live
        assert live["gaps"], live

        # ---- close() 之前：主动保全一次，读**入库**结果 ----
        assert worker._persist_ledger_now(event_b) is True
        stored = _event_payload(db, event_b).get("selection_ledger")
        assert isinstance(stored, dict), stored
        assert stored["evicted_materials"] >= 1, stored
        assert "material_evicted_from_queue" in [
            g.get("kind") for g in stored["gaps"]], stored["gaps"]
        assert stored["complete"] is False, stored

        # 被挤出的事件没有描述版本（它根本没被理解过）
        assert _versions(db, event_b) == [], _versions(db, event_b)
    finally:
        provider.gate.set()
        worker.close(timeout_s=10)


# ============ 4. 后续成功不得洗白 ============


def test_later_success_does_not_whitewash_eviction_gap(tmp_path):
    """承接 3：被挤出的事件随后被提升并理解成功，其最终落库 payload
    仍然 complete=False，且 material_evicted_from_queue gap 仍在。
    """
    db = str(tmp_path / "e.db")
    worker, provider = _eviction_worker(db)
    try:
        event_a, cam_a, run_a, t_a = _seed_event(db, index=1, t=1000.0)
        event_b, cam_b, run_b, t_b = _seed_event(db, index=2, t=1010.0)
        event_c, cam_c, run_c, t_c = _seed_event(db, index=3, t=1020.0)

        worker.start()
        assert _submit(worker, event_a, cam_a, run_a, t_a,
                       facts=("person",)) is True
        assert provider.entered.wait(10.0)
        assert _submit(worker, event_b, cam_b, run_b, t_b) is True
        assert _submit(worker, event_c, cam_c, run_c, t_c,
                       facts=("person",)) is True
        assert worker.status()["evicted"] >= 1, worker.status()

        # 挤出已发生（此时 B 还没被理解）
        ledger_b = worker._ledger_for_event(event_b)
        assert ledger_b.evicted_materials >= 1, ledger_b.evicted_materials

        # 放开闸门：A 完成 → B 被 _promote_deferred 提升 → 成功理解并落库
        provider.gate.set()
        assert _wait(lambda: bool(_versions(db, event_b))), (
            "被挤出的事件没有被后续处理：%r" % (worker.status(),))

        versions = _versions(db, event_b)
        selection = versions[-1][1].get("selection")
        assert isinstance(selection, dict), versions[-1]
        assert selection["complete"] is False, selection
        assert selection["evicted_materials"] >= 1, selection
        assert "material_evicted_from_queue" in [
            gap.get("kind") for gap in selection["gaps"]], selection["gaps"]
    finally:
        provider.gate.set()
        worker.close(drain_timeout_s=10, timeout_s=15)

    # close() 之后（账目已释放并落库）：仍然不得洗白
    final_versions = _versions(db, event_b)
    assert final_versions, "关闭后描述版本消失了"
    final_selection = final_versions[-1][1].get("selection")
    assert isinstance(final_selection, dict), final_versions[-1]
    assert final_selection["complete"] is False, final_selection
    assert "material_evicted_from_queue" in [
        gap.get("kind") for gap in final_selection["gaps"]], (
        final_selection["gaps"],)

    # 事件 payload 侧同样保留（事件作用域，非仅描述版本）
    stored = _event_payload(db, event_b).get("selection_ledger")
    if isinstance(stored, dict):
        assert stored["complete"] is False, stored
        assert "material_evicted_from_queue" in [
            gap.get("kind") for gap in stored["gaps"]], stored["gaps"]
