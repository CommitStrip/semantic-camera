"""慢系统四层流水线：L1 → L2 → L3 → L4，顺序固定、降级留痕。"""

from __future__ import annotations

import numpy as np

from scam.p3_pipeline import EnhancementPipeline, EnhancementResult, L4Result
from scam.slow_path import L1Budget, L1Handoff


def _handoff(**extra):
    base = {"event_id": "e1", "camera_id": "cam1", "run_id": "run1",
            "config_version": "cfg1",
            "frames": [np.zeros((8, 8, 3), np.uint8)],
            "labels": ("person",), "object_facts": ("person×1",),
            "budget": L1Budget()}
    base.update(extra)
    return L1Handoff(**base)


def _ctx(**extra):
    base = {"l1": _handoff()}
    base.update(extra)
    return base


def test_no_enhancers_is_noop():
    pipeline = EnhancementPipeline()
    merged, attempts = pipeline.run(_ctx())
    assert merged is None and attempts == []


def test_disabled_pipeline_is_noop():
    pipeline = EnhancementPipeline(l2_runner=lambda c: ["r"],
                                   l4_fuser=lambda c, r: "x", enabled=False)
    merged, attempts = pipeline.run(_ctx())
    assert merged is None and attempts == []


def test_without_l1_the_slow_path_is_not_entered():
    """快系统没看到可用关键帧 → 不进慢系统，也不要留下"跑过了"的痕迹。"""
    pipeline = EnhancementPipeline(l2_runner=lambda c: ["r"],
                                   l4_fuser=lambda c, r: "x")
    called = []
    pipeline.l2_runner = lambda c: called.append(1) or []
    merged, attempts = pipeline.run(
        {"event": {"event_id": "e1", "camera_id": "cam1", "run_id": "run1"}})
    assert merged is None and attempts == []
    assert called == []


def test_l4_returns_structured_result():
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: [("person", "hold", "cup")],
        l3_runner=lambda h, s, c: "一个人拿着杯子",
        l4_fuser=lambda c, relations: "人员手持杯子（融合）")
    result, attempts = pipeline.run(_ctx())
    assert isinstance(result, L4Result)
    assert result.text == "人员手持杯子（融合）"
    assert [a.step for a in attempts] == ["l1", "l2", "l3", "l4"]
    assert all(a.ok for a in attempts)
    # 分层记录里三层都在，读的人不必猜哪层跑了。
    assert result.layers["l1"]["frames"] == 1
    assert result.layers["l2"]["status"] == "ok"
    assert result.layers["l2"]["relations"][0]["relation"] == "hold"


def test_l1_runs_before_l2_and_l2_before_l3():
    order = []
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: order.append("l2") or [("p", "hold", "cup")],
        l3_runner=lambda h, s, crops: order.append("l3") or "描述",
        l4_fuser=lambda c, r: order.append("l4") or "融合")
    result, attempts = pipeline.run(_ctx())
    assert order == ["l2", "l3", "l4"], "顺序必须是 L2 → L3 → L4"
    assert [a.step for a in attempts] == ["l1", "l2", "l3", "l4"]
    assert result.text == "融合"


def test_l2_failure_degrades_and_is_marked():
    """L2 失败 → L3 直接看全景，并在记录里标明 L2 被跳过。"""
    seen = {}

    def boom(_context):
        raise RuntimeError("l2_model_unavailable")

    def l3(handoff, summary, crops):
        seen["used"] = summary.used
        seen["status"] = summary.status
        return "全景描述"

    pipeline = EnhancementPipeline(l2_runner=boom, l3_runner=l3,
                                   l4_fuser=lambda c, r: "融合")
    result, attempts = pipeline.run(_ctx())
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.ok is False and "RuntimeError" in l2.detail
    assert seen == {"used": False, "status": "skipped_failed"}
    assert result.layers["l2"]["used"] is False
    assert result.layers["l2"]["status"] == "skipped_failed"
    assert result.text == "融合", "L2 失败不得让整条链没有结论"


def test_l2_unavailable_is_distinct_from_failure():
    def missing(_context):
        raise _L2Unavailable("l2_adapter_missing")

    pipeline = EnhancementPipeline(l2_runner=missing,
                                   l3_runner=lambda h, s, c: "描述",
                                   l4_fuser=lambda c, r: "融合")
    result, attempts = pipeline.run(_ctx())
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.ok is False
    assert l2.detail.startswith("unavailable:")
    assert result.layers["l2"]["status"] == "skipped_unavailable"


def test_no_l2_runner_is_recorded_as_disabled():
    pipeline = EnhancementPipeline(l3_runner=lambda h, s, c: "描述",
                                   l4_fuser=lambda c, r: "融合")
    result, _attempts = pipeline.run(_ctx())
    assert result.layers["l2"]["status"] == "disabled"
    assert result.layers["l2"]["used"] is False


def test_l4_failure_falls_back_without_raising():
    def boom(_context, _relations):
        raise RuntimeError("l4_boom")

    pipeline = EnhancementPipeline(l2_runner=lambda c: [],
                                   l4_fuser=boom)
    result, attempts = pipeline.run(_ctx())
    assert result is None
    l4 = [a for a in attempts if a.step == "l4"][0]
    assert l4.ok is False


def test_l4_without_merge_returns_none():
    pipeline = EnhancementPipeline(l2_runner=lambda c: [],
                                   l4_fuser=lambda c, r: "")
    result, attempts = pipeline.run(_ctx())
    assert result is None
    l4 = [a for a in attempts if a.step == "l4"][0]
    assert l4.ok is False and l4.detail == "no_result"


def test_l3_is_called_once_per_event_with_summary_and_crops():
    """一个事件只调一次 L3；L2 摘要与裁图在同一次里给，不是先调再补。"""
    calls = []

    def crop_hook(context, relations):
        context.setdefault("model_crops", []).append(
            {"image": np.zeros((4, 4, 3), np.uint8), "evidence_id": "crop:1"})

    def l3(handoff, summary, crops):
        calls.append((len(crops), summary.status, len(summary.relations)))
        return "描述"

    pipeline = EnhancementPipeline(
        l2_runner=lambda c: [("person", "hold", "cup")], l3_runner=l3,
        l4_fuser=lambda c, r: "融合")
    pipeline.crop_hook = crop_hook
    pipeline.run(_ctx())
    assert len(calls) == 1, "每个事件只允许一次 L3"
    crops, status, relations = calls[0]
    assert crops == 1 and status == "ok" and relations == 1


def test_l3_receives_prompt_with_l2_summary():
    captured = {}

    def l3(handoff, summary, crops):
        from scam.slow_path import render_l2_for_prompt
        captured["prompt"] = render_l2_for_prompt(summary)
        return "描述"

    pipeline = EnhancementPipeline(
        l2_runner=lambda c: [("person#0", "hold", "cup#0")], l3_runner=l3,
        l4_fuser=lambda c, r: "融合")
    pipeline.run(_ctx())
    assert '["person#0","hold","cup#0"]' in captured["prompt"]
    assert "未校准" in captured["prompt"], "原始分未校准必须如实标注"


def test_l3_failure_does_not_produce_final_record():
    def boom(_handoff, _summary, _crops):
        raise RuntimeError("model_timeout")

    pipeline = EnhancementPipeline(l2_runner=lambda c: [], l3_runner=boom,
                                   l4_fuser=lambda c, r: "不应到达")
    fuser_called = []
    pipeline.l4_fuser = lambda c, r: fuser_called.append(1) or "不应到达"
    result, attempts = pipeline.run(_ctx())
    l3 = [a for a in attempts if a.step == "l3"][0]
    assert l3.ok is False and "model_timeout" in l3.detail
    assert result is None
    # L3 没产出内容就没有可整理的东西：不去把 L1 事实包装成"最终记录"。
    assert fuser_called == []


def test_attempt_reports_elapsed():
    result = EnhancementResult("l2")
    result.finish(True, "ok")
    payload = result.as_dict()
    assert payload["elapsed_ms"] >= 0
    assert payload["step"] == "l2"


class _L2Unavailable(RuntimeError):
    """与 p3_l2.L2Unavailable 同名（流水线按类名区分"不可用"与"出错"）。"""


_L2Unavailable.__name__ = "L2Unavailable"
