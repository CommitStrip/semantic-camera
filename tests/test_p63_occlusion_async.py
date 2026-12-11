# -*- coding: utf-8 -*-
"""第 63 轮：遮挡下的不确定性、异步检测与源帧对齐（独立审计用例）。

本文件是**新增的独立用例**，不修改 scam/ 与既有 tests/。

验收口径：所有断言都读**生产入库结果**
（description_versions.payload 里的 source_frames / request / selection /
kind，以及 events.payload 里的 selection_ledger）或直接调用生产接口；
不用辅助函数返回值代替入库。

模型边界桩：需要走真实提交路径的用例只给一个"返回固定文本"的 provider 桩
（`_BoundaryProvider`），它不参与任何语义判读；增强链用例里的 L2 也只有
固定候选桩（`_L2Stub`）。其余全部走生产代码
（EventStore / EventProjector / UnderstandingWorker / EnhancementPipeline /
SelectionLedger）。

被测生产语义（读代码确认，非猜测）：
  - 源帧与对象观察的对齐只认**采样时刻毫秒键严格相等**
    （`l1_material.match_source_frame`，rule=`exact_ms`）；
  - 逐帧状态词表：confirmed / unknown / unmatched / carried_forward，
    "看不见/读不出"一律不得写成 confirmed；
  - 前向携带（更早一次真实检测）单独标 `carried_forward` +
    `match_delta_ms>0`，不得冒充同帧；
  - 覆盖受损（检测丢弃、门控跳过、预算淘汰）必须落在事件作用域的
    selection.gaps / complete=False 上。
"""

from __future__ import annotations

import json
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360

#: 逐帧/请求里允许出现的匹配状态词表（读库断言用，避免拼写漂移）。
_STATUS_VOCAB = {"confirmed", "unknown", "unmatched", "carried_forward"}


# ============ 基础构件 ============


def _frame(seed=0):
    """一张 640x360 合成帧：只为满足生产入口的最小像素门槛。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


class _BoundaryProvider:
    """模型边界桩：只返回一句固定文本，不做任何语义判读。"""

    def __init__(self, text="画面中有一名人员经过。"):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls += 1
        return {"text": self.text}


class _L2Stub:
    """L2 关系推理是模型能力，这里用明确标注的固定候选代替。"""

    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty

        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed_event(db, *, camera, run, t=1000.0, tag, observations=()):
    """真实投影器开一个事件，并挂上对象观察（可为零条）。

    observations: [{at, payload, ref?}]；payload 可为 dict 或原样字符串
    （字符串用于构造"数据坏掉/读不出"的观察）。
    对象观察的 observed_at 必须与源帧完全相同才算同帧 —— 这正是本文件
    要验证的对齐口径，所以这里由用例显式给出。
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
                payload = json.dumps(payload)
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


def _source_frames(stamps, *, camera, run):
    """生产提交入口要的源帧描述（身份、采样时刻、相机、批次）。"""
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
             "observed_at": stamp, "camera_id": camera, "run_id": run,
             "facts": ()}
            for stamp in stamps]


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _run_worker(db, event, stamps, *, camera, run, text=None, budget=None,
                enhancement=False, submit_kwargs=None):
    """走**真实提交路径**跑一次理解，返回 (payload, event_payload)。

    payload 取该事件最后一条描述版本（生产落库记录）；
    event_payload 取 events.payload（累计账目落库位置）。
    """
    from scam.understanding_worker import UnderstandingWorker

    provider = _BoundaryProvider(text or "画面中有一名人员经过。")
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if budget is not None:
        worker.l1_budget = budget
    if enhancement:
        from scam.p3_pipeline import EnhancementPipeline

        worker.enhancement = EnhancementPipeline(
            l2_runner=_L2Stub(), l4_fuser=lambda context, relations: None)
    worker.start()
    try:
        frames = [_frame(int(round(stamp * 1000)) % 251) for stamp in stamps]
        worker.submit(event, frames[-1], frames=frames,
                      observed_at=stamps[-1],
                      source_frames=_source_frames(stamps, camera=camera,
                                                   run=run),
                      **(submit_kwargs or {}))
        assert _wait(lambda: worker.status()["ok"] >= 1), (
            "理解线程没有产出描述：%r" % (worker.status(),))
    finally:
        worker.close(timeout_s=5.0)

    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        versions = store.description_versions(event)
        row = store.conn.execute(
            "select payload from events where event_id=?", (event,)).fetchone()
    assert versions, "事件没有落库描述"
    return (json.loads(versions[-1]["payload"]),
            json.loads((row["payload"] if row is not None else None) or "{}"))


def _images(payload):
    """最终请求清单（逐张：身份/时间/框数/状态）。落库必备字段。"""
    request = payload.get("request") or {}
    images = request.get("images") or []
    assert images, "落库缺少最终请求清单：%r" % (request,)
    return images


def _image_at(payload, t_ms):
    for entry in _images(payload):
        if entry.get("t_capture_ms") == t_ms:
            return entry
    raise AssertionError("请求清单里没有 %r 的图片：%r"
                         % (t_ms, [e.get("t_capture_ms")
                                   for e in _images(payload)]))


def _source_at(payload, observed_at):
    for entry in payload.get("source_frames") or ():
        if entry.get("observed_at") == observed_at:
            return entry
    raise AssertionError("source_frames 里没有 %r：%r"
                         % (observed_at,
                            [e.get("observed_at")
                             for e in payload.get("source_frames") or ()]))


def _selection(payload):
    selection = payload.get("selection")
    assert isinstance(selection, dict), "落库缺少累计选材账目：%r" % (payload,)
    return selection


def _gap_kinds(selection):
    return [gap.get("kind") for gap in selection.get("gaps") or ()]


# ============ 场景 3：遮挡下的不确定性 ============


def test_occluded_frames_never_recorded_as_confirmed(tmp_path):
    """对象短暂消失：后帧不得写成 confirmed，也不得冒充"确认无对象"。

    构造：1000.0 有两个对象观察；1001.0 / 1002.0 两帧**没有任何**对象
    观察（对象被遮挡/丢失）。断言全部来自落库描述：
      - 1000.0 的源帧与请求项是 confirmed 且 n_boxes=2；
      - 1001.0 / 1002.0 既不是 confirmed，也没有被写成 no_objects；
      - 请求清单里后两帧的框数为 0（不借用前帧的框）。
    """
    db = tmp_path / "occlusion.db"
    camera, run = "cam-occl", "run-occl"
    event = _seed_event(
        db, camera=camera, run=run, tag="occl",
        observations=[
            {"at": 1000.0, "ref": "p1",
             "payload": {"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}},
            {"at": 1000.0, "ref": "p2",
             "payload": {"bbox": [0.45, 0.45, 0.20, 0.20], "cls": "person"}},
        ])
    payload, _ = _run_worker(
        db, event, [1000.0, 1001.0, 1002.0], camera=camera, run=run)

    # 1) 有检测的那一帧：confirmed 且真的带着 2 个框
    first = _source_at(payload, 1000.0)
    assert first["n_boxes"] == 2, first
    assert first["match_status"] == "confirmed", first
    assert first["facts"] == ["person×2"], first
    first_image = _image_at(payload, 1000000)
    assert first_image["match_status"] == "confirmed", first_image
    assert first_image["n_boxes"] == 2, first_image

    # 2) 对象消失的两帧：绝不能是 confirmed（"看不见"≠"已确认"）
    for t_ms in (1001000, 1002000):
        image = _image_at(payload, t_ms)
        assert image["n_boxes"] == 0, image
        assert image["match_status"] != "confirmed", image
        assert image["match_status"] in _STATUS_VOCAB, image
        assert image["facts"] == [], image
        # 没有明确负检证据就不能声称"确认没有对象"
        assert image["match_status"] != "no_objects", image

    absent = [_image_at(payload, 1001000)["match_status"],
              _image_at(payload, 1002000)["match_status"]]
    assert all(status in ("unknown", "unmatched") for status in absent), absent

    # 3) 源帧记录同样如实（逐帧可见，而不是只有一张总账）
    source_frames = payload.get("source_frames") or ()
    assert len(source_frames) == 3, source_frames
    for entry in source_frames[1:]:
        assert entry["match_status"] != "confirmed", entry
        assert entry["n_boxes"] == 0, entry
        assert entry["facts"] == [], entry

    # 4) 边界如实记录：**纯遮挡**（三帧都在预算内、没有检测丢弃）在生产实现
    #    里不产生覆盖缺口 —— 账目 complete 仍可能为 True。因此"对象消失"
    #    这件事必须由**逐帧状态**承载，不能指望账目的 complete 表达它。
    selection = _selection(payload)
    final_ids = [item.get("frame_id") for item in selection.get("final") or ()]
    assert len(final_ids) == 3, (final_ids, selection)
    # 三帧都被处理过（不是被静默丢掉），但其中两帧状态非 confirmed。
    assert payload["request"]["n_images"] == 3, payload["request"]
    if selection.get("complete") is True:
        # complete=True 只说明"没有覆盖缺口"，绝不等于"三帧都确认有对象"
        assert "detection_dropped" not in _gap_kinds(selection), selection
        assert all(entry["match_status"] != "confirmed"
                   for entry in source_frames[1:]), source_frames
    else:
        # 若生产实现把遮挡记成覆盖缺口，则必须**同时**留下可审计的 gap
        assert _gap_kinds(selection), selection


def test_status_vocabulary_separates_observation_from_unknown(tmp_path):
    """confirmed / unknown / unmatched / carried_forward 必须能在库里区分。

    四个事件（互不相同 camera+run，同一库）分别制造：
      1) 同毫秒且有可读框        -> confirmed（delta 0，带 2 个框）
      2) 同毫秒但观察读不出       -> unknown（匹配到帧，但没有有效内容）
      3) 事件里有观察但不是此帧   -> unmatched（报最近距离）
      4) 本批帧都没有观察，更早有 -> carried_forward（陈旧度>0）
    断言全部读落库 payload 的 request.images 与 source_frames。
    """
    db = tmp_path / "status.db"

    # 1) confirmed
    event_ok = _seed_event(
        db, camera="cam-ok", run="run-ok", tag="ok",
        observations=[
            {"at": 1000.0, "ref": "p1",
             "payload": {"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}},
            {"at": 1000.0, "ref": "p2",
             "payload": {"bbox": [0.50, 0.50, 0.20, 0.20], "cls": "person"}},
        ])
    payload_ok, _ = _run_worker(db, event_ok, [1000.0],
                                camera="cam-ok", run="run-ok")
    image_ok = _image_at(payload_ok, 1000000)
    assert image_ok["match_status"] == "confirmed", image_ok
    assert image_ok["match_rule"] == "exact_ms", image_ok
    assert image_ok["match_delta_ms"] == 0, image_ok
    assert image_ok["n_boxes"] == 2, image_ok
    source_ok = _source_at(payload_ok, 1000.0)
    assert source_ok["match_status"] == "confirmed", source_ok
    assert source_ok["n_boxes"] == 2, source_ok

    # 2) 同毫秒但内容读不出：unknown（不是 confirmed，也不是 unmatched）
    event_blind = _seed_event(
        db, camera="cam-blind", run="run-blind", tag="blind",
        observations=[{"at": 1000.0, "payload": "not-json"}])
    payload_blind, _ = _run_worker(db, event_blind, [1000.0],
                                   camera="cam-blind", run="run-blind")
    image_blind = _image_at(payload_blind, 1000000)
    assert image_blind["match_status"] == "unknown", image_blind
    assert image_blind["n_boxes"] == 0, image_blind
    assert image_blind["match_rule"] == "exact_ms", image_blind
    # 匹配到的是这一帧（距离 0），只是读不出对象 —— 与"不是此帧"区分开
    assert image_blind["match_delta_ms"] == 0, image_blind
    assert _source_at(payload_blind, 1000.0)["match_status"] == "unknown", \
        _source_at(payload_blind, 1000.0)

    # 3) 事件里有观察，但都不在这一帧：unmatched + 最近距离
    event_late = _seed_event(
        db, camera="cam-late", run="run-late", tag="late",
        observations=[{"at": 1000.5, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_late, _ = _run_worker(db, event_late, [1000.0],
                                  camera="cam-late", run="run-late")
    image_late = _image_at(payload_late, 1000000)
    assert image_late["match_status"] == "unmatched", image_late
    assert image_late["n_boxes"] == 0, image_late
    assert image_late["match_delta_ms"] == 500, image_late
    assert _source_at(payload_late, 1000.0)["match_status"] == "unmatched", \
        _source_at(payload_late, 1000.0)

    # 4) 本批帧都没有自己的观察，但更早有一次真实检测：carried_forward
    event_stale = _seed_event(
        db, camera="cam-stale", run="run-stale", tag="stale",
        observations=[{"at": 1000.0, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_stale, _ = _run_worker(db, event_stale, [1001.0, 1002.0],
                                   camera="cam-stale", run="run-stale")
    image_carried = _image_at(payload_stale, 1002000)
    assert image_carried["match_status"] == "carried_forward", image_carried
    assert image_carried["match_rule"] == "carry_forward_stale", image_carried
    # 携带必须露出真实陈旧度，不能显示成"距离 0"
    assert image_carried["match_delta_ms"] == 2000, image_carried
    assert image_carried["match_delta_ms"] > 0, image_carried
    assert image_carried["n_boxes"] == 1, image_carried
    source_carried = _source_at(payload_stale, 1002.0)
    assert source_carried["match_status"] == "carried_forward", source_carried
    assert source_carried["match_delta_ms"] == 2000, source_carried

    # 四种状态在库里确实互不相同（不是同一个词打天下）
    statuses = {image_ok["match_status"], image_blind["match_status"],
                image_late["match_status"], image_carried["match_status"]}
    assert statuses == _STATUS_VOCAB, statuses


def test_occlusion_loss_leaves_gap_or_incomplete_ledger(tmp_path):
    """遮挡期的覆盖受损必须落在事件作用域账目上，不能写成干净完整。

    三条生产路径分别验证：
      1) 快系统侧检测被丢弃（submit 的 detection_drops）→ gaps 里有
         detection_dropped，complete=False，且 events.payload 里同样可见；
      2) 预算不足（增强链 + 材料预算）→ gaps 里有 budget_insufficient，
         dropped 里能查到被淘汰的那一帧，complete=False；
      3) 显式缺帧位（遮挡期取不到变化前帧）→ payload.missing_frames 留痕。
    """
    db = tmp_path / "gaps.db"

    # 1) 检测丢弃：这段时间漏了检测，事件历史必须看得出覆盖受损
    camera, run = "cam-drop", "run-drop"
    event = _seed_event(
        db, camera=camera, run=run, tag="drop",
        observations=[{"at": 1000.0, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload, event_payload = _run_worker(
        db, event, [1000.0, 1001.0, 1002.0], camera=camera, run=run,
        submit_kwargs={"detection_drops": 4, "gated_skips": 3})
    selection = _selection(payload)
    assert selection["complete"] is False, selection
    assert "detection_dropped" in _gap_kinds(selection), selection["gaps"]
    dropped_gap = [gap for gap in selection["gaps"]
                   if gap.get("kind") == "detection_dropped"]
    assert dropped_gap[0]["detail"]["count"] == 4, dropped_gap
    assert selection.get("detection_drops") == 4, selection
    # 门控跳过同样是覆盖证据，不能只活在进程级计数里
    assert "detection_gated" in _gap_kinds(selection), selection["gaps"]
    # 同一份缺口在事件 payload 的累计账目里也落库了
    ledger = event_payload.get("selection_ledger") or {}
    assert ledger.get("complete") is False, ledger
    assert "detection_dropped" in [gap.get("kind")
                                  for gap in ledger.get("gaps") or ()], ledger

    # 2) 预算不足：有候选没进理解，必须留缺口 + 可审计的淘汰明细
    from scam.slow_path import L1Budget

    camera_b, run_b = "cam-budget", "run-budget"
    event_budget = _seed_event(
        db, camera=camera_b, run=run_b, tag="budget",
        observations=[
            {"at": 1000.0, "ref": "p1",
             "payload": {"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}},
            {"at": 1000.0, "ref": "p2",
             "payload": {"bbox": [0.50, 0.50, 0.20, 0.20], "cls": "person"}},
        ])
    payload_budget, event_payload_budget = _run_worker(
        db, event_budget, [1000.0, 1001.0, 1002.0],
        camera=camera_b, run=run_b, enhancement=True,
        budget=L1Budget(max_frames=2, max_crops=1, crop_max_side=64,
                        material_frames=2))
    selection_budget = _selection(payload_budget)
    assert selection_budget["complete"] is False, selection_budget
    assert "budget_insufficient" in _gap_kinds(selection_budget), \
        selection_budget["gaps"]
    assert selection_budget["budget_gaps"] >= 1, selection_budget
    evicted = [item for item in selection_budget["dropped"]
               if item.get("reason") == "budget_exhausted"]
    assert evicted, selection_budget["dropped"]
    # 被淘汰的是遮挡之后那一帧（1002.0），身份与时刻都留在账目里
    assert evicted[0]["observed_at"] == 1002.0, evicted
    # 事件 payload 的账目同样不是"干净完整"
    ledger_budget = event_payload_budget.get("selection_ledger") or {}
    assert ledger_budget.get("complete") is False, ledger_budget

    # 3) 显式缺帧位（遮挡期取不到变化前帧）必须落库留痕，不能静默当成"只送了 1 帧"
    camera_m, run_m = "cam-missing", "run-missing"
    event_missing = _seed_event(
        db, camera=camera_m, run=run_m, tag="missing",
        observations=[{"at": 1000.0, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_missing, _ = _run_worker(
        db, event_missing, [1000.0], camera=camera_m, run=run_m,
        submit_kwargs={"missing_frames": ("pre_frame",)})
    assert payload_missing.get("missing_frames") == ["pre_frame"], \
        payload_missing.get("missing_frames")
    # 缺帧是**证据不足**的记录：不能因为只有一张图就当作材料完整无缺
    assert payload_missing["request"]["n_images"] == 1, \
        payload_missing["request"]


def test_unknown_text_is_classified_unknown_not_confirmed(tmp_path):
    """遮挡语境下"看不清/不确定"必须判 unknown；主断言读落库 kind。

    observation / inference / unknown 三类分别用三个事件（同一库）走真实
    提交，断言 payload["kind"] 与 provider 文本的措辞级别一致；同时直接
    核对生产词表（classify_text）覆盖遮挡相关措辞。
    """
    from scam.understanding_worker import UnderstandingWorker

    db = tmp_path / "kind.db"
    cases = (
        ("obs", "画面中有一名人员经过。", "observation"),
        ("inf", "画面中可能有一名人员经过。", "inference"),
        ("unk", "画面被遮挡，看不清是否有人员，无法判断。", "unknown"),
    )
    seen = {}
    for tag, text, expected in cases:
        camera, run = "cam-%s" % tag, "run-%s" % tag
        event = _seed_event(
            db, camera=camera, run=run, tag=tag,
            observations=[{"at": 1000.0, "ref": "p1",
                           "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                       "cls": "person"}}])
        payload, _ = _run_worker(db, event, [1000.0], camera=camera, run=run,
                                 text=text)
        # 主断言：production 落库的 kind 就是词表值
        assert payload["kind"] == expected, (tag, payload.get("kind"), payload)
        assert payload["kind"] in ("observation", "inference", "unknown")
        # 遮挡文本不得被当成"确认的观察"
        if expected == "unknown":
            assert payload["kind"] != "observation", payload
        seen[tag] = payload["kind"]

    assert seen == {"obs": "observation", "inf": "inference",
                    "unk": "unknown"}, seen

    # 词表本身（生产接口）：遮挡/不确定措辞必须是 unknown
    for text in ("画面被遮挡，看不清是否有人员", "细节不足，无法判断",
                 "不确定是否有人员", "无法确定遮挡物是什么"):
        assert UnderstandingWorker.classify_text(text) == "unknown", text
    # 反过来：推测语气是 inference，不是 unknown，也不是 observation
    assert UnderstandingWorker.classify_text("大概是有人拿走了物品") == \
        "inference"
    assert UnderstandingWorker.classify_text("画面中有一名人员走过") == \
        "observation"


# ============ 场景 4：异步检测与源帧对齐 ============


def test_exact_millisecond_alignment_is_confirmed(tmp_path):
    """同一毫秒的对齐：confirmed，且 n_boxes>0，delta 为 0。"""
    db = tmp_path / "align.db"
    camera, run = "cam-align", "run-align"
    event = _seed_event(
        db, camera=camera, run=run, tag="align",
        observations=[
            {"at": 1000.0, "ref": "p1",
             "payload": {"bbox": [0.10, 0.10, 0.20, 0.30], "cls": "person"}},
            {"at": 1000.0, "ref": "p2",
             "payload": {"bbox": [0.55, 0.55, 0.15, 0.15], "cls": "person"}},
        ])
    payload, _ = _run_worker(db, event, [1000.0], camera=camera, run=run)

    image = _image_at(payload, 1000000)
    assert image["match_status"] == "confirmed", image
    assert image["n_boxes"] > 0, image
    assert image["n_boxes"] == 2, image
    assert image["match_rule"] == "exact_ms", image
    assert image["match_delta_ms"] == 0, image
    assert image["facts"] == ["person×2"], image

    source = _source_at(payload, 1000.0)
    assert source["match_status"] == "confirmed", source
    assert source["n_boxes"] == 2, source
    assert source["match_delta_ms"] == 0, source


def test_one_millisecond_offset_is_not_the_same_frame(tmp_path):
    """只差 1ms 也不是同帧：不得 confirmed；要么无框，要么诚实携带且 delta>0。

    两个方向都验（观察晚 1ms / 早 1ms），断言读落库请求清单与源帧记录。
    """
    db = tmp_path / "offset.db"

    # 1) 观察比源帧晚 1ms：不是这一帧 -> unmatched，delta=1，无框
    camera_late, run_late = "cam-1ms-late", "run-1ms-late"
    event_late = _seed_event(
        db, camera=camera_late, run=run_late, tag="late1ms",
        observations=[{"at": 1000.001, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_late, _ = _run_worker(db, event_late, [1000.0],
                                  camera=camera_late, run=run_late)
    image_late = _image_at(payload_late, 1000000)
    assert image_late["match_status"] != "confirmed", image_late
    assert image_late["n_boxes"] == 0, image_late
    assert image_late["match_status"] == "unmatched", image_late
    assert image_late["match_delta_ms"] == 1, image_late
    assert image_late["match_rule"] == "exact_ms", image_late
    assert image_late["facts"] == [], image_late

    # 2) 观察比源帧早 1ms：也不是同帧 -> carried_forward，delta=1（>0），不得 confirmed
    camera_early, run_early = "cam-1ms-early", "run-1ms-early"
    event_early = _seed_event(
        db, camera=camera_early, run=run_early, tag="early1ms",
        observations=[{"at": 999.999, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_early, _ = _run_worker(db, event_early, [1000.0],
                                   camera=camera_early, run=run_early)
    image_early = _image_at(payload_early, 1000000)
    assert image_early["match_status"] != "confirmed", image_early
    assert image_early["match_status"] == "carried_forward", image_early
    assert image_early["match_rule"] == "carry_forward_stale", image_early
    assert image_early["match_delta_ms"] == 1, image_early
    assert image_early["match_delta_ms"] > 0, image_early
    # 携带来的框必须标成"携带"，不能冒充同帧取框
    source_early = _source_at(payload_early, 1000.0)
    assert source_early["match_status"] == "carried_forward", source_early
    assert source_early["match_delta_ms"] == 1, source_early
    assert source_early["box_source"] == "carried_forward", source_early


def test_late_detection_not_attributed_to_earlier_frame(tmp_path):
    """迟到检测（观察时刻晚于源帧）不得被错配成早先源帧的框。"""
    db = tmp_path / "late.db"
    camera, run = "cam-late-detect", "run-late-detect"
    event = _seed_event(
        db, camera=camera, run=run, tag="latedetect",
        observations=[{"at": 1005.0, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload, _ = _run_worker(db, event, [1000.0, 1001.0],
                             camera=camera, run=run)

    images = _images(payload)
    # 迟到的那次检测不是任何一张源帧的框
    for image in images:
        assert image["match_status"] != "confirmed", image
        assert image["n_boxes"] == 0, image
        assert image["facts"] == [], image
        assert image["match_status"] in ("unmatched", "unknown"), image
    # 最近距离要如实反映"晚了 4000ms"，而不是 0（对不上就必须露出距离）
    assert _image_at(payload, 1001000)["match_delta_ms"] == 4000, \
        _image_at(payload, 1001000)
    # 首帧的匹配元信息在生产实现里可能为空（那一次统一匹配落在别的帧上）。
    # 空表示"没有可归属的距离"，同样不许写成 0 —— 0 就是"同帧"的意思。
    first_delta = _image_at(payload, 1000000)["match_delta_ms"]
    assert first_delta != 0, _image_at(payload, 1000000)
    assert first_delta in (None, 5000), _image_at(payload, 1000000)
    # 迟到检测也不能被塞进请求清单冒充一帧源图
    assert [image["t_capture_ms"] for image in images] == [1000000, 1001000]

    # 源帧记录同样没有任何一帧被标成 confirmed
    for entry in payload.get("source_frames") or ():
        assert entry["match_status"] != "confirmed", entry
        assert entry["n_boxes"] == 0, entry


def test_misalignment_recorded_as_unknown_or_gap(tmp_path):
    """对不齐时的账目：要么如实未知，要么留下覆盖缺口，不得静默正常。

    1) 事件里根本没有对象观察 → 状态 unknown（不是 confirmed / no_objects），
       且 match_delta_ms 为空（没有可比的距离，就不编一个 0）。
    2) 观察时刻与源帧完全不同（1000 vs 5000）→ unmatched + 大距离；
       同时快系统侧检测丢弃留下 gaps，complete=False。
    """
    db = tmp_path / "misalign.db"

    # 1) 完全没有观察：未知，不是"确认无对象"
    camera_none, run_none = "cam-noobs", "run-noobs"
    event_none = _seed_event(db, camera=camera_none, run=run_none,
                            tag="noobs", observations=[])
    payload_none, _ = _run_worker(db, event_none, [1000.0],
                                  camera=camera_none, run=run_none)
    image_none = _image_at(payload_none, 1000000)
    assert image_none["match_status"] == "unknown", image_none
    assert image_none["n_boxes"] == 0, image_none
    assert image_none["match_rule"] == "exact_ms", image_none
    assert image_none["match_delta_ms"] is None, image_none
    assert image_none["match_status"] != "no_objects", image_none

    # 2) 完全不同的时刻 + 检测丢弃：unmatched + gaps
    camera_far, run_far = "cam-far", "run-far"
    event_far = _seed_event(
        db, camera=camera_far, run=run_far, tag="far",
        observations=[{"at": 5000.0, "ref": "p1",
                       "payload": {"bbox": [0.10, 0.10, 0.20, 0.30],
                                   "cls": "person"}}])
    payload_far, event_payload_far = _run_worker(
        db, event_far, [1000.0], camera=camera_far, run=run_far,
        submit_kwargs={"detection_drops": 2})
    image_far = _image_at(payload_far, 1000000)
    assert image_far["match_status"] == "unmatched", image_far
    assert image_far["n_boxes"] == 0, image_far
    assert image_far["match_delta_ms"] == 4000000, image_far

    selection = _selection(payload_far)
    assert selection["complete"] is False, selection
    assert "detection_dropped" in _gap_kinds(selection), selection["gaps"]
    ledger = event_payload_far.get("selection_ledger") or {}
    assert ledger.get("complete") is False, ledger
    assert (ledger.get("gaps") or ()), ledger
