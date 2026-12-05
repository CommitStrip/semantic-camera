"""L2 状态合同回归：empty 只能表示"真推理完成、没有关系"。

背景（2026-11-15 实测）：relsgg 适配器在对象框 <2 时直接 return []，
从未进入 model.predict；但 p3_pipeline 把空候选交给 summarize_l2，
后者把 "ok" 归一成 "empty" —— "跑过了、没有关系"。于是"模型没跑"
被写成"跑过没关系"，与 slow_path.L2Summary 自己的注释冲突。

本文件锁定四态互不混用：
  ok                  真推理完成，拿到关系
  empty               真推理完成，没有关系        <- 唯一允许的"跑过了没关系"
  skipped_insufficient_input  输入不适用，未推理
  skipped_unavailable 能力/模型不可用
  skipped_failed      执行失败
"""

from __future__ import annotations

import numpy as np

from scam.p3_l2 import L2Unavailable
from scam.p3_pipeline import EnhancementPipeline
from scam.slow_path import L1Handoff, L1Budget, L2_STATUSES, summarize_l2


def _ctx(labels=("person",), boxes=None, **extra):
    base = {"l1": L1Handoff(
        event_id="e1", camera_id="cam1", run_id="run1",
        config_version="cfg1",
        frames=[np.zeros((8, 8, 3), np.uint8)],
        labels=tuple(labels),
        boxes_px=tuple(boxes or ()),
        budget=L1Budget())}
    base.update(extra)
    return base


def _pipeline(runner):
    return EnhancementPipeline(l2_runner=runner,
                               l3_runner=lambda h, s, c: "全景描述",
                               l4_fuser=lambda c, r: "融合")


# ---- 一、状态集合：四态必须都存在且互斥 -------------------------------------

def test_status_vocabulary_covers_four_distinct_states():
    """四态都必须是受控取值，不能靠 detail 字符串区分。"""
    for status in ("ok", "empty", "skipped_insufficient_input",
                   "skipped_unavailable", "skipped_failed"):
        assert status in L2_STATUSES, status


def test_empty_means_really_inferred():
    """empty 必须是"真推理完成、没有关系"。"""
    summary = summarize_l2([], labels=("person",))
    assert summary.status == "empty"
    assert summary.used is True


def test_insufficient_input_is_not_empty_and_not_used():
    """输入不适用 ≠ 跑过没关系。"""
    summary = summarize_l2((), labels=("person",),
                           status="skipped_insufficient_input",
                           detail="fewer_than_two_boxes")
    assert summary.status == "skipped_insufficient_input"
    assert summary.used is False


# ---- 二、pipeline：单框不算"跑过" ------------------------------------------

def test_single_box_is_insufficient_input_not_empty():
    """只有 1 个对象框：没有关系对可推，不能记成 empty。"""
    called = []

    def runner(_context):
        called.append(1)
        return [("p", "hold", "cup")]

    result, attempts = _pipeline(runner).run(
        _ctx(labels=("person",), boxes=((10.0, 10.0, 50.0, 50.0),)))
    l2 = [a for a in attempts if a.step == "l2"][0]
    status = result.layers["l2"]["status"]
    assert status == "skipped_insufficient_input", status
    assert result.layers["l2"]["used"] is False
    # 少于两个对象就不该调模型（省钱且语义正确）。
    assert called == []
    assert l2.ok is True


def test_zero_boxes_keeps_its_own_status():
    """零对象与单对象都"不适用"，但原因要能分辨。"""
    result, _ = _pipeline(lambda c: []).run(_ctx(labels=(), boxes=()))
    status = result.layers["l2"]["status"]
    assert status in ("skipped_no_boxes", "skipped_insufficient_input")


def test_two_boxes_with_no_relations_is_empty():
    """两个对象真跑了、没有关系 → empty（这才是真的"跑过没关系"）。"""
    def runner(_context):
        return []

    result, _ = _pipeline(runner).run(
        _ctx(labels=("person", "person"),
             boxes=((10.0, 10.0, 50.0, 50.0), (60.0, 10.0, 90.0, 50.0))))
    assert result.layers["l2"]["status"] == "empty"
    assert result.layers["l2"]["used"] is True


def test_unavailable_never_becomes_empty():
    def missing(_context):
        raise L2Unavailable("l2_adapter_missing")

    result, _ = _pipeline(missing).run(
        _ctx(labels=("person", "person"),
             boxes=((10.0, 10.0, 50.0, 50.0), (60.0, 10.0, 90.0, 50.0))))
    status = result.layers["l2"]["status"]
    assert status == "skipped_unavailable", status
    assert status != "empty"


def test_failed_never_becomes_empty():
    def boom(_context):
        raise RuntimeError("crash")

    result, _ = _pipeline(boom).run(
        _ctx(labels=("person", "person"),
             boxes=((10.0, 10.0, 50.0, 50.0), (60.0, 10.0, 90.0, 50.0))))
    assert result.layers["l2"]["status"] == "skipped_failed"


# ---- 三、L3 必须能区分"没算"与"算了没有" -----------------------------------

def test_l3_prompt_warns_only_when_not_inferred():
    """L3 提示词：没算要告警；算了没有关系不告警（现状行为保持）。"""
    seen = {}

    def l2_not_run(_context):
        return []

    def l3_capture(handoff, summary, extra):
        seen["prompt_l2"] = summary
        return "描述"

    pipe = EnhancementPipeline(l2_runner=l2_not_run, l3_runner=l3_capture,
                               l4_fuser=lambda c, r: "融合")
    # 单框 → 不适用：L3 应拿到 used=False
    pipe.run(_ctx(labels=("person",), boxes=((10.0, 10.0, 50.0, 50.0),)))
    assert seen["prompt_l2"].used is False

    # 双框真跑无关系 → empty：used=True，不能告警"没跑成"
    pipe.run(_ctx(labels=("person", "person"),
                  boxes=((10.0, 10.0, 50.0, 50.0), (60.0, 10.0, 90.0, 50.0))))
    assert seen["prompt_l2"].used is True
