# -*- coding: utf-8 -*-
"""第 65 轮：「只拷贝已有源帧字典、没有帧事实」这条分支也要补全质量与匹配状态。

## 只读确认结论（读代码 + 实跑，非猜测）

`scam/understanding_worker.py` 里有两处同形分支，都是"item 有
`source_frames` 但**没有** `frame_facts`"时直接 `dict(sf)` 复制：

  * `_selection_payload(item, frames)` 的 `else:` 分支（主落库路径）；
  * `_persist_description(...)` 的 `elif _source_frames:` 分支
    （习惯化复用 `source="pattern"` 那条路径）。

相对的是 `if records:` 分支：它逐条补齐
`"match_status": _frame_status_of(rec)` 与 `"quality": _frame_quality_of(rec)`，
且 `_frame_quality_of` 对"没有质量数据"如实返回 `{}`。

**本轮只读确认结果：这两处 raw-copy 分支都没有加兜底**（截至本文件写入时，
代码里仍是 `payload["source_frames"] = [dict(sf) for sf in sources ...]`）。
本文件的断言因此是**针对契约的红灯用例**：它锁定"两条分支口径必须一致"，
在缺陷修复前应当失败。缺陷本身不在本文件范围内改（本文件只创建这一个
测试文件，不动 `scam/`）。

## 这条分支在生产是否可达

**可达，但只在退化输入下可达；收敛主流程不走它。**

  * 生产入口 `UnderstandingWorker.submit(..., frames=..., source_frames=...)`
    用 `_build_frame_facts` 把裸帧变成逐帧记录，赋给 `item["frame_facts"]`；
  * 只要传入的 `frames` 里**没有一帧可用**（`frames_to_facts` 会先过滤掉
    `None`），`_selected_facts` 就是 `[]`，而 `item["source_frames"]`
    照旧非空 → item 落进 raw-copy 分支；此时 `frame_bgr` 仍是真实帧，
    描述照常落库。下面的 `test_production_submit_...` 就是按这条路径
    **真实跑完 submit → 队列 → _understand → 入库**，不是调私有函数顶替。
  * `nvr_runtime._submit_understanding` 里 `frames` 恒含真实帧
    （`frames.append(frame)` 无条件执行），因此**主流程不会**经过该分支。
    它是一条防御性/兼容性路径，本文件如实按这个定位来验收，不夸大成
    "主流程在测它"。

## 生产形状的源帧字典（构造依据）

`nvr_runtime._source_frame_records` 逐条产出：

  * 身份：`source_id`/`observed_at`/`camera_id`/`run_id`/`event_id`；
  * 事实：`facts`/`facts_status`；
  * 匹配：`match_status`（词表值，**该函数保证非 None**）/
    `match_rule`/`match_delta_ms`/`match_n_seen`；
  * 框：`boxes`/`labels`/`confidences` 恒为空（框由 worker 在 handoff 阶段取）；
  * 质量：`quality` = `_quality_at(...)`，**该时刻没有成像条件时为 None**。

所以生产形状下 raw-copy 分支的两个实际缺口是：
  (a) `quality` 可能是 `None`，而 frame_facts 分支给的是 `{}`；
  (b) 传入字典若本身缺 `match_status`（调用方不保证），这里不做兜底。

## 验收口径

主断言读**生产入库结果**（`description_versions.payload` 的
`source_frames`），不用辅助函数返回值代替入库。函数级用例只用于做
"两条分支在同一输入下语义一致"的对照。

模型边界桩：只给一个"返回固定文本"的 provider 桩（`_BoundaryProvider`），
它不参与任何语义判读；其余全部走生产代码（EventStore / EventProjector /
UnderstandingWorker / _selection_payload / _persist_description）。
"""

from __future__ import annotations

import json
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360

#: 逐帧匹配状态词表（与 `scam/l1_material.py` 的 MATCH_* 常量同口径）。
_STATUS_VOCAB = frozenset({"confirmed", "unknown", "unmatched",
                           "carried_forward"})

#: `_frame_quality_of` 的透传白名单（质量元数据只允许这些键）。
_QUALITY_KEYS = ("luma", "brightness", "quality", "low_light",
                 "ir_mode", "night")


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


def _seed_event(db, *, camera, run, t=1000.0, tag):
    """真实投影器开一个事件（不挂对象观察：本文件不测框匹配）。"""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion", observed_at=t,
            frame_id="f0-%s" % tag))
        opened = [d.event_id for d in decisions if d.action == "opened"]
        assert opened, "投影器没有开出事件：%r" % (decisions,)
        return opened[-1]


def _source_frame(stamp, *, camera, run, quality=None, facts=(),
                  match_status="unknown"):
    """**生产形状**的源帧字典（对齐 nvr_runtime._source_frame_records）。

    `quality` 键始终存在：该时刻没有成像条件时生产给的就是 `None`
    （`_quality_at` 返回 None），而不是删掉这个键。
    """
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp,
            "camera_id": camera,
            "run_id": run,
            "event_id": "evt",
            "facts": tuple(facts),
            "facts_status": "frame_matched" if facts else "no_frame_match",
            "match_status": match_status,
            "match_rule": "exact_ms",
            "match_delta_ms": 0,
            "match_n_seen": 0,
            "boxes": (),
            "labels": (),
            "confidences": (),
            "quality": (dict(quality) if quality is not None else None)}


def _partial_source(stamp, *, camera, run):
    """**不完整**的源帧字典：缺 match_status / quality 键。

    生产形状保证这些键存在，但 raw-copy 分支接受任意字典；调用方少给一个
    键时，这里若不做兜底，库里就会出现"没判过"与"没采到"无法区分。
    """
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp,
            "camera_id": camera,
            "run_id": run,
            "facts": ()}


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _worker(db, *, provider=None):
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(
        str(db), provider if provider is not None else _BoundaryProvider(),
        model_ref="synthetic")
    worker.block_when_full = True
    return worker


def _versions(db, event):
    """该事件的全部描述版本 payload（只读数据库）。"""
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        rows = store.description_versions(event)
    return [json.loads(row["payload"] or "{}") for row in rows]


def _source_entries(payload):
    """落库 payload 里的 source_frames（生产入库记录）。"""
    entries = payload.get("source_frames")
    assert isinstance(entries, list) and entries, (
        "落库缺 source_frames：%r" % (sorted(payload),))
    return entries


def _assert_complete(entry, *, where=""):
    """逐帧断言：match_status 必有值且在词表内；quality 必为字典。"""
    status = entry.get("match_status")
    assert status is not None, (
        "%s：source_frames 条目缺 match_status（None/缺失会被读成「没判过」）："
        "%r" % (where, entry))
    assert status in _STATUS_VOCAB, (
        "%s：match_status=%r 不在词表 %r 内：%r"
        % (where, status, sorted(_STATUS_VOCAB), entry))
    assert "quality" in entry, (
        "%s：source_frames 条目缺 quality 键（缺键与「没采到」无法区分）：%r"
        % (where, entry))
    quality = entry.get("quality")
    assert isinstance(quality, dict), (
        "%s：quality 不是字典（该帧没有成像条件时应为 {}，不得为 None）：%r"
        % (where, entry))


# ============ 1. 入库级：生产 submit 走到 raw-copy 分支 ============


def test_production_submit_without_frame_facts_lands_status_and_quality(
        tmp_path):
    """生产 submit → 落库：没有帧事实时也必须补齐 status 与 quality。

    构造（真实生产链路）：事件由真实 EventProjector 开出；`submit` 的
    `frames` 只含一个**不可用**元素（None），`frames_to_facts` 过滤后得到
    0 条记录 → `item["frame_facts"] == []`；`source_frames` 按生产形状
    下发两条（第一条带完整质量元数据、第二条没有成像条件即质量 None）。
    于是 item 落进 `_selection_payload` 的 raw-copy 分支，描述照常落库。

    断言（读库 `description_versions.payload`）：
      1) 描述确实落库，`source_frames` 两条，身份/时刻原样；
      2) 每条 `match_status` 非 None 且在词表内（生产形状本就带值，
         这里锁定它不被这条分支弄丢）；
      3) 每条 `quality` 都是字典；有数据那条的键值原样，
         无数据那条是 `{}`（不是 None —— 与 frame_facts 分支同口径）。
    """
    db = tmp_path / "p65_fallback_submit.db"
    camera, run = "cam-p65-fb", "run-p65-fb"
    event = _seed_event(db, camera=camera, run=run, tag="p65fb")

    quality = {"luma": 12.5, "brightness": 0.18, "quality": "low",
               "low_light": True, "ir_mode": "on", "night": False}
    sources = [_source_frame(1000.0, camera=camera, run=run,
                             quality=quality),
               _source_frame(1001.0, camera=camera, run=run)]

    worker = _worker(db)
    worker.start()
    try:
        assert worker.submit(event, _frame(1), observed_at=1001.0,
                             stage="onset", frames=[None],
                             source_frames=sources) is True, (
            "生产入口拒绝了这次提交（本用例要靠它走到 raw-copy 分支）")
        assert _wait(lambda: (worker.status()["ok"] >= 1
                              or worker.status()["failed"] >= 1)), (
            "理解线程没有出结果：%r" % (worker.status(),))
        status = worker.status()
    finally:
        worker.close(timeout_s=5.0)
    assert status["ok"] >= 1, "理解失败，没有落库描述：%r" % (status,)

    versions = _versions(db, event)
    assert versions, "事件没有落库描述"
    entries = _source_entries(versions[-1])

    # 1) 落的是下发的那两条
    assert [e.get("observed_at") for e in entries] == [1000.0, 1001.0], entries
    assert [e.get("source_id") for e in entries] == [
        "frame:%s:%s:1000.000" % (camera, run),
        "frame:%s:%s:1001.000" % (camera, run)], entries

    # 2)/3) 逐帧字段齐全（本用例的核心契约）
    for entry in entries:
        _assert_complete(entry, where="生产 raw-copy 分支")

    # 3b) 质量值必须原样透传；没有数据的那条必须是空字典而不是 None
    assert entries[0]["quality"] == quality, (
        "质量元数据没有原样透传：%r != %r"
        % (entries[0]["quality"], quality))
    assert entries[1]["quality"] == {}, (
        "没有成像条件的帧 quality 应为空字典：%r" % (entries[1]["quality"],))

    # 4) 分支见证：同形状再算一次，结果必须与落库完全一致
    from scam.understanding_worker import _selection_payload

    again = _selection_payload({"source_frames": tuple(sources)}, [_frame(1)])
    assert json.loads(json.dumps(again["source_frames"])) == entries, (
        "落库条目与 _selection_payload 在同形状下的输出不一致：%r vs %r"
        % (entries, again["source_frames"]))


def test_production_partial_source_dict_is_completed_on_landing(tmp_path):
    """**不完整**的源帧字典（缺 status/quality 键）落到库里也不能缺字段。

    这条分支接受任意字典；调用方少给键时若不做兜底，读库的人就会看到
    `match_status` 缺失。用真实 `_persist_description` 经真实 store 落库，
    再读回断言（入库级证据，不是函数返回值）。
    """
    db = tmp_path / "p65_fallback_partial.db"
    camera, run = "cam-p65-pa", "run-p65-pa"
    event = _seed_event(db, camera=camera, run=run, tag="p65pa")

    from scam.event_store import EventStore

    worker = _worker(db)
    item = {"stage": "onset",
            "source_frames": (_partial_source(4000.0, camera=camera, run=run),),
            "evidence_refs": ()}
    with EventStore(str(db)) as store:
        worker._persist_description(store, event, item,
                                    "画面中有一名人员经过。",
                                    [_frame(3)], ())

    entries = _source_entries(_versions(db, event)[-1])
    assert len(entries) == 1, entries
    _assert_complete(entries[0], where="缺键源帧字典入库")


# ============ 2. 入库级：_persist_description 的 elif 分支 ============


def test_persist_description_branch_lands_status_and_quality(tmp_path):
    """`_persist_description` 的 `elif _source_frames:` 分支同样要补齐。

    这条分支在生产由**习惯化复用**（`source="pattern"`）走到：命中的是
    已确认过的描述文本，item 可能只有源帧字典、没有逐帧记录。
    这里用真实 EventStore 落库后读回。

    断言（读库）：
      1) 版本落库、`source` 为 pattern（证明走的是这条分支）；
      2) 逐帧 `match_status` 非 None 且在词表内；`quality` 是字典；
      3) 带质量数据那条的关键值原样；
      4) 调用方**自带**的 status 不被覆盖（`"unmatched"` 必须保留）。
    """
    db = tmp_path / "p65_fallback_persist.db"
    camera, run = "cam-p65-pp", "run-p65-pp"
    event = _seed_event(db, camera=camera, run=run, tag="p65pp")

    quality = {"luma": 3.5, "low_light": True}
    sources = [_source_frame(2000.0, camera=camera, run=run,
                             quality=quality, facts=("person×1",),
                             match_status="confirmed"),
               _source_frame(2001.0, camera=camera, run=run,
                             match_status="unmatched")]

    from scam.event_store import EventStore

    worker = _worker(db)
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event,
            {"stage": "onset", "source_frames": tuple(sources),
             "evidence_refs": ()},
            "画面中有一名人员经过。", [_frame(2)], ())

    versions = _versions(db, event)
    assert versions, "没有落库描述版本"
    payload = versions[-1]
    entries = _source_entries(payload)
    assert len(entries) == 2, entries

    for entry in entries:
        _assert_complete(entry, where="_persist_description raw-copy 分支")

    assert entries[0]["quality"] == quality, (
        "质量元数据没有原样透传：%r != %r"
        % (entries[0]["quality"], quality))
    assert entries[1]["quality"] == {}, (
        "没有成像条件的帧 quality 应为空字典：%r" % (entries[1]["quality"],))

    # 4) 调用方自带 status 必须原样保留，不被兜底改写
    assert entries[1]["match_status"] == "unmatched", (
        "调用方给出的 match_status 被覆盖了：%r" % (entries[1],))
    assert entries[0]["match_status"] == "confirmed", entries[0]


# ============ 3. 两条分支在同一输入下语义一致 ============


def test_two_branches_agree_on_status_and_quality():
    """同一帧、同一质量数据：frame_facts 分支与 raw-copy 分支必须同义。

    不是"元组相等"而是"语义相同"：status 落在同一词表项，quality 键值逐项
    相同。函数级对照，用来锁定两条分支的口径差（生产入库的那两条用例已经
    从库里证明了同一个差）。

    逐例断言：有框无显式状态 → 两边 confirmed；无框无状态 → 两边 unknown；
    显式状态（unmatched / carried_forward）→ 两边原样。
    """
    from scam.l1_material import FrameFact
    from scam.understanding_worker import _selection_payload

    frames = [_frame(4)]
    quality = {"luma": 7.5, "ir_mode": "off", "night": True}

    cases = [
        (None, ((10, 10, 40, 60),), "confirmed"),
        (None, (), "unknown"),
        ("unmatched", (), "unmatched"),
        ("carried_forward", (), "carried_forward"),
    ]
    for explicit, boxes, expected in cases:
        # --- frame_facts 分支
        record = FrameFact(frames[0], frame_id="frame:c:r:1.000",
                           observed_at=1.0, camera_id="c", run_id="r",
                           boxes_px=boxes,
                           labels=(("person",) if boxes else ()),
                           facts=(("person×1",) if boxes else ()))
        record.quality = dict(quality)
        record.match_status = explicit
        via_facts = _selection_payload({"frame_facts": [record]}, frames)

        # --- raw-copy 分支（生产形状，质量嵌在 "quality" 里）
        source = _source_frame(1.0, camera="c", run="r", quality=quality,
                               match_status=explicit)
        source["boxes"] = tuple(boxes)
        via_dict = _selection_payload({"source_frames": (source,)}, frames)

        assert len(via_facts["source_frames"]) == 1, via_facts
        assert len(via_dict["source_frames"]) == 1, via_dict
        facts_entry = via_facts["source_frames"][0]
        dict_entry = via_dict["source_frames"][0]

        _assert_complete(facts_entry, where="frame_facts 分支")
        _assert_complete(dict_entry, where="raw-copy 分支")

        assert facts_entry["match_status"] == expected, (
            explicit, boxes, facts_entry)
        assert dict_entry["match_status"] == facts_entry["match_status"], (
            "两条分支的 match_status 语义不同：显式状态=%r 框=%r → "
            "frame_facts=%r / raw-copy=%r"
            % (explicit, boxes, facts_entry["match_status"],
               dict_entry["match_status"]))

        assert dict_entry["quality"] == facts_entry["quality"], (
            "两条分支的 quality 不一致：%r vs %r"
            % (facts_entry["quality"], dict_entry["quality"]))
        for key in _QUALITY_KEYS:
            assert dict_entry["quality"].get(key) == quality.get(key), (
                "两条分支的 quality[%r] 不一致：%r vs %r"
                % (key, facts_entry["quality"], dict_entry["quality"]))


# ============ 4. 没有质量数据的帧也不能缺键 ============


def test_missing_quality_still_emits_empty_quality_dict():
    """没有质量数据的帧：两条分支都必须给 `{}`，不能给 None 或删键。

    缺键/None 与"采到了但没有这些字段"在库里无法区分，读的人只能猜；
    frame_facts 分支用 `_frame_quality_of` 如实给空字典，raw-copy 分支
    必须同口径（不编 0、不编 day）。
    """
    from scam.l1_material import FrameFact
    from scam.understanding_worker import _selection_payload

    frames = [_frame(5)]
    record = FrameFact(frames[0], frame_id="frame:c:r:2.000",
                       observed_at=2.0, camera_id="c", run_id="r")
    via_facts = _selection_payload({"frame_facts": [record]}, frames)
    # 生产形状：该时刻没有成像条件 → quality 键存在但值为 None
    via_dict = _selection_payload(
        {"source_frames": (_source_frame(2.0, camera="c", run="r"),)}, frames)

    for label, payload in (("frame_facts", via_facts), ("raw-copy", via_dict)):
        entry = payload["source_frames"][0]
        assert "quality" in entry, "%s 分支缺 quality 键：%r" % (label, entry)
        assert entry["quality"] == {}, (
            "%s 分支的 quality 应为空字典（不编造）：%r"
            % (label, entry["quality"]))
        assert entry["match_status"] in _STATUS_VOCAB, (
            "%s 分支的 match_status=%r 不在词表内"
            % (label, entry["match_status"]))
