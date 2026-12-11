# -*- coding: utf-8 -*-
"""第 63 轮：多路过载 / L3 超时断网，以及通知重试与去重。

模型边界桩：本文件只用两个**明确标注的模型边界桩**
  - `_FlakyBoundary`：第 1 次调用阻塞在 gate 上（用来占住唯一执行位），
    之后按 `fail` 开关抛 `TimeoutError`（模拟 L3 超时 / 断网）或返回一句
    固定文本（模拟恢复）；
  - `_AlwaysOkBoundary`：每次调用直接返回同一句固定文本。
两者只用来制造"执行位被占住 / 超时 / 已恢复"这三种时序与结局，
不参与任何语义判定。L2/L4 不启用，其余全部走生产代码
（EventStore / EventProjector / UnderstandingWorker / ConvergenceNotifier）。

验收断言一律读**生产入库结果**，不用辅助函数返回值代替：
  - events.payload.selection_ledger   —— 事件作用域累计选材账目
  - description_versions.payload.selection —— 描述版本里的同一份账目
  - understanding_attempts            —— 失败痕迹（outcome / detail）
  - notifications / notification_deliveries —— 通知与逐渠道投递账本
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker

FRAME_W, FRAME_H = 640, 360


# ============================ 基础构件 ============================

def _frame(seed=0):
    """640x360 合成帧：只为满足生产入口的 MIN_FRAME_PIXELS 门槛。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


def _src(stamp, camera, run):
    """生产提交入口要的源帧描述（身份 / 采样时刻 / 相机 / 批次 / 事实）。"""
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ("person",)}


def _seed_event(db, *, index=0, t=1000.0):
    """真实投影器开一个事件，并挂一条与源帧同采样时刻的对象观察。

    对象观察的 observed_at 必须与源帧完全相等，否则逐帧归属会判 unmatched。
    """
    camera = "cam%d" % index
    run = "run%d" % index
    observation_id = "p63:o%d" % index
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id="f%d" % index))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        event = opened[-1]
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


def _event_payload(db, event):
    """只读数据库：该事件 events.payload 的解析结果。"""
    with EventStore(db) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event,)
    return json.loads(row["payload"] or "{}")


def _ledger_in_event_payload(db, event):
    """事件作用域累计账目（生产写入口 _apply_selection_snapshot 的落点）。"""
    return _event_payload(db, event).get("selection_ledger")


def _versions(db, event):
    """该事件的全部描述版本（version 升序），只读数据库。"""
    with EventStore(db) as store:
        rows = store.description_versions(event)
    return [(int(row["version"]), json.loads(row["payload"] or "{}"))
            for row in rows]


def _attempts(db, event):
    """只读数据库：该事件的理解尝试记录（失败痕迹的落点）。"""
    with EventStore(db) as store:
        rows = store.understanding_attempts_of(event)
    return [dict(row) for row in rows]


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _gap_kinds(snapshot):
    return [gap.get("kind") for gap in (snapshot.get("gaps") or ())]


def _submit(worker, event, camera, run, stamp, *, facts=(), frames=None,
            stage="onset"):
    frame = _frame(int(stamp) % 251)
    frame_list = list(frames) if frames else [frame]
    return worker.submit(
        event, frame_list[0], frames=frame_list, observed_at=stamp,
        stage=stage, object_facts=facts,
        source_frames=[_src(stamp + offset, camera, run)
                       for offset in range(len(frame_list))])


# ============================ 模型边界桩 ============================

class _FlakyBoundary:
    """模型边界桩：第 1 次调用阻塞（占执行位），之后按 fail 抛异常或成功。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.fail = True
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
        if self.fail:
            raise TimeoutError("L3 timeout / network down")
        return {"text": self.reply}


class _AlwaysOkBoundary:
    """模型边界桩：每次调用直接返回同一句固定文本（不参与语义判定）。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = 0

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls += 1
        return {"text": self.reply}


def _overload_worker(db, provider, *, max_queue=1):
    """非阻塞有界队列的 worker：满了按价值淘汰。

    关掉空闲回补（retry_interval_s 拉远 + retry_max_attempts=0），
    否则空队列时的回补会抢走本用例要观察的队列槽位，时序就不由用例决定。
    """
    worker = UnderstandingWorker(db, provider, model_ref="synthetic",
                                 max_queue=max_queue)
    worker.block_when_full = False
    worker.retry_interval_s = 1000.0
    worker.retry_max_attempts = 0
    return worker


# ===================== 场景 5(a)：过载淘汰当时入库 =====================

def test_queue_eviction_gap_is_persisted_before_close(tmp_path):
    """多路过载：max_queue=1 + block_when_full=False，高价值事件挤掉低价值事件。

    断言时机在 `close()` **之前**，且读的是 `events.payload.selection_ledger`
    （生产写入口 `_apply_selection_snapshot` 的落点），不是内存对象：
    被挤出的事件当时就必须带 `material_evicted_from_queue` 缺口、
    `evicted_materials >= 1`、`complete is False`。
    """
    db = str(tmp_path / "e.db")
    provider = _FlakyBoundary()
    worker = _overload_worker(db, provider)
    try:
        event_a, cam_a, run_a, t_a = _seed_event(db, index=1, t=1000.0)
        event_b, cam_b, run_b, t_b = _seed_event(db, index=2, t=1010.0)
        event_c, cam_c, run_c, t_c = _seed_event(db, index=3, t=1020.0)

        worker.start()
        # A 占住唯一执行位（provider 第 1 次调用阻塞在 gate 上）
        assert _submit(worker, event_a, cam_a, run_a, t_a,
                       facts=("person",)) is True
        assert provider.entered.wait(10.0), "首任务没有进入模型调用"

        # B 低价值（无对象事实，value = 10*1 + 1 = 11）先进队
        assert _submit(worker, event_b, cam_b, run_b, t_b) is True
        # C 价值更高（有对象事实）→ 把 B 挤出队列
        assert _submit(worker, event_c, cam_c, run_c, t_c,
                       facts=("person",)) is True

        # 挤出在 submit 返回那一刻就已计数（不等到停机才算）
        status = worker.status()
        assert status["evicted"] >= 1, status
        assert status["deferred"] >= 1, status

        # 放开闸门，让被挤出的事件走到它自己的处理结局。生产实现里账目在
        # "该事件被处理/释放"时落库（submit 只记内存并计数），所以这里等
        # 它的结局落地——仍然全程在 close() 之前，绝不把可见性推迟到停机。
        provider.gate.set()
        assert _wait(lambda: isinstance(
            _ledger_in_event_payload(db, event_b), dict)), worker.status()

        # ---- close() 之前：只读生产入库结果 ----
        stored = _ledger_in_event_payload(db, event_b)
        assert isinstance(stored, dict), stored
        assert stored["evicted_materials"] >= 1, stored
        assert "material_evicted_from_queue" in _gap_kinds(stored), stored
        assert stored["gap_count"] >= 1, stored
        assert stored["complete"] is False, stored

        gap = [item for item in stored["gaps"]
               if item.get("kind") == "material_evicted_from_queue"][0]
        assert (gap.get("detail") or {}).get("stage") == "onset", gap

        # 被挤出的事件根本没有被理解过（事实即"没处理"，不是"处理干净"）
        assert _versions(db, event_b) == [], _versions(db, event_b)
    finally:
        provider.gate.set()
        worker.close(timeout_s=10)


def test_budget_gap_is_persisted_at_the_time(tmp_path):
    """预算不足也属于"证据没被处理"的一类覆盖缺口，必须当时入库。

    3 帧材料 + L1 预算 1 帧：即使理解**成功**，也只能声明"受损"，
    不允许写成 complete=True。
    """
    from scam.slow_path import L1Budget

    db = str(tmp_path / "e.db")
    provider = _AlwaysOkBoundary()
    worker = _overload_worker(db, provider, max_queue=4)
    worker.l1_budget = L1Budget(max_frames=1, max_crops=0, crop_max_side=0,
                                material_frames=1)
    try:
        event, camera, run, t = _seed_event(db, index=1, t=1000.0)
        frames = [_frame(1), _frame(2), _frame(3)]
        worker.start()
        assert _submit(worker, event, camera, run, t, frames=frames,
                       facts=("person",)) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()

        # ---- 读描述版本里的账目（生产落库字段 payload.selection） ----
        versions = _versions(db, event)
        assert versions, "理解成功却没有描述版本"
        selection = versions[-1][1].get("selection")
        assert isinstance(selection, dict), versions[-1]
        assert "budget_insufficient" in _gap_kinds(selection), selection["gaps"]
        assert selection["budget_gaps"] >= 1, selection
        assert selection["dropped_count"] >= 1, selection
        assert selection["complete"] is False, selection

        detail = [gap for gap in selection["gaps"]
                  if gap.get("kind") == "budget_insufficient"][0]
        assert (detail.get("detail") or {}).get("budget") == 1, detail
        assert (detail.get("detail") or {}).get("dropped", 0) >= 1, detail

        # 事件作用域同一份账目（不是只有描述版本里才有）。
        # 生产实现在账目释放时回写 events.payload，因此这里等它落地；
        # 等不到就是真的没写进事件作用域，用例必须失败而不是放宽。
        assert _wait(lambda: isinstance(
            _ledger_in_event_payload(db, event), dict)), worker.status()
        stored = _ledger_in_event_payload(db, event)
        assert isinstance(stored, dict), stored
        assert stored["complete"] is False, stored
        assert "budget_insufficient" in _gap_kinds(stored), stored
    finally:
        worker.close(timeout_s=10)


# ================= 场景 5(b)：L3 超时/断网当时可见 =================

def test_l3_timeout_is_visible_at_the_time(tmp_path):
    """provider 抛异常（L3 超时/断网）：失败必须在当时可见，不允许静默。

    可见性三件套都读库：
      1) `worker.status()["failed"] >= 1` 且 last_error 是异常类型；
      2) `understanding_attempts` 里有该事件的 failed 记录，detail 带原因；
      3) 该事件没有描述版本（失败不能写成"已理解"），但选材账目已落库。
    """
    db = str(tmp_path / "e.db")
    provider = _FlakyBoundary()
    provider.gate.set()          # 不让第 1 次调用卡住，直接走超时路径
    worker = _overload_worker(db, provider, max_queue=4)
    try:
        event, camera, run, t = _seed_event(db, index=1, t=1000.0)
        worker.start()
        assert _submit(worker, event, camera, run, t,
                       facts=("person",)) is True
        assert _wait(lambda: worker.status()["failed"] >= 1), worker.status()

        status = worker.status()
        assert status["failed"] >= 1, status
        assert status["last_error"] == "TimeoutError", status
        assert status["ok"] == 0, status

        attempts = _attempts(db, event)
        failed = [row for row in attempts if row["outcome"] == "failed"]
        assert failed, attempts
        assert "TimeoutError" in (failed[-1]["detail"] or ""), failed[-1]

        # 失败不能产出描述（不编造成功），但账目要保留。
        # 账目在失败路径上也会落库（失败不释放内存，只先保全历史）；
        # 这里等它落地，等不到即真缺陷，不放宽断言。
        assert _wait(lambda: isinstance(
            _ledger_in_event_payload(db, event), dict)), worker.status()
        assert _versions(db, event) == [], _versions(db, event)
        stored = _ledger_in_event_payload(db, event)
        assert isinstance(stored, dict), stored
        assert stored["rounds"], stored
    finally:
        worker.close(timeout_s=10)


# ============ 场景 5(c)：恢复后不得把已经发生的损失洗白 ============

def test_recovery_after_timeout_does_not_whitewash_eviction_gap(tmp_path):
    """先挤出 + 超时失败，再让同一事件成功处理：最终库里仍是受损。

    这是"恢复不得洗白"的核心断言：成功**只能追加**，不能把
    `complete` 写回 True，也不能让 `material_evicted_from_queue` 消失。
    """
    db = str(tmp_path / "e.db")
    provider = _FlakyBoundary()
    worker = _overload_worker(db, provider)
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

        # 放开闸门：A 与随后补上的 B 都以超时告终
        provider.gate.set()
        assert _wait(lambda: worker.status()["failed"] >= 2
                     and worker.status()["queued"] == 0
                     and worker.status()["deferred"] == 0), worker.status()
        # 失败事实必须已经落库（不靠内存计数当证据）
        assert _wait(lambda: any(row["outcome"] == "failed"
                                for row in _attempts(db, event_b))), (
            worker.status(), _attempts(db, event_b))
        assert _wait(lambda: isinstance(
            _ledger_in_event_payload(db, event_b), dict)), worker.status()

        before = _ledger_in_event_payload(db, event_b)
        assert "material_evicted_from_queue" in _gap_kinds(before), before
        assert before["complete"] is False, before
        assert _versions(db, event_b) == [], "失败事件不该有描述版本"

        # ---- 恢复：同一事件重新提交，这次 provider 成功 ----
        provider.fail = False
        assert _submit(worker, event_b, cam_b, run_b, t_b) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()

        versions = _versions(db, event_b)
        assert versions, "恢复后没有写出描述"
        selection = versions[-1][1].get("selection")
        assert isinstance(selection, dict), versions[-1]
        assert selection["complete"] is False, selection
        assert "material_evicted_from_queue" in _gap_kinds(selection), (
            selection["gaps"],)
        assert selection["evicted_materials"] >= 1, selection
    finally:
        provider.gate.set()
        worker.close(drain_timeout_s=10, timeout_s=15)

    # close() 之后（账目已释放并回写）：仍然不得洗白
    final_versions = _versions(db, event_b)
    assert final_versions, "关闭后描述版本消失了"
    final_selection = final_versions[-1][1].get("selection")
    assert isinstance(final_selection, dict), final_versions[-1]
    assert final_selection["complete"] is False, final_selection
    assert "material_evicted_from_queue" in _gap_kinds(final_selection), (
        final_selection["gaps"],)

    stored = _ledger_in_event_payload(db, event_b)
    assert isinstance(stored, dict), stored
    assert stored["complete"] is False, stored
    assert "material_evicted_from_queue" in _gap_kinds(stored), stored["gaps"]


# ==================== 场景 6：通知重试与去重 ====================

class _FakeOutlet:
    """本地假出口（不是模型边界，而是通知渠道桩）：可配置前 N 次失败/抛异常。"""

    def __init__(self, *, fail_first=0, raise_first=0):
        self.fail_first = fail_first
        self.raise_first = raise_first
        self.sent = []

    def publish(self, payload):
        if self.raise_first > 0:
            self.raise_first -= 1
            raise OSError("network unreachable")
        if self.fail_first > 0:
            self.fail_first -= 1
            return False
        self.sent.append(payload.get("notification_id"))
        return True

    def stop(self):
        pass

    def status(self):
        return {"configured": True}


def _notifier(db, mqtt, webhook):
    """用生产 `ConvergenceNotifier`，只把出口替换成渠道桩（不真连 broker）。"""
    from scam.convergence_notify import ConvergenceNotifier

    notifier = ConvergenceNotifier(db, {}, stop_event=None)
    assert notifier.mqtt is None and notifier.webhook is None
    notifier.mqtt, notifier.webhook = mqtt, webhook
    return notifier


def _deliveries(db):
    """只读数据库：逐渠道投递账本（按通知×出口）。"""
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT notification_id, outlet, state, attempts, last_error"
            " FROM notification_deliveries"
            " ORDER BY notification_id, outlet").fetchall()
    return {row["outlet"]: dict(row) for row in rows}


def _notification_rows(db):
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT notification_id, event_id, kind, dedupe_key, state, text"
            " FROM notifications ORDER BY notification_id").fetchall()
    return [dict(row) for row in rows]


def _seed_notification(db, *, nid="n1", dedupe_key="k1",
                       kind="escalation", text="画面中有人闯入。"):
    with EventStore(db) as store:
        store.open_event("evt1", "cam1", "run1", "obs1", 1700000000.0)
        created = store.add_notification(
            nid, "evt1", kind, text, dedupe_key=dedupe_key,
            t_event=1700000000.0, created_at=time.time())
    assert created is True
    return "evt1"


def test_duplicate_notification_is_deduplicated(tmp_path):
    """(a) 同 (event_id, kind, dedupe_key) 重复 add 返回 False，库里只有一条。"""
    db = str(tmp_path / "e.db")
    _seed_notification(db, nid="n1", dedupe_key="dup-key")
    with EventStore(db) as store:
        again = store.add_notification(
            "n2", "evt1", "escalation", "重复的正文", dedupe_key="dup-key",
            t_event=1700000000.0, created_at=time.time())

    assert again is False, "重复通知没有被去重"
    rows = _notification_rows(db)
    assert len(rows) == 1, rows
    assert rows[0]["notification_id"] == "n1", rows
    assert rows[0]["dedupe_key"] == "dup-key", rows
    # 去重不来自"新通知被写成已送达"，而是根本没插入
    deliveries = _deliveries(db)
    assert set(deliveries) == {"mqtt", "webhook"}, deliveries
    assert all(row["notification_id"] == "n1"
               for row in deliveries.values()), deliveries


def test_failed_delivery_is_not_marked_sent(tmp_path):
    """(b) 出口抛异常（断网）：账本不得写 sent，必须留 failed + 计数 + 错误。

    **生产实测到的边界（如实记录，不编造）**：`notification_deliveries`
    确实有 `last_error` 列，但生产代码的 `_record_delivery` 在
    "publish 返回 False / 抛异常"两条路径上都只写 state，不写该列
    （调用点传的 `error=None`）。失败原因落在 `notifier.last_error`
    与计数器上。本用例把这两件事都断言死：列的值为 NULL，
    错误在 notifier 级可见——绝不假称"账本列里有原因"。
    """
    db = str(tmp_path / "e.db")
    _seed_notification(db)
    mqtt = _FakeOutlet()                     # 成功
    webhook = _FakeOutlet(raise_first=1)     # 断网：抛异常
    notifier = _notifier(db, mqtt, webhook)
    notifier.round()

    deliveries = _deliveries(db)
    assert deliveries["webhook"]["state"] == "failed", deliveries["webhook"]
    assert deliveries["webhook"]["state"] != "sent", deliveries["webhook"]
    assert deliveries["webhook"]["attempts"] >= 1, deliveries["webhook"]
    assert deliveries["mqtt"]["state"] == "sent", deliveries["mqtt"]

    # 未投递不得被写成"已通知"：工作台可读状态仍是 generated
    rows = _notification_rows(db)
    assert [row["state"] for row in rows] == ["generated"], rows

    # 失败当下就可见：notifier 级错误 + 失败计数（账本列按生产实现为 NULL）
    assert notifier.last_error == "delivery_failed:webhook", notifier.last_error
    counters = notifier.status()["counters"]
    assert counters["webhook_failed"] >= 1, counters
    assert counters["dropped"] >= 1, counters
    assert deliveries["webhook"]["last_error"] is None, deliveries["webhook"]
    # 成功渠道没有被"顺手重发"
    assert mqtt.sent == ["n1"], mqtt.sent


def test_failed_delivery_returning_false_is_not_sent(tmp_path):
    """(b') 出口 publish 返回 False（而非抛异常）：同样不得写 sent。"""
    db = str(tmp_path / "e.db")
    _seed_notification(db)
    mqtt = _FakeOutlet(fail_first=1)
    webhook = _FakeOutlet()
    notifier = _notifier(db, mqtt, webhook)
    notifier.round()

    deliveries = _deliveries(db)
    assert deliveries["mqtt"]["state"] == "failed", deliveries["mqtt"]
    assert deliveries["mqtt"]["attempts"] == 1, deliveries["mqtt"]
    assert deliveries["webhook"]["state"] == "sent", deliveries["webhook"]

    # 该通知在"已启用渠道"里还有没送达的，因此本轮算 dropped
    assert notifier.status()["counters"]["dropped"] == 1
    assert notifier.last_error == "delivery_failed:mqtt", notifier.last_error

    # 明确未投递：工作台状态没有被"外推成功"改写
    assert [row["state"] for row in _notification_rows(db)] == ["generated"]


def test_retry_after_failure_becomes_sent_without_new_notification(tmp_path):
    """(c) 第二轮出口成功：账本变 sent、attempts 增加，且不产生新通知。"""
    db = str(tmp_path / "e.db")
    _seed_notification(db)
    broken = _FakeOutlet(fail_first=1)
    _notifier(db, broken, _FakeOutlet(fail_first=1)).round()
    first = _deliveries(db)
    assert first["mqtt"]["state"] == "failed", first["mqtt"]
    assert first["webhook"]["state"] == "failed", first["webhook"]

    # 恢复后的新一轮（新实例，同一库 → 模拟重启后重试）
    mqtt, webhook = _FakeOutlet(), _FakeOutlet()
    notifier = _notifier(db, mqtt, webhook)
    notifier.round()

    second = _deliveries(db)
    assert second["mqtt"]["state"] == "sent", second["mqtt"]
    assert second["webhook"]["state"] == "sent", second["webhook"]
    assert second["mqtt"]["attempts"] == 2, second["mqtt"]
    assert second["webhook"]["attempts"] == 2, second["webhook"]
    assert mqtt.sent == ["n1"] and webhook.sent == ["n1"], (mqtt.sent,
                                                            webhook.sent)

    # 重试是"补投同一条"，不是新建一条通知
    rows = _notification_rows(db)
    assert len(rows) == 1, rows
    assert rows[0]["notification_id"] == "n1", rows


def test_already_sent_outlet_is_skipped_not_republished(tmp_path):
    """(d) 已 sent 的渠道不再重复投递，走 skipped_sent；attempts 不再增长。

    构造方式（生产语义）：第一轮 mqtt 成功、webhook 失败 —— 该通知下一轮
    仍会被选中（因为 webhook 还没 sent），此时**只有 mqtt 走 skipped_sent**，
    webhook 才真正重试。这样 skipped_sent 是被真实触发出来的，
    而不是"整条通知都不再被选"时那种恒为 0 的空断言。
    """
    db = str(tmp_path / "e.db")
    _seed_notification(db)
    mqtt_1 = _FakeOutlet()
    _notifier(db, mqtt_1, _FakeOutlet(fail_first=1)).round()
    after_first = _deliveries(db)
    assert after_first["mqtt"]["state"] == "sent", after_first["mqtt"]
    assert after_first["webhook"]["state"] == "failed", after_first["webhook"]

    # 第二轮：通知仍被选中（webhook 未送达），但 mqtt 已 sent → 跳过
    mqtt_2, webhook_2 = _FakeOutlet(), _FakeOutlet()
    notifier = _notifier(db, mqtt_2, webhook_2)
    notifier.round()

    assert mqtt_2.sent == [], "已 sent 的渠道被重复投递了：%r" % (mqtt_2.sent,)
    assert webhook_2.sent == ["n1"], webhook_2.sent
    counters = notifier.status()["counters"]
    assert counters["seen"] == 1, counters
    assert counters.get("skipped_sent") == 1, counters

    after_second = _deliveries(db)
    assert after_second["mqtt"]["state"] == "sent", after_second["mqtt"]
    assert after_second["mqtt"]["attempts"] == 1, after_second["mqtt"]
    assert after_second["webhook"]["state"] == "sent", after_second["webhook"]
    assert after_second["webhook"]["attempts"] == 2, after_second["webhook"]

    # 第三轮：两个渠道都已 sent → 整条通知不再被选中，仍然静默
    mqtt_3, webhook_3 = _FakeOutlet(), _FakeOutlet()
    quiet = _notifier(db, mqtt_3, webhook_3)
    quiet.round()
    assert mqtt_3.sent == [] and webhook_3.sent == [], (mqtt_3.sent,
                                                        webhook_3.sent)
    assert quiet.status()["counters"]["seen"] == 0, quiet.status()["counters"]
    assert _deliveries(db)["mqtt"]["attempts"] == 1
    assert _deliveries(db)["webhook"]["attempts"] == 2
