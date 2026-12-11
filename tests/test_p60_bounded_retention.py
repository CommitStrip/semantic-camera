"""第 60 轮线 C：有界材料保留（账目上限 / 先保全再淘汰 / 限制必须暴露）。

模型边界桩：本文件不调用任何真实模型。需要走真实提交路径的用例只给一个
固定回复的 provider 桩（`_BoundaryProvider`），它只返回一句静态文本，不参与
任何语义判定；L2/L4 也不启用。所有断言都落在**账目与落库记录**上，不依赖
模型输出质量。

证明目标（线 C）：
  1. 账目 rounds 有上限：超限折叠最旧记录，并在 gaps 里登记折叠，complete 不再为 True；
  2. 账目 dropped 有上限：同上（用配置触发真实折叠路径，不是伪造 gap）；
  3. 折叠后的账目可从库恢复：写进事件 payload → 读回 → 上限内、gaps 仍在、complete 仍 False；
  4. worker 级内存上限：MAX_EVENT_LEDGERS 生效，淘汰前先落库，被淘汰事件在库里仍有账目。

纪律：本文件是唯一新增文件，不修改 scam/ 与既有 tests/。行尾 LF、4 空格缩进。
"""

from __future__ import annotations

import json

import numpy as np

FRAME_W, FRAME_H = 32, 18


def _frame(seed=0):
    """一张极小的合成帧：只用于携带内容散列，不参与判读。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


class _BoundaryProvider:
    """模型边界桩：固定一句回复，不推理、不判读、不产生语义结论。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = 0

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls += 1
        return {"text": self.reply}


def _seed_event(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1"):
    """真实投影器开一个事件，并挂一条与源帧同采样时刻的对象观察。

    对象观察的 observed_at 必须与源帧完全相等，否则 L2 会判 skipped_no_boxes。
    这里只造事件与观察，不写任何描述——账目因此落在 events.payload 里。
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        event = opened[-1]
        observation_id = "obs:%s" % frame_id
        store.conn.execute(
            "insert into observations (observation_id, camera_id, run_id,"
            " frame_id, observed_at, time_kind, kind, object_ref, sub,"
            " payload, evidence_refs, received_at)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (observation_id, camera, run, frame_id, t, "host_receive",
             "object", "p1", 0,
             json.dumps({"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}),
             "[]", t))
        store.conn.execute(
            "insert into event_observations (event_id, observation_id,"
            " role, attached_at) values (?,?,?,?)",
            (event, observation_id, "member", t))
        store.conn.commit()
    return event


def _source_frames(base, count, *, camera="cam1", run="run1"):
    """生产提交入口要的源帧描述（身份、采样时刻、相机、批次、事实）。"""
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, base + i),
             "observed_at": base + i,
             "camera_id": camera, "run_id": run,
             "facts": (("%s×%d" % ("person", i + 1)),)}
            for i in range(count)]


def _records(count, base=1000.0):
    """逐帧材料记录：每帧事实不同，真实选帧器因此会产生进入/离开类转折。"""
    from scam.l1_material import FrameFact

    return [FrameFact(
        _frame(i),
        frame_id="frame:cam1:run1:%.3f" % (base + i),
        observed_at=base + i,
        facts=("person×%d" % (i + 1),),
        motion=0.1,
        camera_id="cam1", run_id="run1")
        for i in range(count)]


def _real_report(limit=4, count=4, stage="onset"):
    """用**真实**选帧器产出一轮 report（不手写账目字段）。"""
    from scam.understanding_worker import UnderstandingWorker

    kept, report = UnderstandingWorker._select_frame_facts(
        _records(count), [], limit=limit, stage=stage, keep_report=True)
    assert report, "真实选帧器没有返回账目"
    return kept, report


def _event_payload(db, event_id):
    from scam.event_store import EventStore

    with EventStore(db) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event_id,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event_id,)
    return json.loads(row["payload"] or "{}")


def _gap_kinds(ledger_dict):
    return [gap.get("kind") for gap in ledger_dict.get("gaps") or ()]


def _folded_detail(ledger_dict, kind):
    for gap in ledger_dict.get("gaps") or ():
        if gap.get("kind") == kind:
            return gap.get("detail") or {}
    return None


# ============ 1. rounds 上限：折叠最旧、登记缺口、complete 变 False ============


def test_rounds_are_bounded_and_folding_is_exposed(tmp_path):
    """连续 65 轮真实选材：rounds 不超过 MAX_ROUNDS，且折叠被登记为 gap。

    断言三段证据：
      - 内存端：len(rounds) <= MAX_ROUNDS，只剩最近若干轮；
      - 限制被暴露：gaps 出现 ledger_rounds_folded 且 detail["folded"] > 0；
      - 不静默：gap_count 由 0 增加，as_dict()["complete"] is False。
    """
    from scam.l1_material import SelectionLedger

    ledger = SelectionLedger()
    limit = SelectionLedger.MAX_ROUNDS
    assert limit >= 2, "MAX_ROUNDS 必须是一个真实上限：%r" % (limit,)

    # 先跑满上限：此时不应折叠，账目仍可声称完整。
    for index in range(limit):
        kept, report = _real_report(stage="r%03d" % index)
        ledger.record(stage="r%03d" % index, report=report,
                      kept_frames=kept)
    before = ledger.as_dict()
    assert len(before["rounds"]) == limit, len(before["rounds"])
    assert before["gap_count"] == 0, before["gaps"]
    assert before["complete"] is True, before

    # 再超出 3 轮：必须折叠最旧记录并登记缺口。
    for index in range(limit, limit + 3):
        kept, report = _real_report(stage="r%03d" % index)
        ledger.record(stage="r%03d" % index, report=report,
                      kept_frames=kept)

    after = ledger.as_dict()
    assert len(ledger.rounds) <= limit, len(ledger.rounds)
    assert len(after["rounds"]) <= limit, len(after["rounds"])
    # 折叠的是**最旧**的：最新一轮还在，最旧那几轮已被折叠掉。
    assert after["rounds"][-1]["stage"] == "r%03d" % (limit + 2)
    assert after["rounds"][0]["stage"] != "r000", after["rounds"][0]
    # 限制被暴露：折叠次数如实出现在 gaps 里。
    assert "ledger_rounds_folded" in _gap_kinds(after), after["gaps"]
    detail = _folded_detail(after, "ledger_rounds_folded")
    assert detail is not None and detail.get("folded", 0) > 0, detail
    assert detail.get("limit") == limit, detail
    # 每次 record() 都会执行一次折叠，因此是 3 条各折叠 1 轮的缺口；
    # 报告要求的是"折叠量被如实暴露"，不是"合并成一条"。
    folded_total = sum(
        (gap.get("detail") or {}).get("folded", 0)
        for gap in after["gaps"]
        if gap.get("kind") == "ledger_rounds_folded")
    assert folded_total == 3, (folded_total, after["gaps"])
    for gap in after["gaps"]:
        if gap.get("kind") == "ledger_rounds_folded":
            assert (gap.get("detail") or {}).get("folded", 0) > 0, gap
    # 不静默：计数增加，且不再声称完整（折叠过就不是干净完整）。
    assert after["gap_count"] > before["gap_count"], (
        before["gap_count"], after["gap_count"])
    assert after["complete"] is False, after


# ============ 2. dropped 上限：用配置触发真实折叠路径 ============


def test_dropped_are_bounded_and_folding_is_exposed(tmp_path):
    """把 MAX_DROPPED 调小以**触发真实折叠路径**（不是伪造 gap）。

    做法说明：折叠逻辑本身只在 len(dropped) > MAX_DROPPED 时执行，生产默认
    256 条在单测里要么太慢、要么要造超大事件。这里临时把该配置改成 8，
    让**真实** `record() -> _trim_lists()` 走一遍折叠，并在 finally 恢复原值。
    每轮 dropped 由真实选帧器（budget=1、12 帧）产生，不是手写。
    """
    from scam.l1_material import SelectionLedger

    original = SelectionLedger.MAX_DROPPED
    try:
        SelectionLedger.MAX_DROPPED = 8
        ledger = SelectionLedger()
        produced = 0
        for index in range(3):
            kept, report = _real_report(limit=1, count=12,
                                        stage="d%d" % index)
            assert len(report["dropped"]) > SelectionLedger.MAX_DROPPED, (
                "单轮淘汰条数必须超过上限才能触发折叠：%d"
                % len(report["dropped"]))
            produced += len(report["dropped"])
            ledger.record(stage="d%d" % index, report=report,
                          kept_frames=kept)

        snapshot = ledger.as_dict()
        # 内存端：dropped 已被有界保留。
        assert len(ledger.dropped) <= SelectionLedger.MAX_DROPPED, (
            len(ledger.dropped), SelectionLedger.MAX_DROPPED)
        assert snapshot["dropped_count"] == len(ledger.dropped)
        assert snapshot["dropped_count"] <= 8, snapshot["dropped_count"]
        # 限制被暴露：折叠登记在 gaps，且 limit 就是本轮生效的配置。
        assert "ledger_dropped_folded" in _gap_kinds(snapshot), (
            snapshot["gaps"])
        detail = _folded_detail(snapshot, "ledger_dropped_folded")
        assert detail is not None and detail.get("folded", 0) > 0, detail
        assert detail.get("limit") == 8, detail
        # 折叠量必须如实累计（不被合并、不被静默丢弃）。
        folded_total = sum(
            (gap.get("detail") or {}).get("folded", 0)
            for gap in snapshot["gaps"]
            if gap.get("kind") == "ledger_dropped_folded")
        # 折叠量 == 真实产生的淘汰条数 - 内存里剩下的条数（一条不少也不多）。
        excess = produced - len(ledger.dropped)
        assert folded_total == excess, (folded_total, excess, snapshot["gaps"])
        assert snapshot["gap_count"] >= 1, snapshot["gap_count"]
        assert snapshot["complete"] is False, snapshot
    finally:
        SelectionLedger.MAX_DROPPED = original

    # 配置已恢复：断言没有把全局状态改坏（不静默污染其他用例）。
    assert SelectionLedger.MAX_DROPPED == original, SelectionLedger.MAX_DROPPED


# ============ 3. 折叠后的账目可从库恢复（先保全再释放） ============


def test_folded_ledger_is_recoverable_from_event_payload(tmp_path):
    """折叠过的账目写进事件 payload，读回来仍在上限内、gaps 与 complete 一致。

    这就是"内存释放 ≠ 事件历史消失"的落库侧证据：释放前先保全，恢复时只读库。
    """
    from scam.event_store import EventStore
    from scam.l1_material import SelectionLedger

    db = str(tmp_path / "e.db")
    event = _seed_event(db)

    original = SelectionLedger.MAX_DROPPED
    try:
        SelectionLedger.MAX_DROPPED = 8
        ledger = SelectionLedger()
        # 同时制造两类折叠：rounds 超限 + dropped 超限。
        for index in range(SelectionLedger.MAX_ROUNDS + 2):
            kept, report = _real_report(limit=1, count=12,
                                        stage="x%03d" % index)
            ledger.record(stage="x%03d" % index, report=report,
                          kept_frames=kept)
        written = ledger.as_dict()
    finally:
        SelectionLedger.MAX_DROPPED = original

    assert "ledger_rounds_folded" in _gap_kinds(written), written["gaps"]
    assert "ledger_dropped_folded" in _gap_kinds(written), written["gaps"]
    assert written["complete"] is False, written

    # 落库：没有 description 时账目落在 events.payload.selection_ledger。
    with EventStore(db) as store:
        assert not store.description_versions(event), (
            "这个用例的事件不应有描述（账目要落在事件 payload）")
        assert store.merge_event_payload(
            event, {"selection_ledger": written}) is True

    on_disk = _event_payload(db, event)["selection_ledger"]
    assert on_disk["dropped_count"] == written["dropped_count"], (
        written["dropped_count"], on_disk["dropped_count"])
    assert on_disk["gap_count"] == written["gap_count"], (
        written["gap_count"], on_disk["gap_count"])
    assert on_disk["complete"] is False, on_disk

    # 恢复端：上限内、gaps 带回来、complete 仍为 False。
    restored = SelectionLedger.from_dict(on_disk)
    assert restored is not None, "落库账目无法恢复"
    restored_dict = restored.as_dict()
    assert len(restored.rounds) <= SelectionLedger.MAX_ROUNDS, (
        len(restored.rounds), SelectionLedger.MAX_ROUNDS)
    assert len(restored.dropped) <= original, (
        len(restored.dropped), original)
    assert _gap_kinds(restored_dict) == _gap_kinds(written), (
        restored_dict["gaps"], written["gaps"])
    assert restored_dict["gap_count"] == written["gap_count"]
    assert restored_dict["complete"] is False, restored_dict
    assert restored.damage is None, "本例不应有 damage（区分两类标记）"

    # worker 的恢复入口也必须只读库、不洗掉历史。
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(db, _BoundaryProvider(),
                                 model_ref="synthetic")
    recovered = worker._ledger_for_event(event)
    recovered_dict = recovered.as_dict()
    assert len(recovered.dropped) == len(restored.dropped), (
        len(recovered.dropped), len(restored.dropped))
    assert recovered_dict["gap_count"] == written["gap_count"]
    assert recovered_dict["complete"] is False, recovered_dict


# ============ 4. worker 级内存上限：先保全再淘汰 ============


def test_worker_ledger_memory_is_bounded_and_persists_before_release(tmp_path):
    """MAX_EVENT_LEDGERS 生效：超限时只淘汰无在途引用的账目，且先落库。

    证据分两端：
      内存端：len(_event_ledgers) <= MAX_EVENT_LEDGERS；被引用的事件不淘汰；
      库端  ：被淘汰事件在 events.payload 里留有 selection_ledger（不是丢失）。
    """
    from scam.understanding_worker import UnderstandingWorker

    db = str(tmp_path / "e.db")
    worker = UnderstandingWorker(db, _BoundaryProvider(),
                                 model_ref="synthetic")
    # 上限本身必须是可核对的真实配置（不是"没有上限"）。
    assert hasattr(worker, "MAX_EVENT_LEDGERS"), "缺少内存上限配置"
    assert isinstance(worker.MAX_EVENT_LEDGERS, int)
    assert worker.MAX_EVENT_LEDGERS >= 1, worker.MAX_EVENT_LEDGERS

    events = [_seed_event(db, camera="c%d" % index, run="r%d" % index,
                          t=1000.0 + index, frame_id="f%d" % index)
              for index in range(7)]

    def _fake_report(count=3):
        # 只用固定淘汰记录填充账目，避免每个事件都跑一次真实选材；
        # 账目结构由真实 report 的形状给出（字段与 selector.report() 一致）。
        return {"budget": 1, "n_seen": 4, "n_kept": 1, "complete": False,
                "overwritten": False, "kept": [],
                "dropped": [{"reason": "budget_exhausted",
                             "frame": {"frame_id": "f%d" % i,
                                       "observed_at": 1000.0 + i}}
                            for i in range(count)]}

    for event in events:
        ledger = worker._ledger_for_event(event)
        worker._ledger_append(event, ledger, stage="onset",
                              report=_fake_report(), kept_frames=[])
    assert len(worker._event_ledgers) == len(events), (
        len(worker._event_ledgers), len(events))
    # 落库前：库里还没有账目（证明后面确实是"先保全再淘汰"）。
    for event in events:
        assert not _event_payload(db, event).get("selection_ledger"), (
            "构造阶段不应已经落库：%r" % (event,))

    worker.MAX_EVENT_LEDGERS = 3
    protected = events[0]
    worker._retain_ledger(protected)   # 模拟在途：不得淘汰
    worker._trim_ledgers()

    # 内存端：有界，且在途账目被保护。
    assert len(worker._event_ledgers) <= worker.MAX_EVENT_LEDGERS, (
        len(worker._event_ledgers), worker.MAX_EVENT_LEDGERS)
    assert protected in worker._event_ledgers, (
        "在途引用的账目被淘汰了：%r" % (list(worker._event_ledgers),))

    released = [event for event in events
                if event not in worker._event_ledgers]
    assert len(released) == len(events) - worker.MAX_EVENT_LEDGERS, (
        len(released), len(events), worker.MAX_EVENT_LEDGERS)
    assert released, "没有触发淘汰，本用例未验证到上限"

    # 已经在上限内时再调一次：不应再动内存（不是每次都无差别清一批）。
    under_limit = set(worker._event_ledgers)
    worker._trim_ledgers()
    assert set(worker._event_ledgers) == under_limit, (
        "未超限时不应淘汰：%r -> %r"
        % (under_limit, set(worker._event_ledgers)))

    # 库端：每个被淘汰事件都已保全（payload.selection_ledger），且不是"干净完整"。
    for event in released:
        payload = _event_payload(db, event)
        stored = payload.get("selection_ledger")
        assert stored, "淘汰前没有落库：%r" % (event,)
        assert stored["dropped_count"] == 3, stored["dropped_count"]
        assert stored["complete"] is False, stored
        assert stored["gaps"] == [], stored["gaps"]  # 本例无缺口，只有正常淘汰

    # 被淘汰的账目仍可**从库恢复**：释放是内存回收，不是历史删除。
    worker._ledger_refs.clear()
    recovered = worker._ledger_for_event(released[0])
    assert len(recovered.dropped) == 3, len(recovered.dropped)
    assert recovered.as_dict()["complete"] is False
    assert recovered.as_dict()["gaps"] == [], recovered.as_dict()["gaps"]
    # 恢复会重新占用内存槽位；再次超限时按同一规则（先保全再淘汰）收敛。
    worker._trim_ledgers()
    assert len(worker._event_ledgers) <= worker.MAX_EVENT_LEDGERS, (
        len(worker._event_ledgers), worker.MAX_EVENT_LEDGERS)
