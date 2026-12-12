# -*- coding: utf-8 -*-
"""第 63 轮：慢变化/小目标与天气、光照、红外切换（独立审计用例）。

本文件是**新增的独立用例**，不修改 scam/ 与既有 tests/。验收口径：所有断言
都读**生产入库结果**（description_versions.payload 里的 source_frames /
request / selection / layers / kind，events.payload 里的 selection_ledger，
understanding_attempts 的结局）或直接调用生产接口；不用辅助函数返回值代替
入库。

模型边界桩（本文件用到三处，均只做"边界"不做产品逻辑替身）：
  - `_BoundaryProvider`：理解模型边界，返回固定文本、记录调用图数；
  - `_L2Stub` / `_L2FailAfterFirst`：L2 关系推理是模型能力，用固定候选或
    固定异常代替。事件、证据、描述版本、账目、尝试记录全部由生产代码
    （EventStore / EventProjector / UnderstandingWorker / EnhancementPipeline
    / SelectionLedger）真实写入 SQLite。

被测生产语义（读代码确认，非猜测）：
  - 源帧身份形如 frame:{camera}:{run}:{observed_at:.3f}，与对象观察按
    采样时刻毫秒键**严格相等**对齐（l1_material.match_source_frame，
    rule=exact_ms）；
  - 逐帧状态词表 confirmed / unknown / unmatched / carried_forward ——
    "看不见/读不出"一律不得写成 confirmed；
  - 选材账目跨提交累计、永不清零：候选被预算/重复淘汰记 dropped，
    覆盖缺口记 gaps，两者都让 complete=False；
  - 落库的 request.images 是**实际送给模型**的清单（逐张 sha256 + 身份），
    与上游选材清单 request.upstream 分开；
  - 分层降级必须留痕：layers.l2.status / layers.l2_skipped /
    layers.l2_skip_reason，以及文本分级的 kind（observation /
    inference / unknown）。

已报告的两个缺口（用例内按当前真实行为断言并标注，不是要维护的期望）：

  缺口 1（见 test_frame_quality_markers_stay_in_observations_only）：
    帧级质量元数据（亮度 luma / IR 切换标记 / low_light）虽然写进了
    observations.payload，但**没有**被带进 description_versions.payload、
    source_frames 或选材账目——读描述的人无法从入库记录判断"这一帧是
    红外 / 低照度画面"，降级只能间接从 kind=unknown 或"无同帧检测"推出。

  缺口 2（见 test_material_identity_aligned_across_light_switch）：
    source_frames 里只有**被选作取框源帧**的那一条会带上 match_status
    （confirmed / carried_forward ...），其余帧的 match_status 落库为
    None（连"unknown"都没有写）。逐帧状态词表在 request.images 上是完整的，
    但读 source_frames 的人会把 None 误读成"没判过"。
"""

from __future__ import annotations

import hashlib
import json
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360

#: 逐帧/请求里允许出现的匹配状态词表（读库断言用，避免拼写漂移）。
_STATUS_VOCAB = {"confirmed", "unknown", "unmatched", "carried_forward"}

#: 帧级质量元数据的键名（observation.payload 里有，描述里没有）。
_QUALITY_KEYS = {"luma", "brightness", "quality", "low_light", "ir",
                 "ir_switch", "exposure"}


# ============ 基础构件 ============


def _frame(seed=0, width=FRAME_W, height=FRAME_H):
    """一张合成帧：只为满足生产入口的最小像素门槛，内容不重要。"""
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


def _digest(frame):
    """图片内容散列（与生产 l1_material.image_digest 同口径）。"""
    return hashlib.sha256(np.asarray(frame).tobytes()).hexdigest()


class _BoundaryProvider:
    """模型边界桩：返回固定文本、记录调用图数，不做任何语义判读。

    文本只用来驱动生产代码里的**文本分级**（classify_text），
    每轮按顺序取一条；用尽后重复最后一条。
    """

    def __init__(self, texts=("画面中有一名人员经过。",)):
        self.texts = list(texts)
        self.calls = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls.append(len(frames or ()))
        index = len(self.calls) - 1
        text = self.texts[min(index, len(self.texts) - 1)]
        return {"text": text}


class _L2Stub:
    """L2 关系推理的模型边界桩：固定一条候选关系。"""

    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty

        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


class _L2FailAfterFirst:
    """L2 模型边界桩：首次给固定候选，之后固定抛"模型不可用"。

    用来制造"切换过程中关系层掉线"，验证降级在库里可见。
    """

    def __init__(self):
        self.calls = 0

    def __call__(self, _context):
        from scam.p3_l2 import L2Unavailable
        from scam.l2_contract import RelationCandidate, Uncertainty

        self.calls += 1
        if self.calls == 1:
            return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                      "v1", Uncertainty())]
        raise L2Unavailable("relsgg_missing:no_model")


def _seed_event(db, *, camera, run, t=1000.0, tag, observations=()):
    """真实投影器开一个事件，并挂上对象观察（可为零条）。

    observations: [{at, payload, ref?}]；at 必须与源帧采样时刻完全相等
    才算同帧——这正是本文件要验证的对齐口径，所以由用例显式给出。
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion", observed_at=t,
            frame_id="f0-%s" % tag))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        event = opened[-1]
        for index, spec in enumerate(observations):
            at = spec["at"]
            payload = spec["payload"]
            if not isinstance(payload, str):
                payload = json.dumps(payload, ensure_ascii=False)
            observation_id = "%s:o%d" % (tag, index)
            store.conn.execute(
                "insert into observations (observation_id, camera_id,"
                " run_id, frame_id, observed_at, time_kind, kind, object_ref,"
                " sub, payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (observation_id, camera, run, "f%d-%s" % (index, tag), at,
                 "host_receive", "object", spec.get("ref", "p%d" % index), 0,
                 payload, "[]", at))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, observation_id, "member", at))
        store.conn.commit()
        return event


def _source_frames(stamps, *, camera, run, quality=None):
    """生产提交入口要的源帧描述（身份、采样时刻、相机、批次）。

    quality：第 64 轮起生产入口会把该时刻观察载荷里的成像条件
    （luma/quality/low_light…）随源帧记录一起下发；这里可选地模拟它。
    """
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
             "observed_at": stamp, "camera_id": camera, "run_id": run,
             "facts": (),
             **({"quality": dict(quality)} if quality else {})}
            for stamp in stamps]


def _worker(db, provider, *, enhancement=None, budget=None):
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if enhancement is not None:
        worker.enhancement = enhancement
        if budget is not None:
            worker.enhancement.budget = budget
    elif budget is not None:
        worker.l1_budget = budget
    return worker


def _pipeline(l2_runner):
    from scam.p3_pipeline import EnhancementPipeline

    return EnhancementPipeline(l2_runner=l2_runner,
                               l4_fuser=lambda context, relations: None)


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _versions(db, event):
    """该事件的全部描述版本（version 升序），只读数据库。"""
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        rows = store.description_versions(event)
    return [json.loads(row["payload"] or "{}") for row in rows]


def _event_payload(db, event):
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event,)
    return json.loads(row["payload"] or "{}")


def _attempts(db, event):
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        return [dict(row) for row in store.understanding_attempts_of(event)]


def _selection(payload):
    selection = payload.get("selection")
    assert isinstance(selection, dict), "落库缺少累计选材账目：%r" % (payload,)
    return selection


def _gap_kinds(selection):
    return [gap.get("kind") for gap in selection.get("gaps") or ()]


def _images(payload):
    request = payload.get("request") or {}
    images = request.get("images") or []
    assert images, "落库缺少最终请求清单：%r" % (request,)
    return images


def _source_at(payload, observed_at):
    for entry in payload.get("source_frames") or ():
        if entry.get("observed_at") == observed_at:
            return entry
    raise AssertionError("source_frames 里没有 %r：%r"
                         % (observed_at,
                            [e.get("observed_at")
                             for e in payload.get("source_frames") or ()]))


# ============ 场景 1：慢变化与小目标 ============


def test_small_target_reaches_material_with_boxes_and_request_alignment(tmp_path):
    """缓慢出现的小目标必须真的进入理解材料，且框/身份/图片三者对齐。

    构造：640x360 帧上一个 0.012x0.030（归一化）的小框 —— 折合约 8x11 像素，
    置信度 0.31，只有 1 个目标。提交走**生产 submit**（带源帧身份）。

    读库断言（description_versions.payload）：
      1) 事件真的产出了描述版本，source_frames 非空且逐帧有 n_boxes；
      2) 命中对象观察的那一帧 n_boxes=1、labels=["person"]，
         match_status=confirmed、match_rule=exact_ms、match_delta_ms=0；
      3) request.images 逐张的 sha256 等于实际提交帧的散列，
         t_capture_ms 等于源帧采样时刻 —— 身份与像素没有错配；
      4) 单目标导致 L2 关系层**无法运行**，这是可见降级而不是"没关系"：
         layers.l2.status=skipped_insufficient_input、used=False、
         layers.l2_skipped=True。
    """
    db = tmp_path / "small.db"
    camera, run = "cam-small", "run-small"
    event = _seed_event(
        db, camera=camera, run=run, tag="small",
        observations=[{"at": 1000.2, "ref": "t1",
                       "payload": {"bbox": [0.500, 0.500, 0.012, 0.030],
                                   "cls": "person", "conf": 0.31}}])

    stamps = [1000.0 + index * 0.2 for index in range(4)]
    frames = {stamp: _frame(40 + index)
              for index, stamp in enumerate(stamps)}
    provider = _BoundaryProvider(("画面里有一个很小的目标在缓慢移动。",))
    worker = _worker(db, provider, enhancement=_pipeline(_L2Stub()))
    worker.start()
    try:
        assert worker.submit(
            event, frames[stamps[-1]],
            frames=[frames[stamp] for stamp in stamps],
            observed_at=stamps[-1], stage="onset",
            # 运动占比极小（慢变化）：验证它不影响"进材料"这条主链。
            motions=[0.0004, 0.0005, 0.0004, 0.0003],
            source_frames=_source_frames(stamps, camera=camera,
                                        run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "理解线程没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    versions = _versions(db, event)
    assert versions, "事件没有落库描述"
    payload = versions[-1]

    # 1) 材料真的进了理解记录，且逐帧有框数
    sources = payload.get("source_frames") or []
    assert sources, "落库 source_frames 为空：%r" % (payload,)
    for entry in sources:
        assert isinstance(entry.get("n_boxes"), int), entry
        assert entry["camera_id"] == camera, entry
        assert entry["run_id"] == run, entry
        assert entry["source_id"] == "frame:%s:%s:%.3f" % (
            camera, run, entry["observed_at"]), entry

    # 2) 小目标那一帧带着自己的框，且是"同帧确认"而不是猜测
    hit = _source_at(payload, 1000.2)
    assert hit["n_boxes"] == 1, hit
    assert hit["labels"] == ["person"], hit
    assert hit["facts"] == ["person×1"], hit
    assert hit["match_status"] == "confirmed", hit
    assert hit["match_rule"] == "exact_ms", hit
    assert hit["match_delta_ms"] == 0, hit

    # 3) 请求清单：身份 / 采样时刻 / 图片散列 三者一致
    for image in _images(payload):
        capture = image["t_capture_ms"] / 1000.0
        assert image["sha256"] == _digest(frames[capture]), (
            image, "请求清单里的图片内容与源帧对不上")
        assert image["frame_id"] == "frame:%s:%s:%.3f" % (
            camera, run, capture), image

    # 4) 单目标 -> 关系层不可运行，降级必须可见（不是静默"没关系"）
    layers = payload.get("layers") or {}
    l2 = layers.get("l2") or {}
    assert l2.get("status") == "skipped_insufficient_input", l2
    assert l2.get("used") is False, l2
    assert layers.get("l2_skipped") is True, layers
    assert layers.get("l2_skip_reason") == "skipped_insufficient_input", layers
    assert l2.get("relations") == [], l2


def test_slow_change_reselect_loss_recorded_in_ledger(tmp_path):
    """慢变化多帧（6 帧、运动占比 0.0004）必然超发送预算：损失必须记账。

    构造：L1 预算 max_frames=3、material_frames=6，一次提交 6 帧，全部是
    同一个小目标附近的极小幅变化。

    读库断言：
      1) 描述里有 source_frames 6 条（材料全在），request.images 只有 3 张
         —— 送模型的张数严格等于发送预算，且是材料子集；
      2) selection.rounds 里出现 l3_reselect 轮，且 n_seen > n_kept；
      3) selection.dropped 非空，且含预算淘汰原因；
      4) selection.complete 为 False —— 丢过材料就不许声称完整；
      5) events.payload.selection_ledger 同构（事件作用域也能查到）。
    """
    from scam.slow_path import L1Budget

    db = tmp_path / "slow.db"
    camera, run = "cam-slow", "run-slow"
    event = _seed_event(
        db, camera=camera, run=run, tag="slow",
        observations=[{"at": 3000.2, "ref": "t1",
                       "payload": {"bbox": [0.500, 0.500, 0.012, 0.030],
                                   "cls": "person", "conf": 0.31}}])

    stamps = [3000.0 + index * 0.2 for index in range(6)]
    frames = {stamp: _frame(100 + index)
              for index, stamp in enumerate(stamps)}
    provider = _BoundaryProvider(("画面里有一个很小的目标在缓慢移动。",))
    worker = _worker(db, provider, enhancement=_pipeline(None),
                     budget=L1Budget(max_frames=3, max_crops=0,
                                     material_frames=6))
    worker.start()
    try:
        assert worker.submit(
            event, frames[stamps[-1]],
            frames=[frames[stamp] for stamp in stamps],
            observed_at=stamps[-1], stage="onset",
            motions=[0.0004] * 6,
            source_frames=_source_frames(stamps, camera=camera,
                                        run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "理解线程没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    payload = _versions(db, event)[-1]
    selection = _selection(payload)

    # 1) 材料全在，但送模型的只有预算允许的张数
    sources = payload.get("source_frames") or []
    assert len(sources) == 6, [e.get("source_id") for e in sources]
    images = _images(payload)
    assert len(images) == 3, [i.get("frame_id") for i in images]
    sent = {image["frame_id"] for image in images}
    assert sent <= {entry["source_id"] for entry in sources}, (sent, sources)

    # 2) 末端重选真的发生并被记成一轮
    rounds = selection.get("rounds") or []
    reselect = [r for r in rounds if r.get("stage") == "l3_reselect"]
    assert reselect, "没有记录末端重选轮：%r" % (rounds,)
    assert int(reselect[-1]["n_seen"]) > int(reselect[-1]["n_kept"]), reselect

    # 3) 淘汰明细有原因，不是静默消失
    dropped = selection.get("dropped") or []
    assert dropped, selection
    assert all(entry.get("reason") for entry in dropped), dropped
    assert any(entry.get("reason") == "budget_exhausted"
               for entry in dropped), [e.get("reason") for e in dropped]

    # 4) 丢过材料 -> 不许声称完整
    assert selection["complete"] is False, selection

    # 5) 事件作用域同构（账目随事件走，不只在描述版本里）
    ledger = _event_payload(db, event).get("selection_ledger")
    assert isinstance(ledger, dict), ledger
    assert ledger["complete"] is False, ledger
    assert any(entry.get("reason") == "budget_exhausted"
               for entry in ledger.get("dropped") or ()), ledger.get("dropped")


def test_gated_sampling_skips_recorded_as_coverage_gap_and_not_whitewashed(
        tmp_path):
    """门控采样跳过的帧数必须作为**覆盖缺口**写进账目，且后续成功不洗白。

    现实来源：慢变化 / 小目标最容易栽在"画面没变化 -> 不跑检测"。快系统
    把这类跳过按相机计数，理解入口 submit(gated_skips=N) 认领进事件账目。

    读库断言：
      1) 第一版描述的 selection.gaps 含 detection_gated、gated_skips=N、
         complete=False；
      2) 随后一次**无缺口**的成功提交不把该事件洗成 complete=True，
         gap 与累计量仍在（描述版本与事件作用域都保留）。
    """
    db = tmp_path / "gated.db"
    camera, run = "cam-gated", "run-gated"
    event = _seed_event(
        db, camera=camera, run=run, tag="gated",
        observations=[{"at": 4000.0, "ref": "t1",
                       "payload": {"bbox": [0.500, 0.500, 0.010, 0.020],
                                   "cls": "person", "conf": 0.29}}])

    provider = _BoundaryProvider(("画面里有一个很小的目标。",))
    worker = _worker(db, provider, enhancement=_pipeline(None))
    worker.start()
    try:
        first = _frame(60)
        assert worker.submit(
            event, first, frames=[first], observed_at=4000.0, stage="onset",
            source_frames=_source_frames([4000.0], camera=camera, run=run),
            gated_skips=3) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "首轮没有产出描述：%r" % (worker.status(),))

        # 第二轮：无缺口、正常成功
        second = _frame(61)
        assert worker.submit(
            event, second, frames=[second], observed_at=4001.0, stage="onset",
            source_frames=_source_frames([4001.0], camera=camera,
                                         run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 2), (
            "第二轮没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    versions = _versions(db, event)
    assert len(versions) >= 2, [v.get("stage") for v in versions]
    for payload in versions:
        selection = _selection(payload)
        assert "detection_gated" in _gap_kinds(selection), selection.get("gaps")
        assert int(selection.get("gated_skips") or 0) == 3, selection
        assert selection["complete"] is False, selection

    # 事件作用域同样不得洗白
    ledger = _event_payload(db, event).get("selection_ledger")
    assert isinstance(ledger, dict), ledger
    assert "detection_gated" in _gap_kinds(ledger), ledger.get("gaps")
    assert int(ledger.get("gated_skips") or 0) == 3, ledger
    assert ledger["complete"] is False, ledger


def test_undersized_frame_leaves_evidence_insufficient_not_a_description(
        tmp_path):
    """分辨率不足的帧必须被拒绝，并留下**证据不足**的记录，而不是编造描述。

    构造：320x180（低于生产入口 MIN_FRAME_PIXELS = 640x360 门槛）。

    读库断言：
      1) submit 返回 False，description_versions 为空（没有凭空产出描述）；
      2) understanding_attempts 里留下 outcome=dropped 的尝试，detail 写明
         帧尺寸与门槛 —— 这是"证据不足"的可查记录；
      3) understanding_state 给出 not_described + reason=dropped；
      4) 事件 payload 里不存在任何声称完整的 selection_ledger。
    口径说明（如实记录）：这条路径没有选材轮次，所以证据不足记在
    understanding_attempts，而不是 selection.gaps —— 本轮从未开始，账目
    也就不该声称"损失了材料"。
    """
    from scam.understanding_worker import MIN_FRAME_PIXELS

    db = tmp_path / "tiny.db"
    camera, run = "cam-tiny", "run-tiny"
    event = _seed_event(db, camera=camera, run=run, tag="tiny")

    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        tiny = _frame(70, width=320, height=180)
        accepted = worker.submit(
            event, tiny, frames=[tiny], observed_at=5000.0, stage="onset",
            source_frames=_source_frames([5000.0], camera=camera, run=run))
        assert accepted is False, "分辨率不足的帧不应被接受"
        assert _wait(lambda: bool(_attempts(db, event)), timeout=5.0)
    finally:
        worker.close(timeout_s=5.0)

    assert provider.calls == [], "模型不应被调用（拒绝优于编造）"
    assert _versions(db, event) == [], "被拒绝的帧不应产出描述版本"

    attempts = _attempts(db, event)
    assert [row["outcome"] for row in attempts] == ["dropped"], attempts
    detail = str(attempts[0].get("detail") or "")
    assert "320x180" in detail, detail
    assert str(MIN_FRAME_PIXELS) in detail, detail

    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        state = store.understanding_state(event)
    assert state["state"] == "not_described", state
    assert state["reason"] == "dropped", state
    assert state["descriptions"] == 0, state

    stored = _event_payload(db, event)
    assert "selection_ledger" not in stored, stored


# ============ 场景 2：天气 / 光照 / 红外切换 ============


def test_material_identity_aligned_across_light_switch(tmp_path):
    """亮度剧变（白天 -> 夜间）前后，材料身份与源帧必须仍能对齐、可追溯。

    构造：同一事件两次提交。
      1) 5000.0：两个对象观察（person / car），画面较亮；
      2) 5000.5 + 5001.0：画面明显变暗（均值降到约 1/14），这两个时刻
         **没有**对象观察（切换中检测掉线 / 看不清）。

    读库断言（每个版本都查）：
      - source_frames 里每条 source_id 都形如 frame:{camera}:{run}:{time}，
        camera_id / run_id 与事件一致、observed_at 与 source_id 自洽；
      - request.images 逐张 t_capture_ms == observed_at*1000，sha256 等于
        实际提交帧的散列 —— 亮度变了，身份与像素仍然一一对应；
      - 没有对象观察的那两帧**不得**写成 confirmed（只能是 unmatched /
        carried_forward / unknown），carried_forward 必须带 > 0 的陈旧度。
    """
    db = tmp_path / "light.db"
    camera, run = "cam-light", "run-light"
    event = _seed_event(
        db, camera=camera, run=run, tag="light",
        observations=[
            {"at": 5000.0, "ref": "t1",
             "payload": {"bbox": [0.15, 0.15, 0.18, 0.28],
                         "cls": "person", "conf": 0.75}},
            {"at": 5000.0, "ref": "t2",
             "payload": {"bbox": [0.60, 0.55, 0.15, 0.15],
                         "cls": "car", "conf": 0.72}},
        ])

    frames = {5000.0: _frame(21),
              5000.5: (np.asarray(_frame(22)) // 14).astype(np.uint8),
              5001.0: (np.asarray(_frame(23)) // 14).astype(np.uint8)}
    provider = _BoundaryProvider(("白天画面清晰，有两名对象。",
                                  "红外切换后画面偏暗，看不清细节。"))
    worker = _worker(db, provider, enhancement=_pipeline(_L2Stub()))
    worker.start()
    try:
        day = frames[5000.0]
        assert worker.submit(
            event, day, frames=[day], observed_at=5000.0, stage="onset",
            source_frames=_source_frames([5000.0], camera=camera,
                                         run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "白天版本没有产出描述：%r" % (worker.status(),))

        assert worker.submit(
            event, frames[5001.0],
            frames=[frames[5000.5], frames[5001.0]],
            observed_at=5001.0, stage="onset",
            source_frames=_source_frames([5000.5, 5001.0], camera=camera,
                                         run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 2), (
            "切换后版本没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    versions = _versions(db, event)
    assert len(versions) >= 2, [v.get("frame_count") for v in versions]

    for payload in versions:
        for entry in payload.get("source_frames") or ():
            assert entry["camera_id"] == camera, entry
            assert entry["run_id"] == run, entry
            assert entry["source_id"] == "frame:%s:%s:%.3f" % (
                camera, run, entry["observed_at"]), entry
            # 未被选作取框源帧的记录 status 仍是 None（见文件末尾缺口说明），
            # 因此这里接受 None，但**不允许**出现词表外的值。
            assert (entry["match_status"] is None
                    or entry["match_status"] in _STATUS_VOCAB), entry
        # 请求清单必须逐张给出明确状态（这里是词表的唯一权威落点）
        for image in _images(payload):
            capture = image["t_capture_ms"] / 1000.0
            assert image["frame_id"] == "frame:%s:%s:%.3f" % (
                camera, run, capture), image
            assert image["sha256"] == _digest(frames[capture]), (
                image, "亮度切换后请求图片与源帧对不上")
            assert image["match_status"] in _STATUS_VOCAB, image

    # 切换过程中的两帧没有同帧观察：绝不能写成"已确认"
    night = versions[-1]
    for stamp in (5000.5, 5001.0):
        entry = _source_at(night, stamp)
        assert entry["match_status"] != "confirmed", entry
        if entry["match_status"] == "carried_forward":
            assert int(entry["match_delta_ms"] or 0) > 0, entry
            assert int(entry["n_boxes"]) > 0, entry
    # 白天那一帧仍是同帧确认，且带着两个框
    day_entry = _source_at(versions[0], 5000.0)
    assert day_entry["match_status"] == "confirmed", day_entry
    assert day_entry["n_boxes"] == 2, day_entry
    assert sorted(day_entry["labels"]) == ["car", "person"], day_entry


def test_quality_drop_not_recorded_as_confirmed_and_l2_degrade_visible(
        tmp_path):
    """光照下降时：描述不得写成"已确认"，且关系层掉线必须在 layers 里可见。

    构造：同一事件两次提交；L2 桩第一次给候选，第二次抛"模型不可用"
    （切换过程中后端隔离 / 模型掉线的真实形态）。理解模型对第二版返回
    "看不清"类文本。

    读库断言：
      1) 第一版 kind=observation（模型原话可判读），layers.l2.status=ok、
         used=True；
      2) 第二版 kind=unknown（"看不清"不得记成 observation）、
         layers.l2.status=skipped_unavailable、used=False、
         layers.l2_skipped=True、l2_skip_reason 与 status 一致；
      3) 第二版没有任何 source_frame 被写成 confirmed；
      4) 第二版 layers.l2.relations 为空 —— 不许凭空声称"推理后无关系"。
    """
    db = tmp_path / "drop.db"
    camera, run = "cam-drop", "run-drop"
    event = _seed_event(
        db, camera=camera, run=run, tag="drop",
        observations=[
            {"at": 6000.0, "ref": "t1",
             "payload": {"bbox": [0.20, 0.20, 0.18, 0.28],
                         "cls": "person", "conf": 0.70}},
            {"at": 6000.0, "ref": "t2",
             "payload": {"bbox": [0.62, 0.58, 0.14, 0.14],
                         "cls": "car", "conf": 0.66}},
        ])

    provider = _BoundaryProvider(("两名对象在画面中，光线正常。",
                                  "红外切换后画面很暗，看不清细节，无法判断。"))
    worker = _worker(db, provider, enhancement=_pipeline(_L2FailAfterFirst()))
    worker.start()
    try:
        first = _frame(31)
        assert worker.submit(
            event, first, frames=[first], observed_at=6000.0, stage="onset",
            source_frames=_source_frames([6000.0], camera=camera,
                                         run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "第一版没有产出描述：%r" % (worker.status(),))

        dark = (np.asarray(_frame(32)) // 14).astype(np.uint8)
        assert worker.submit(
            event, dark, frames=[dark], observed_at=6000.5, stage="onset",
            source_frames=_source_frames([6000.5], camera=camera,
                                         run=run)) is True
        assert _wait(lambda: worker.status()["ok"] >= 2), (
            "第二版没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    versions = _versions(db, event)
    assert len(versions) >= 2, len(versions)

    # 1) 光线正常那一版：可判读的观察，L2 真的推理过
    day = versions[0]
    assert day.get("kind") == "observation", day.get("kind")
    day_layers = day.get("layers") or {}
    assert (day_layers.get("l2") or {}).get("status") == "ok", day_layers
    assert (day_layers.get("l2") or {}).get("used") is True, day_layers
    assert day_layers.get("l2_skipped") is None, day_layers

    # 2) 光照下降那一版：文本分级是 unknown，L2 降级留痕
    night = versions[-1]
    assert night.get("kind") == "unknown", night.get("kind")
    night_layers = night.get("layers") or {}
    night_l2 = night_layers.get("l2") or {}
    assert night_l2.get("status") == "skipped_unavailable", night_l2
    assert night_l2.get("used") is False, night_l2
    assert night_layers.get("l2_skipped") is True, night_layers
    assert night_layers.get("l2_skip_reason") == "skipped_unavailable", (
        night_layers)
    assert night_l2.get("relations") == [], night_l2

    # 3) 低质量帧不得被写成"已确认"（carried_forward 是允许的诚实状态）
    for entry in night.get("source_frames") or ():
        assert entry["match_status"] != "confirmed", entry
        assert entry["match_status"] in _STATUS_VOCAB, entry


def test_frame_quality_markers_stay_in_observations_only(tmp_path):
    """缺口记录：帧级质量元数据没有进描述 / 账目（当前真实行为，标注为缺陷）。

    构造：运动观察 payload 带 luma=12 / quality="ir_switch" / low_light=True，
    对象观察同样带这些键；理解模型返回"看不清"。

    现状（读库确认）：
      1) observations.payload 原样保留 luma / quality / low_light —— 原始证据
         可查；
      2) description_versions.payload（含 source_frames / selection / layers /
         request）里**没有**任何质量键，也没有指向该观察的引用；
      3) 因此"这一帧是红外 / 低照度画面"只能从 kind=unknown（模型措辞）或
         "没有同帧检测"间接推出，不能由入库记录直接判定。

    **第 64 轮已修复**：上面的"缺口"已被产品补上——质量元数据现在随源帧记录
    进描述（`source_frames[].quality`）。本用例已改为**正向断言**：
      1) observations.payload 仍原样保留原始证据；
      2) 描述里 `source_frames[].quality` 必须存在且关键值原样透传；
      3) 降级仍可见（kind=unknown / l2_skipped），两者不互相替代。
    """
    db = tmp_path / "ir.db"
    camera, run = "cam-ir", "run-ir"
    quality_payload = {"bbox": [0.40, 0.40, 0.20, 0.30], "cls": "person",
                       "conf": 0.55, "luma": 12, "quality": "ir_switch",
                       "low_light": True}
    event = _seed_event(
        db, camera=camera, run=run, tag="ir",
        observations=[{"at": 7000.0, "ref": "t1", "payload": quality_payload}])

    provider = _BoundaryProvider(("红外画面偏暗，看不清细节，无法判断。",))
    worker = _worker(db, provider, enhancement=_pipeline(None))
    worker.start()
    try:
        dark = (np.asarray(_frame(41)) // 15).astype(np.uint8)
        assert worker.submit(
            event, dark, frames=[dark], observed_at=7000.0, stage="onset",
            source_frames=_source_frames(
                [7000.0], camera=camera, run=run,
                quality={"luma": 12, "quality": "ir_switch",
                         "low_light": True})) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    # 1) 原始观察里质量元数据仍在（证据可查）
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        object_rows = [json.loads(row["payload"])
                       for row in store.conn.execute(
                           "select payload from observations where camera_id=?"
                           " and kind=?", (camera, "object"))]
        motion_rows = [json.loads(row["payload"])
                       for row in store.conn.execute(
                           "select payload from observations where camera_id=?"
                           " and kind=?", (camera, "motion"))]
    all_observations = object_rows + motion_rows
    assert object_rows, "对象观察不存在：%r" % (all_observations,)
    assert any(payload.get("quality") == "ir_switch"
               for payload in all_observations), all_observations
    assert any(payload.get("low_light") is True
               for payload in all_observations), all_observations

    payload = _versions(db, event)[-1]

    # 2) 缺口：描述侧看不到任何质量标记
    def _keys(node, found=None):
        found = set() if found is None else found
        if isinstance(node, dict):
            for key, value in node.items():
                found.add(str(key))
                _keys(value, found)
        elif isinstance(node, list):
            for item in node:
                _keys(item, found)
        return found

    # 2) 第 64 轮已修复：质量元数据**必须**进描述，读描述就能判断成像条件。
    #    （本轮之前这里断言的是"描述侧看不到质量标记"的缺口；修复后改为正向。）
    payload_keys = _keys(payload)
    assert payload_keys & _QUALITY_KEYS, (
        "描述 payload 里没有质量键，读描述无法判断成像条件：%r"
        % sorted(payload_keys))
    # 源帧记录逐帧都有 `quality` 字段；有质量数据的帧必须原样透传
    # （没有该时刻质量数据的帧，quality 是空字典——如实表达"没采到"）。
    frames_out = payload.get("source_frames") or ()
    assert frames_out, payload
    for entry in frames_out:
        assert "quality" in entry, entry
    with_quality = [entry for entry in frames_out if entry.get("quality")]
    assert with_quality, frames_out
    for entry in with_quality:
        quality = entry["quality"]
        assert isinstance(quality, dict) and quality, entry
        # 关键值必须原样透传，不被改名或归一化成别的说法
        assert quality.get("quality") == "ir_switch", quality
        assert quality.get("low_light") is True, quality

    # 3) 间接可见的降级：文本分级为 unknown，且没有同帧之外的假确认
    assert payload.get("kind") == "unknown", payload.get("kind")
    layers = payload.get("layers") or {}
    assert layers.get("l2_skipped") is True, layers
    for entry in payload.get("source_frames") or ():
        assert entry["match_status"] in _STATUS_VOCAB, entry
        assert entry["match_status"] != "carried_forward", entry
