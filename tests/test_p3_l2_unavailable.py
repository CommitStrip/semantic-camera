"""L2 不可用/失败时：降到"L3 直接看全景"，并在记录里标明 L2 被跳过。"""

from __future__ import annotations

import numpy as np

from scam.p3_l2 import L2Unavailable
from scam.p3_pipeline import EnhancementPipeline
from scam.slow_path import L1Budget, L1Handoff


def _context(**extra):
    base = {"l1": L1Handoff(
        event_id="e1", camera_id="cam1", run_id="run1",
        config_version="cfg1",
        frames=[np.zeros((8, 8, 3), np.uint8)],
        labels=("person",), budget=L1Budget())}
    base.update(extra)
    return base


def test_l2_unavailable_recorded_distinctly():
    def missing(_context):
        raise L2Unavailable("l2_adapter_missing")

    pipeline = EnhancementPipeline(
        l2_runner=missing,
        l3_runner=lambda h, s, c: "全景描述",
        l4_fuser=lambda c, r: "融合")
    result, attempts = pipeline.run(_context())
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.ok is False
    assert l2.detail.startswith("unavailable:")
    assert "l2_adapter_missing" in l2.detail
    # 降级不是静默：L4 记录里写明 L2 被跳过及原因。
    assert result.layers["l2"]["used"] is False
    assert result.layers["l2"]["status"] == "skipped_unavailable"


def test_l2_infer_failure_recorded_as_error():
    def boom(_context):
        raise RuntimeError("model_crash")

    pipeline = EnhancementPipeline(l2_runner=boom,
                                   l3_runner=lambda h, s, c: "全景描述",
                                   l4_fuser=lambda c, r: "融合")
    result, attempts = pipeline.run(_context())
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.detail == "error=RuntimeError"
    assert result.layers["l2"]["status"] == "skipped_failed"
    # L3 仍然拿到了一次调用机会（降级为直接看全景）。
    l3 = [a for a in attempts if a.step == "l3"][0]
    assert l3.ok is True


def test_l2_success_flows_to_l4():
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: ["candidate-1"],
        l3_runner=lambda h, s, c: "全景描述",
        l4_fuser=lambda c, relations: "融合：" + ",".join(relations))
    result, attempts = pipeline.run(_context())
    assert result.text == "融合：candidate-1"
    assert all(a.ok for a in attempts)


def test_l2_without_objects_is_not_called():
    """没有检测到对象就没有关系可言：不空跑一次 L2 模型（省算力）。"""
    called = []
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: called.append(1) or [("p", "hold", "cup")],
        l3_runner=lambda h, s, c: "全景描述",
        l4_fuser=lambda c, r: "融合")
    result, attempts = pipeline.run(_context(l1=L1Handoff(
        event_id="e1", camera_id="cam1", run_id="run1",
        config_version="cfg1",
        frames=[np.zeros((8, 8, 3), np.uint8)], labels=())))
    assert called == []
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.ok is True and l2.detail == "skipped_no_boxes"
    assert result.layers["l2"]["status"] == "skipped_no_boxes"


def test_l2_budget_exceeded_degrades_without_hanging():
    """L2 超出预算 → 不再等它，直接降级；绝不让慢系统卡在关系模型上。"""
    import time

    def slow(_context):
        time.sleep(1.0)
        return [("p", "hold", "cup")]

    pipeline = EnhancementPipeline(
        l2_runner=slow, l3_runner=lambda h, s, c: "全景描述",
        l4_fuser=lambda c, r: "融合")
    started = time.monotonic()
    result, attempts = pipeline.run(_context(l1=L1Handoff(
        event_id="e1", camera_id="cam1", run_id="run1",
        config_version="cfg1",
        frames=[np.zeros((8, 8, 3), np.uint8)], labels=("person",),
        budget=L1Budget(l2_budget_s=0.05))))
    elapsed = time.monotonic() - started
    assert elapsed < 0.9, "超预算后必须立刻降级"
    l2 = [a for a in attempts if a.step == "l2"][0]
    assert l2.ok is False and l2.detail == "budget_exceeded"
    assert result.layers["l2"]["status"] == "skipped_budget"
