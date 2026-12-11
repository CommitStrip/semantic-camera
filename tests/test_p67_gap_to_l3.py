# -*- coding: utf-8 -*-
"""第 67 轮：L1 账目的覆盖缺口是否真的传到了理解侧（L3）。

**本文件只验「传达机制」，不验「模型因此不会过度确定」**——后者是质量命题，
必须用真实模型在真实录像上验证；这里能证明的只是：缺口事实被渲染成约束
文本、进入了模型实际收到的提示词，并且事后能在事件库记录里核对。

真实的部分（走生产路径，全部读入库结果）：
  - 事件由生产 EventProjector 开出；事件库是生产 EventStore；
  - 理解由生产 UnderstandingWorker 线程执行（含队列、合并、账目累计）；
  - 缺口由生产机制产生：submit(detection_drops=/gated_skips=) 走
    record_gap("detection_dropped"/"detection_gated")，或 L1 选材预算淘汰
    走 record_gap("budget_insufficient")；
  - 断言对象是 description_versions.payload.layers.l3_gap_note（生产落库字段）
    与事件 payload.selection_ledger.gaps（生产账目落库）。

桩的部分：理解模型 provider 是**桩**（_RecordingProvider）。它不产生任何
理解语义，只做两件事——记录**实际收到的 prompt 原文**，并返回一句固定文本。
「模型收到了什么」因此有直接证据（prompt 原文），而不是靠辅助函数推断。
桩在 model_ref 里显式标成 stub:p67-gap-not-quality-evidence，任何读记录的人
都能看出这不是理解质量证据。

覆盖的路径（任务书要求全覆盖）：
  1. 单次全景调用（无增强链）——最常见路径；
  2. _l3_runner（增强链）；
  3. _reuse_l3（习惯化复用）。
另有跨事件不串味（同一 worker 先后处理有缺口/无缺口事件）。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

#: 桩 provider 的模型名：一眼看出不是质量证据。
MODEL_REF = "stub:p67-gap-not-quality-evidence"

#: 生产提示词被注入的缺口标记（_render_gaps_for_prompt 的固定开头）。
GAP_MARKER = "【覆盖缺口，必须遵守】"

FRAME_W, FRAME_H = 640, 360


# ---------------------------------------------------------------------------
# 桩 provider：只记录"模型收到了什么"，不做任何语义判定
# ---------------------------------------------------------------------------
class _RecordingProvider:
    """理解模型**桩**：记录每次调用实际收到的 prompt 与帧数。

    返回值是固定文本，不含任何画面判断；本文件不把它当理解质量证据。
    """

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = []          # [{"prompt": str, "frames": int}]
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({"prompt": str(prompt),
                               "frames": len(list(frames or ()))})
        return {"text": self.reply}

    def prompts(self):
        with self._lock:
            return [call["prompt"] for call in self.calls]


# ---------------------------------------------------------------------------
# 生产侧基础构件
# ---------------------------------------------------------------------------
def _frame(value=90):
    """一张 640x360 合成帧：恰好满足生产入口 MIN_FRAME_PIXELS=640*360。"""
    return np.full((FRAME_H, FRAME_W, 3), int(value) % 251, dtype=np.uint8)


def _seed_event(db, *, camera="cam1", run="run1", t=1000.0, tag="x"):
    """用生产投影器开一个事件（motion 观察），返回 (event_id, camera, run, t)。

    不挂对象观察：本文件只验缺口传达，不需要对象框；provider 是桩，
    画面内容不进任何判定。
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id="f:%s:%s" % (run, tag)))
    opened = [d.event_id for d in decisions if d.action == "opened"]
    assert opened, "生产投影器没有开出事件：%r" % (decisions,)
    return opened[-1], camera, run, t


def _src(stamp, camera, run):
    """生产 submit 需要的源帧描述（身份/采样时刻/相机/批次/事实）。"""
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ("person",)}


def _submit(worker, event, camera, run, stamp, *, frame=None, facts=("person",),
            detection_drops=0, gated_skips=0):
    """经生产 submit 投递一次理解任务。"""
    frame = _frame() if frame is None else frame
    return worker.submit(
        event, frame, frames=[frame], observed_at=stamp, stage="onset",
        object_facts=facts, source_frames=[_src(stamp, camera, run)],
        detection_drops=detection_drops, gated_skips=gated_skips)


def _versions(db, event):
    """读该事件全部描述版本（只读数据库，version 升序）。"""
    from scam.event_store import EventStore

    with EventStore(db) as store:
        rows = store.description_versions(event)
    return [(int(row["version"]), json.loads(row["payload"] or "{}"))
            for row in rows]


def _event_payload(db, event):
    from scam.event_store import EventStore

    with EventStore(db) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?", (event,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event,)
    return json.loads(row["payload"] or "{}")


def _wait(predicate, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _wait_versions(db, event, timeout=60.0):
    assert _wait(lambda: bool(_versions(db, event)), timeout), (
        "理解没有产出描述版本（事件 %s）" % (event,))
    return _versions(db, event)


def _make_worker(db, provider, *, pipeline=None):
    """生产 worker；关掉空闲回补（避免它抢在本用例断言前补录别的事件）。"""
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(db, provider, model_ref=MODEL_REF)
    worker.retry_interval_s = 1000.0
    worker.retry_max_attempts = 0
    if pipeline is not None:
        worker.enhancement = pipeline
    return worker


def _understanding_payload(versions):
    """**理解阶段**那一版描述（L4 最终版之前）的 payload。

    为什么不能直接取 versions[-1]：装配了增强链时，L4 会再追加一版
    stage="final"/layer="l4" 的最终记录，它的 layers 由 L4 结果组装，
    当前**不含** l3_gap_note（见 test_l4_final_version_omits_gap_note）。
    缺口是否传到模型，证据在理解那一版上，所以要按 stage/layer 选版，
    而不是按"最新"取——按最新取会把这处可见性缺口伪装成"没注入"。
    """
    for version, payload in versions:
        if payload.get("layer") == "l4" or payload.get("stage") == "final":
            continue
        if isinstance(payload.get("layers"), dict):
            return payload
    raise AssertionError("没有找到理解阶段的描述版本：%r"
                         % ([v for v, _ in versions],))


def _gap_note_of(versions):
    """理解那版描述里恢复出的缺口提示（生产落库字段 layers.l3_gap_note）。

    注意层级：产品把这段文本写在 payload["layers"]["l3_gap_note"]，
    **不是** payload 顶层 —— 读错层级会得到 None，从而把"已注入"误判成
    "没注入"（本文件第一版就踩过这个坑）。
    """
    layers = _understanding_payload(versions).get("layers") or {}
    assert isinstance(layers, dict), layers
    return layers.get("l3_gap_note")


def _ledger_gap_kinds(db, event):
    ledger = _event_payload(db, event).get("selection_ledger")
    assert isinstance(ledger, dict), "事件账目没有落库：%r" % (ledger,)
    return [gap.get("kind") for gap in ledger.get("gaps") or ()], ledger


# ===========================================================================
# 1. 单次全景调用（无增强链）——最常见路径：有缺口必须注入
# ===========================================================================
def test_single_shot_path_injects_gap_into_prompt_and_payload(tmp_path):
    """无增强链：缺口经提示词进模型，并落在 layers.l3_gap_note 可核对。

    缺口用**两种生产机制**同时产生（detection_drops / gated_skips），
    断言两种 kind 都出现在渲染文本里——只验一种会掩盖"只渲染了第一条"。
    """
    db = str(tmp_path / "shot.db")
    provider = _RecordingProvider()
    worker = _make_worker(db, provider)           # pipeline=None → 单次调用
    event, camera, run, t = _seed_event(db)
    try:
        worker.start()
        assert _submit(worker, event, camera, run, t,
                       detection_drops=2, gated_skips=3) is True
        versions = _wait_versions(db, event)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    note = _gap_note_of(versions)
    assert note, ("有缺口却没有落库 l3_gap_note：%r"
                  % (_understanding_payload(versions),))
    assert GAP_MARKER in note, note
    kinds, ledger = _ledger_gap_kinds(db, event)
    assert "detection_dropped" in kinds and "detection_gated" in kinds, kinds
    assert ledger["complete"] is False, ledger
    for kind in ("detection_dropped", "detection_gated"):
        assert kind in note, (kind, note)

    # 模型实际收到的 prompt 里**字面包含**落库的这段文本（可核对性）。
    prompts = provider.prompts()
    assert len(prompts) == 1, prompts
    assert note in prompts[0], (
        "落库缺口提示没有出现在模型收到的 prompt 里：\n%r\n---\n%r"
        % (note, prompts[0]))
    # 单次调用这条路径上缺口是追加在提示词末尾的（无 L2 文本追加）。
    assert prompts[0].endswith(note), prompts[0][-len(note) - 40:]


# ===========================================================================
# 2. 无缺口：不得注入（避免无谓 token 与语义漂移）
# ===========================================================================
def test_single_shot_path_without_gap_does_not_inject(tmp_path):
    """同一路径、同样的材料，只是没有缺口：l3_gap_note 不得出现。"""
    db = str(tmp_path / "nogap.db")
    provider = _RecordingProvider()
    worker = _make_worker(db, provider)
    event, camera, run, t = _seed_event(db)
    try:
        worker.start()
        assert _submit(worker, event, camera, run, t) is True
        versions = _wait_versions(db, event)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    layers = _understanding_payload(versions).get("layers")
    assert isinstance(layers, dict), _understanding_payload(versions)
    assert not layers.get("l3_gap_note"), layers
    kinds, ledger = _ledger_gap_kinds(db, event)
    assert kinds == [], kinds
    assert ledger["complete"] is True, ledger

    prompts = provider.prompts()
    assert len(prompts) == 1, prompts
    assert GAP_MARKER not in prompts[0], prompts[0]


# ===========================================================================
# 3a. 增强链 _l3_runner：有缺口同样注入
# ===========================================================================
def _enhancement():
    """生产增强链：L2 跑（无对象 → skipped_no_boxes），L4 整理，L3 由 worker 注入。"""
    from scam.p3_pipeline import EnhancementPipeline, L4Result

    return EnhancementPipeline(
        enabled=True,
        l2_runner=lambda context: [],
        l3_runner=None,                      # worker 会注入 _l3_runner
        l4_fuser=lambda context, relations: L4Result(
            text="final: " + str(context.get("l3_text"))))


def test_enhancement_runner_injects_gap_into_prompt_and_payload(tmp_path):
    """增强链路径（_l3_runner）：缺口进 prompt，且落库可核对；模型确被调用一次。"""
    db = str(tmp_path / "runner.db")
    provider = _RecordingProvider()
    worker = _make_worker(db, provider, pipeline=_enhancement())
    event, camera, run, t = _seed_event(db)
    try:
        worker.start()
        assert _submit(worker, event, camera, run, t,
                       detection_drops=1) is True
        versions = _wait_versions(db, event)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    payload = _understanding_payload(versions)
    layers = payload.get("layers")
    assert isinstance(layers, dict), payload
    # 先确认这条路径真的是增强链跑出来的（不是静默退回单次调用）。
    assert layers.get("l2") is not None, layers
    assert layers.get("l3_calls") == 1, layers
    assert payload.get("l3_reuse") is None, payload.get("l3_reuse")

    note = layers.get("l3_gap_note")
    assert note, "增强链有缺口却没有落库 l3_gap_note：%r" % (payload,)
    assert GAP_MARKER in note and "detection_dropped" in note, note

    prompts = provider.prompts()
    assert len(prompts) == 1, prompts
    assert note in prompts[0], (
        "落库缺口提示没有出现在模型收到的 prompt 里：\n%r\n---\n%r"
        % (note, prompts[0]))


# ===========================================================================
# 3b. _reuse_l3（习惯化复用）：缺口必须参与材料指纹，且同样落库
# ===========================================================================
def test_reuse_path_keeps_gap_note_and_matches_fingerprint(tmp_path):
    """复用路径：缺口提示进 prompt → 进 L3 材料指纹 → 命中预置条目。

    复用不调模型，所以"模型收到了什么"没有 prompt 可读；这条路径的证据是
    **指纹**：预置条目用的指纹来自"prompt 里含缺口提示"的那一次调用，
    命中就证明复用时的 prompt 同样含该提示（指纹是 prompt 的散列）。
    同时要求 l3_gap_note 照样落库，事后读库能看出缺口传过。
    """
    from scam.experience import fact_signature
    from scam.p4_habituation import (HabituationCache, layer_pattern_key,
                                     motion_grid_signature, pattern_key,
                                     scene_baseline_hash)

    db = str(tmp_path / "reuse.db")
    frame = _frame(123)
    facts = ("person",)
    cache = HabituationCache(event_db=db)

    # ---- 先跑第一次（事件 A）：模型确实被调用，落库带缺口提示与指纹 ----
    provider_a = _RecordingProvider()
    worker = _make_worker(db, provider_a, pipeline=_enhancement())
    worker.habituation = cache
    event_a, camera_a, run_a, t_a = _seed_event(
        db, camera="cam1", run="runA", t=1000.0, tag="a")
    try:
        worker.start()
        assert _submit(worker, event_a, camera_a, run_a, t_a, frame=frame,
                       facts=facts, detection_drops=1) is True
        versions_a = _wait_versions(db, event_a)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    payload_a = _understanding_payload(versions_a)
    note_a = (payload_a.get("layers") or {}).get("l3_gap_note")
    assert note_a and "detection_dropped" in note_a, payload_a.get("layers")
    fingerprint = payload_a.get("l3_material_fingerprint")
    assert fingerprint, payload_a
    prompts_a = provider_a.prompts()
    assert len(prompts_a) == 1 and note_a in prompts_a[0], prompts_a

    # ---- 预置"人工确认"条目：键 = 场景键 + 上面那次（含缺口的）材料指纹 ----
    base_key = pattern_key(
        camera_id="cam1", baseline_hash=scene_baseline_hash(frame),
        grid_signature=motion_grid_signature([]), classes=facts,
        model_ref=MODEL_REF)
    key = layer_pattern_key(base_key, fingerprint)
    assert key, (base_key, fingerprint)
    assert cache.put(key, "复用结论：画面与上次相同", confirmed=True,
                     extra={"source_event_id": event_a, "camera_id": "cam1",
                            "fact_signature": fact_signature(None, facts)})

    # ---- 再跑第二次（事件 B）：同相机、同帧内容、同事实、同缺口 ----
    provider_b = _RecordingProvider()
    worker = _make_worker(db, provider_b, pipeline=_enhancement())
    worker.habituation = HabituationCache(event_db=db)   # 走持久化读回
    event_b, camera_b, run_b, t_b = _seed_event(
        db, camera="cam1", run="runB", t=2000.0, tag="b")
    try:
        worker.start()
        assert _submit(worker, event_b, camera_b, run_b, t_b, frame=frame,
                       facts=facts, detection_drops=1) is True
        versions_b = _wait_versions(db, event_b)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    payload_b = _understanding_payload(versions_b)
    # 复用确实发生了（不是又调了一次模型）：model_calls = 0
    reuse = payload_b.get("l3_reuse")
    assert isinstance(reuse, dict) and reuse.get("source_event_id") == event_a, reuse
    assert reuse.get("material_fingerprint") == fingerprint, reuse
    assert (payload_b.get("layers") or {}).get("l3_calls") == 0, payload_b.get("layers")
    assert provider_b.prompts() == [], provider_b.prompts()

    note_b = (payload_b.get("layers") or {}).get("l3_gap_note")
    assert note_b, "复用路径有缺口却没有落库 l3_gap_note：%r" % (payload_b,)
    assert "detection_dropped" in note_b, note_b
    # 事件 A/B 的缺口种类相同 → 渲染文本相同；命中同一指纹说明 prompt 一致。
    assert note_b == note_a, (note_a, note_b)


# ===========================================================================
# 4. 跨事件不串味：同一 worker 处理「有缺口」再处理「无缺口」
# ===========================================================================
def test_gap_note_does_not_leak_to_next_event(tmp_path):
    """同一 worker 先后处理两个事件：第二个事件的 l3_gap_note 必须为空。

    这是 _last_gap_note 每事件重置的直接验证（串味就是把上一事件的缺口
    当成这一事件的约束，属于错配）。
    """
    db = str(tmp_path / "leak.db")
    provider = _RecordingProvider()
    worker = _make_worker(db, provider)
    event_gap, cam1, run1, t1 = _seed_event(
        db, camera="cam1", run="runGap", t=1000.0, tag="gap")
    event_plain, cam2, run2, t2 = _seed_event(
        db, camera="cam2", run="runPlain", t=2000.0, tag="plain")
    try:
        worker.start()
        assert _submit(worker, event_gap, cam1, run1, t1,
                       detection_drops=1) is True
        versions_gap = _wait_versions(db, event_gap)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()

        assert _submit(worker, event_plain, cam2, run2, t2) is True
        versions_plain = _wait_versions(db, event_plain)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    note_gap = _gap_note_of(versions_gap)
    assert note_gap and "detection_dropped" in note_gap, (
        _understanding_payload(versions_gap))

    layers_plain = _understanding_payload(versions_plain).get("layers")
    assert isinstance(layers_plain, dict), _understanding_payload(versions_plain)
    assert not layers_plain.get("l3_gap_note"), (
        "第二个事件串到了上一事件的缺口提示：%r" % (layers_plain,))

    prompts = provider.prompts()
    assert len(prompts) == 2, prompts
    # 两次调用按投递顺序：第 1 次含缺口，第 2 次不含。
    assert note_gap in prompts[0], prompts[0]
    assert GAP_MARKER not in prompts[1], prompts[1]

# ===========================================================================
# 5. 已知可见性缺口：L4 最终版描述不带 l3_gap_note
# ===========================================================================
def test_l4_final_version_omits_gap_note(tmp_path):
    """固定当前事实：增强链下 L4 追加的最终版描述**不含** l3_gap_note。

    这不影响"缺口传到了模型"——理解那一版（stage=onset）带着它，且 prompt
    原文可核对（见 test_enhancement_runner_...）。但读库的人若只看**最新**
    一版（工作台默认展示的终版），就看不到缺口提示，需要回看理解那一版。

    这是**记录可见性**的缺口，不是注入缺失；本用例把它固定成显式失败点：
    将来若把 l3_gap_note 也带进 L4 终版，本断言会失败并提示复核，届时
    按新事实调整（而不是让"读最新一版看不到缺口"这件事悄悄变化）。
    """
    db = str(tmp_path / "l4vis.db")
    provider = _RecordingProvider()
    worker = _make_worker(db, provider, pipeline=_enhancement())
    event, camera, run, t = _seed_event(db)
    try:
        worker.start()
        assert _submit(worker, event, camera, run, t,
                       detection_drops=1) is True
        versions = _wait_versions(db, event)
        assert worker.wait_idle(timeout=60.0) is True, worker.status()
    finally:
        worker.close(drain_timeout_s=10, timeout_s=15)

    final_versions = [payload for _, payload in versions
                      if payload.get("layer") == "l4"]
    assert final_versions, "增强链没有产出 L4 最终版：%r" % (
        [p.get("stage") for _, p in versions],)
    final_layers = final_versions[-1].get("layers") or {}
    assert "l3_gap_note" not in final_layers, (
        "L4 终版开始携带 l3_gap_note 了：请复核第 67 轮的可见性说明并"
        "相应放宽本断言。layers=%r" % (final_layers,))

    # 对照：理解那一版确实带着它（不是"整条链都没注入"）。
    assert _gap_note_of(versions), "理解版也没有缺口提示"
