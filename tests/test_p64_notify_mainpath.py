"""P64 通知主路径库证：事件关闭 → 自动生成 → 自动投递。

只读确认过生产代码（scam/nvr_runtime.py / understanding_worker.py /
convergence_notify.py / event_store.py）后的结论，本用例按它固定真实链路：

  1) 事件打开：_learn_and_notify -> _notify_initial 写 initial_fact
     通知（dedupe_key="initial"），与事件同一事务落库。
  2) 事件关闭：ConvergenceRuntime.stop() 先调 projector.shutdown() 闭合
     开放事件，再对每条 closed 决策调 _submit_understanding_on_close()
     补投 close 阶段理解；理解成功后 UnderstandingWorker._notify_attention
     写 semantic_update 通知（dedupe_key="attention:<level>"）。
     **关闭本身不写"第二条关闭通知"**——关闭路径的自动产出就是由
     close 阶段理解驱动的关注提醒（有增强链时另有 L4 通知）。
  3) 投递：ConvergenceNotifier.round() 扫 notifications 表，逐渠道写
     notification_deliveries（sent / failed），且**不改写**
     notifications.state（工作台可读状态与外推账本解耦，第 29 轮契约）。

为什么用停机路径构造关闭：它和生产停机时做的事逐行一致（shutdown() ->
逐条 closed 决策补投理解），但**不依赖 tick 与帧到达的相对时序**。
改用静默 tick 闭合会引入竞态（close 提交可能并进尚未开始的 onset 调用），
那测出来的是时序巧合，不是主路径。

模型边界桩：_Provider 是理解模型桩、_FakeOutlet 是通知渠道桩、
_Adapter 是观察源桩。ConvergenceRuntime / UnderstandingWorker /
ConvergenceNotifier / EventStore / EventProjector 全部按生产代码原样运行。
所有断言读生产入库结果（notifications / notification_deliveries /
description_versions.payload / events），不以辅助函数返回值代替入库。
"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.convergence_notify import ConvergenceNotifier
from scam.event_store import EventStore
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime


#: 合法通知类型（与 event_store.add_notification 的白名单一致；
#: notifications 表另有 CHECK 子句兜底）。
LEGAL_KINDS = ("initial_fact", "escalation", "semantic_update")


def _reply(attend, level, desc="画面中有一名人员靠近门口",
           people="1人，站着", category="财产"):
    """模型边界桩的回复正文（严格按 semantic_policy 的输出契约分行）。"""
    return ("描述：%s\n对象：%s\n关系：无\n关注：%s\n等级：%s\n"
            "类别：%s\n依据：画面中可见\n不确定：无"
            % (desc, people, attend, level, category))


#: 模型说“不用关注”时的回复：把关闭前的通知压到只剩 initial_fact，
#: 于是关闭后出现的 semantic_update 只可能来自 close 阶段的自动生成。
_QUIET_REPLY = _reply("否", "提示", desc="画面上空无一人", people="无人",
                      category="其他")


class _Adapter:
    """观察源边界桩：只在 active 窗口内产出 motion 观察，其余帧只有画面。"""

    run_id = "run1"

    def __init__(self, *, active=(2, 4), total=8):
        self.n = 0
        self.active = active
        self.total = total
        self.exhausted = False

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            self.exhausted = True
            time.sleep(0.02)
            return False, None, [], None
        observations = []
        if self.active[0] <= self.n <= self.active[1]:
            observations = [Observation.build(
                camera_id="cam1", run_id="run1", kind="motion",
                observed_at=1000.0 + self.n * 0.1,
                frame_id="f%d" % self.n)]
        # 灰度值取模保证落在 uint8 内（不会溢出成负数）。
        frame = np.full((360, 640, 3), (10 * self.n) % 240, np.uint8)
        return True, frame, observations, 1000.0 + self.n * 0.1

    def close(self):
        pass


class _Provider:
    """理解模型边界桩：按顺序吐出预置回复，用尽后一律回“不用关注”。"""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.calls = []

    def understand_frames(self, prompt, frames, meta):
        self.calls.append(len(frames))
        text = self.replies.pop(0) if self.replies else _QUIET_REPLY
        return {"text": text}


class _FakeOutlet:
    """通知渠道边界桩（不是模型；MQTT/webhook 的本地替身）。"""

    def __init__(self, *, ok=True, raise_first=0):
        self.ok = ok
        self.raise_first = raise_first
        self.sent = []
        self.stopped = False

    def publish(self, payload):
        if self.raise_first > 0:
            self.raise_first -= 1
            raise OSError("network unreachable")
        if not self.ok:
            return False
        self.sent.append(payload.get("notification_id"))
        return True

    def stop(self):
        self.stopped = True

    def status(self):
        return {"configured": True, "ok": self.ok}


def _wait(predicate, timeout=25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:                       # noqa: BLE001
            pass
        time.sleep(0.02)
    return False


def _start(tmp_path, replies, *, policy=None, active=(2, 4), total=8,
           clock_at=1000.0):
    """按生产装配起一个运行时；返回 (runtime, provider, db_path, adapter)。

    时钟固定在观察时间轴上：若把“现在”设得远晚于 t_last，生产 tick 会
    立刻以 quiesce_timeout 闭合事件，关闭时机就由时序决定了。
    """
    db_path = str(tmp_path / "events-v3.db")
    provider = _Provider(replies)
    adapter = _Adapter(active=active, total=total)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=db_path,
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider,
        understanding_model_ref="stub",
        policy=policy,
        # 静默窗设得足够大：本进程内不靠 tick 闭合，关闭一律由生产停机
        # 路径（shutdown -> 逐条补投理解）触发，时序确定。
        quiesce_s=3600.0,
        merge_gap_s=10.0,
        clock=lambda: clock_at)
    runtime.start()
    return runtime, provider, db_path, adapter


def _notifications(db_path):
    """生产入库结果：notifications 表全部行（按创建时间）。"""
    with EventStore(db_path) as store:
        rows = store.conn.execute(
            "SELECT notification_id, event_id, kind, dedupe_key, channel,"
            " state, text, payload, created_at, acknowledged_at"
            " FROM notifications ORDER BY created_at, notification_id"
        ).fetchall()
    return [dict(row) for row in rows]


def _payload_of(row):
    raw = row.get("payload")
    return json.loads(raw) if raw else {}


def _deliveries(db_path):
    """生产入库结果：逐渠道投递账本。"""
    with EventStore(db_path) as store:
        rows = store.conn.execute(
            "SELECT notification_id, outlet, state, attempts, last_error"
            " FROM notification_deliveries"
            " ORDER BY notification_id, outlet").fetchall()
    return [dict(row) for row in rows]


def _delivery_index(db_path):
    """{(notification_id, outlet): row}——账本按 通知x渠道 唯一。"""
    return {(row["notification_id"], row["outlet"]): row
            for row in _deliveries(db_path)}


def _description_stages(db_path):
    """description_versions.payload.stage 序列（生产落库的分阶段描述）。"""
    with EventStore(db_path) as store:
        rows = store.conn.execute(
            "SELECT description_id, payload FROM description_versions"
            " ORDER BY event_id, version").fetchall()
    return [(row["description_id"],
             (json.loads(row["payload"]) or {}).get("stage"))
            for row in rows]


def _event_row(db_path, event_id):
    with EventStore(db_path) as store:
        return dict(store.get_event(event_id))


def _notifier(db_path, mqtt, webhook):
    """生产 ConvergenceNotifier，仅把出口换成渠道桩（不真连 broker）。"""
    notifier = ConvergenceNotifier(db_path, {}, stop_event=None)
    assert notifier.mqtt is None and notifier.webhook is None
    notifier.mqtt, notifier.webhook = mqtt, webhook
    return notifier


def _await_open(runtime, adapter):
    """等事件打开、初始提醒落库、onset 理解完成、观察源产出完。"""
    assert _wait(lambda: len(runtime.store.list_open_events()) > 0), (
        "没有建立事件；errors=%s" % (runtime.status()["errors"][:5],))
    # 初始提醒与事件同一事务落库：事件可见时提醒必然已在（不留空窗）。
    assert _wait(lambda: len(_notifications(runtime.store.path)) > 0), (
        "事件已可见但 initial_fact 未落库")
    assert _wait(lambda: runtime.understanding.status()["ok"] >= 1), (
        "onset 理解未完成；stats=%s" % (runtime.understanding.status(),))
    assert _wait(lambda: adapter.exhausted), "观察源没有按时产出完"
    return runtime.store.list_open_events()[0]["event_id"]


def _close_via_production(runtime, event_id, *, now=1000.8):
    """用生产停机路径闭合事件（shutdown -> 逐条 closed 决策补投 close 理解）。

    与 ConvergenceRuntime.stop() 中间那段逐行一致，但不关库，便于同一
    库上继续做“再投一次 close”的对照。
    """
    with runtime._project_lock:
        decisions = runtime.projector.shutdown(camera_ids=["cam1"]) or ()
    closed = [d.event_id for d in decisions
              if getattr(d, "action", None) == "closed"]
    assert event_id in closed, (event_id, closed)
    assert runtime._submit_understanding_on_close(
        "cam1", event_id, now) is True
    assert _wait(
        lambda: runtime.understanding.status()["ok"] >= 2), (
        "close 阶段理解未完成；stats=%s；errors=%s"
        % (runtime.understanding.status(), runtime.status()["errors"][-4:]))


def _stop_and_close(runtime):
    """走**公共入口** runtime.stop() 完成关闭。

    stop() 内部就是生产停机的全部动作：停采集/检测线程 -> 关出口 ->
    projector.shutdown() 闭合开放事件 -> 逐条 closed 决策补投 close 阶段
    理解 -> 有界等理解队列排空 -> 关库。这里用它而不是手写中间步骤，
    是为了让“关闭”这件事由生产唯一入口负责。
    """
    alive = runtime.stop()
    assert alive == [], "停机后仍有线程存活：%s" % (alive,)


# ==================== 一、主路径是否存在自动生成 ====================

def test_close_path_generates_notification_into_db(tmp_path):
    """事件关闭 → 自动生成通知：库里有行，且来源确实是 close 阶段。

    证据链全部取自生产入库结果：
      - notifications 有 initial_fact（打开时）与 semantic_update（关闭时）；
      - semantic_update 的 payload.description_id 指向一版 stage=close
        的描述——证明它由关闭路径产出，不是打开时那条的重复；
      - kind 合法、dedupe_key 非空（去重键生效的前提）。

    关闭前模型一律回“不用关注”，因此关闭后出现的 semantic_update 只可能
    来自 close 阶段理解。
    """
    runtime, provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "紧急")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
    finally:
        _stop_and_close(runtime)

    event = _event_row(db_path, event_id)
    assert event["state"] == "closed", event
    assert event["end_reason"] == "shutdown", event

    stages = _description_stages(db_path)
    assert [stage for _did, stage in stages] == ["onset", "close"], (
        "关闭阶段理解没有落库：%s" % (stages,))

    rows = _notifications(db_path)
    kinds = [row["kind"] for row in rows]
    assert all(kind in LEGAL_KINDS for kind in kinds), kinds
    assert kinds.count("initial_fact") == 1, rows
    semantic = [row for row in rows if row["kind"] == "semantic_update"]
    assert len(semantic) == 1, (
        "关闭后应恰好一条关注提醒（关闭前模型说不用关注）：%s" % (rows,))

    attention = semantic[0]
    assert attention["event_id"] == event_id
    assert attention["dedupe_key"] == "attention:urgent", attention
    assert attention["notification_id"].startswith("attention:%s:" % event_id)
    payload = _payload_of(attention)
    assert payload.get("source") == "understanding", payload
    assert payload["attention"]["level"] == "urgent", payload
    assert payload["attention"]["attend"] is True, payload
    # 来源指针对准 close 阶段那一版描述：这是“关闭触发”的硬证据。
    assert payload["description_id"] == stages[-1][0], (payload, stages)
    # 关闭阶段确实调了模型（2 次：onset + close），不是复用打开时的结果。
    assert provider.calls == [2, 2], provider.calls
    # 工作台可读状态：刚写入就是 generated（同表 CHECK 只允许三种值）。
    assert attention["state"] == "generated", attention


def test_no_policy_means_close_produces_no_attention_notification(tmp_path):
    """边界：没有分层策略时关闭只跑描述，不会自动生成关注提醒。

    如实固定当前行为——「关闭 → 自动生成通知」依赖理解产物里的关注
    判断；关掉策略插件就只有事实描述，不应假装仍然闭环。
    """
    runtime, provider, db_path, adapter = _start(
        tmp_path, [_reply("是", "紧急"), _reply("是", "紧急")], policy=None)
    try:
        event_id = _await_open(runtime, adapter)
        _close_via_production(runtime, event_id)
    finally:
        runtime.stop()

    assert _event_row(db_path, event_id)["state"] == "closed"
    stages = [stage for _did, stage in _description_stages(db_path)]
    assert stages == ["onset", "close"], stages
    rows = _notifications(db_path)
    assert [row["kind"] for row in rows] == ["initial_fact"], rows
    # close 阶段仍然调了模型（描述照写），只是没有关注判断产出。
    assert provider.calls == [2, 2], provider.calls


def test_close_without_post_frame_generates_no_new_notification(tmp_path):
    """边界：没有闭合之后的帧就不投 close 理解，也不伪造通知。

    生产规则是“没有后帧就不投递，不拿旧帧冒充后帧”。构造方式：观察一直
    持续到源的最后一帧（active 覆盖到 total），帧环最新帧**正好是**事件
    最后一帧，因而不存在后帧。此时 close 阶段不写描述、不新增通知。
    """
    runtime, provider, db_path, adapter = _start(
        tmp_path, [_reply("是", "紧急"), _reply("是", "紧急")],
        policy={"role": "guard"}, active=(2, 8), total=8)
    try:
        event_id = _await_open(runtime, adapter)
        event = runtime.store.get_event(event_id)
        latest = runtime.frames.ring("cam1").latest()
        assert latest is not None
        # 本用例前提：环里最新帧就是事件最后一帧（没有后帧）。
        assert latest[0] <= float(event["t_last"]), (
            "本用例前提是没有晚于事件最后一帧的帧：%s vs %s"
            % (latest[0], event["t_last"]))
        before = [row["notification_id"] for row in _notifications(db_path)]
        # 生产关闭路径明确返回 False（没有后帧就不投递）。
        assert runtime._submit_understanding_on_close(
            "cam1", event_id, 1000.8) is False
        time.sleep(0.3)
    finally:
        runtime.stop()

    stages = [stage for _did, stage in _description_stages(db_path)]
    assert stages == ["onset"], "没有后帧却写了 close 描述：%s" % (stages,)
    after = [row["notification_id"] for row in _notifications(db_path)]
    assert after == before, (
        "没有后帧却在关闭时新增了通知：%s -> %s" % (before, after))
    assert provider.calls == [2], provider.calls


# ==================== 二、去重键在主路径上真的生效 ====================

def test_duplicate_close_does_not_create_second_notification(tmp_path):
    """重复关闭不产生第二条：生产 close_event 幂等，库里通知数不变。"""
    runtime, _provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "紧急")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
    finally:
        _stop_and_close(runtime)

    before = _notifications(db_path)
    with EventStore(db_path) as store:
        event = store.get_event(event_id)
        # 生产关闭入口：已闭合的事件再关一次返回 False，行不变。
        assert store.close_event(event_id, event["t_last"],
                                 "shutdown") is False
        assert store.get_event(event_id)["state"] == "closed"
    after = _notifications(db_path)
    assert [row["notification_id"] for row in after] == [
        row["notification_id"] for row in before]
    attention = [row for row in after if row["kind"] == "semantic_update"]
    assert len(attention) == 1, after


def test_same_level_close_understanding_does_not_duplicate(tmp_path):
    """同一等级重复走关闭路径：仍只有一条关注提醒（dedupe_key 生效）。

    关闭路径会被投递两次以上（tick 闭合、停机补投、理解重试）。
    生产用 (event_id, kind, dedupe_key) 的唯一约束兜住，不允许多出一条。
    """
    runtime, provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "紧急")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
        _close_via_production(runtime, event_id)
        first = [row for row in _notifications(db_path)
                 if row["kind"] == "semantic_update"]
        assert len(first) == 1, first

        # 再来一帧（晚于事件最后一帧），生产关闭路径再投一次 close 理解。
        event = runtime.store.get_event(event_id)
        runtime.frames.ring("cam1").push(
            np.full((360, 640, 3), 210, np.uint8), event["t_last"] + 100.0)
        provider.replies = [_reply("是", "紧急")]
        before_ok = runtime.understanding.status()["ok"]
        assert runtime._submit_understanding_on_close(
            "cam1", event_id, event["t_last"] + 100.0) is True
        assert _wait(lambda: runtime.understanding.status()["ok"] > before_ok)
        time.sleep(0.3)
    finally:
        runtime.stop()

    rows = _notifications(db_path)
    same_level = [row for row in rows if row["kind"] == "semantic_update"
                  and row["dedupe_key"] == "attention:urgent"]
    assert len(same_level) == 1, "同等级重复通知没有被去重：%s" % (rows,)
    # 描述确实又写了一版 close：说明不是“没跑”，而是跑了但被去重。
    stages = [stage for _did, stage in _description_stages(db_path)]
    assert stages.count("close") == 2, stages


def test_close_level_upgrade_adds_one_more_notification(tmp_path):
    """等级上升（注意→紧急）在主路径上再推一条，两条 dedupe_key 不同。"""
    runtime, provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "注意")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
        _close_via_production(runtime, event_id)
        assert [row["dedupe_key"] for row in _notifications(db_path)
                if row["kind"] == "semantic_update"] == ["attention:notice"]

        event = runtime.store.get_event(event_id)
        runtime.frames.ring("cam1").push(
            np.full((360, 640, 3), 222, np.uint8), event["t_last"] + 100.0)
        provider.replies = [_reply("是", "紧急")]
        before_ok = runtime.understanding.status()["ok"]
        assert runtime._submit_understanding_on_close(
            "cam1", event_id, event["t_last"] + 100.0) is True
        assert _wait(lambda: runtime.understanding.status()["ok"] > before_ok)
        time.sleep(0.3)
    finally:
        runtime.stop()

    keys = [row["dedupe_key"] for row in _notifications(db_path)
            if row["kind"] == "semantic_update"]
    assert keys == ["attention:notice", "attention:urgent"], keys


# ==================== 三、接上生产投递（round + 账本） ====================

def test_close_notification_is_delivered_and_ledger_written(tmp_path):
    """关闭生成的通知经生产 round() 投递：账本 sent / attempts 正确。

    运行时先停掉（库已落盘），再用新进程视角的 notifier 扫库——
    这同时证明通知确实进了库，而不是只在内存里。
    """
    runtime, _provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "紧急")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
    finally:
        _stop_and_close(runtime)

    rows = _notifications(db_path)
    attention = [row for row in rows if row["kind"] == "semantic_update"]
    assert len(attention) == 1, rows
    nid = attention[0]["notification_id"]
    # 新通知落库时同时建渠道账本（pending / attempts=0）。
    seeded = _delivery_index(db_path)
    for outlet in ("mqtt", "webhook"):
        row = seeded[(nid, outlet)]
        assert row["state"] == "pending", row
        assert row["attempts"] == 0, row

    mqtt, webhook = _FakeOutlet(), _FakeOutlet()
    notifier = _notifier(db_path, mqtt, webhook)
    notifier.round()

    assert nid in webhook.sent, webhook.sent
    assert nid in mqtt.sent, mqtt.sent
    ledger = _delivery_index(db_path)
    assert ledger[(nid, "webhook")]["state"] == "sent", ledger[(nid, "webhook")]
    assert ledger[(nid, "mqtt")]["state"] == "sent", ledger[(nid, "mqtt")]
    assert ledger[(nid, "webhook")]["attempts"] >= 1, ledger[(nid, "webhook")]

    # 投递成功不改写工作台可读状态（两本账解耦，第 29 轮契约）。
    stored = [row for row in _notifications(db_path)
              if row["notification_id"] == nid][0]
    assert stored["state"] == "generated", stored
    assert stored["acknowledged_at"] is None, stored

    # 第二轮不再重复推送（已 sent 的渠道被跳过）。
    notifier.round()
    assert webhook.sent.count(nid) == 1, webhook.sent
    assert mqtt.sent.count(nid) == 1, mqtt.sent


def test_failed_delivery_does_not_mark_notification_as_sent(tmp_path):
    """出口失败：账本记 failed，notifications.state 绝不能被写成已通知。

    同时固定生产的既有边界（如实记录，不编造）：_record_delivery 在失败
    路径上传 error=None，所以 last_error 列是 NULL，失败原因体现在
    notifier.last_error 与计数器上。
    """
    runtime, _provider, db_path, adapter = _start(
        tmp_path, [_QUIET_REPLY, _reply("是", "紧急")],
        policy={"role": "guard"})
    try:
        event_id = _await_open(runtime, adapter)
    finally:
        _stop_and_close(runtime)

    attention = [row for row in _notifications(db_path)
                 if row["kind"] == "semantic_update"]
    assert len(attention) == 1, attention
    nid = attention[0]["notification_id"]

    # 每轮会处理库里的**每一条**通知（initial_fact + attention），
    # 所以失败按整渠道配置，不能只让“第一次 publish”失败。
    mqtt = _FakeOutlet()                      # 成功渠道
    webhook = _FakeOutlet(ok=False)           # 断网：每次 publish 都失败
    notifier = _notifier(db_path, mqtt, webhook)
    notifier.round()

    ledger = _delivery_index(db_path)
    assert ledger[(nid, "webhook")]["state"] == "failed", ledger[(nid, "webhook")]
    assert ledger[(nid, "webhook")]["state"] != "sent"
    assert ledger[(nid, "webhook")]["attempts"] >= 1
    assert ledger[(nid, "mqtt")]["state"] == "sent", ledger[(nid, "mqtt")]
    assert ledger[(nid, "webhook")]["last_error"] is None, ledger[(nid, "webhook")]

    # 未投递不写成“已通知”：state 仍不是 sent/acknowledged。
    stored = [row for row in _notifications(db_path)
              if row["notification_id"] == nid][0]
    assert stored["state"] not in ("sent", "acknowledged"), stored
    assert stored["state"] == "generated", stored
    assert notifier.status()["counters"]["webhook_failed"] >= 1
    assert notifier.last_error == "delivery_failed:webhook", notifier.last_error

    # 恢复后重试：账本转 sent、attempts 递增，且不产生新通知。
    retry_mqtt, retry_webhook = _FakeOutlet(), _FakeOutlet()
    _notifier(db_path, retry_mqtt, retry_webhook).round()
    retried = _delivery_index(db_path)
    assert retried[(nid, "webhook")]["state"] == "sent", retried[(nid, "webhook")]
    assert retried[(nid, "webhook")]["attempts"] >= 2, retried[(nid, "webhook")]
    assert retried[(nid, "mqtt")]["state"] == "sent", retried[(nid, "mqtt")]
    # 已成功渠道没被“顺手重发”：attempts 保持 1。
    assert retried[(nid, "mqtt")]["attempts"] == 1, retried[(nid, "mqtt")]
    assert [row["notification_id"] for row in _notifications(db_path)].count(
        nid) == 1