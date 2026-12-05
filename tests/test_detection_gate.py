"""门控检测：无变化帧不跑检测，且不得漏掉变化。

变化门控（2026-11-14 用户定稿）：快系统只按变化过滤——首帧与变化帧
检测，其余一律不检测。没有周期性强制复检，环境基线状态不参与门控。
"""

from __future__ import annotations

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _runtime(tmp_path):
    from scam.win11_convergence import ConvergenceRuntime
    return ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: None)


def test_first_frame_always_detected(tmp_path):
    """从未检测过时必须检测一次，用于建立对象基线。"""
    runtime = _runtime(tmp_path)
    assert runtime._should_detect([], 1000.0, "cam1") is True
    runtime.store.close()


def test_changed_frame_is_detected(tmp_path):
    """有变化观察时必须检测。"""
    runtime = _runtime(tmp_path)
    runtime._should_detect([], 1000.0, "cam1")     # 首帧建立基线
    assert runtime._should_detect([object()], 1000.5, "cam1") is True
    runtime.store.close()


def test_unchanged_frame_is_skipped(tmp_path):
    """无变化就跳过检测——不管检测过多少帧、隔了多久。"""
    runtime = _runtime(tmp_path)
    runtime._should_detect([], 1000.0, "cam1")
    assert runtime._should_detect([], 1000.5, "cam1") is False
    assert runtime._gated_detections >= 1
    runtime.store.close()


def test_no_periodic_recheck_no_idle_patrol(tmp_path):
    """长时间无变化也不强制检测：没有周期性复检，也没有空闲巡检。

    旧实现有 MAX_SKIPS=30 帧与 MAX_GAP_S=5s 两层无条件强制，已删除；
    静止对象的"还在原处"改由跟踪状态推定（presence_tick），不靠重跑检测。
    """
    runtime = _runtime(tmp_path)
    runtime._should_detect([], 1000.0, "cam1")
    # 30 帧跳过、5 秒间隔、30 秒间隔——全都不再触发检测。
    for frame_index in range(60):
        far = 1000.0 + frame_index * 0.5
        assert runtime._should_detect([], far, "cam1") is False, (
            "第 %d 帧（%.1fs）不应被强制检测" % (frame_index, far - 1000.0))
    assert runtime._gated_detections >= 60
    assert not hasattr(runtime, "DETECTION_MAX_SKIPS")
    assert not hasattr(runtime, "DETECTION_MAX_GAP_S")
    runtime.store.close()


def test_gate_independent_of_baseline(tmp_path):
    """环境基线未建立/无基线库也不再逐帧检测：门控只看画面变化。"""
    runtime = _runtime(tmp_path)
    runtime.baseline_db_path = None      # 没有基线库（旧语义会逐帧检测）
    runtime._should_detect([], 1000.0, "cam1")
    assert runtime._should_detect([], 1000.5, "cam1") is False
    assert runtime._gated_detections >= 1
    runtime.store.close()


def test_gate_is_per_camera(tmp_path):
    """门控状态按相机独立，互不影响。"""
    runtime = _runtime(tmp_path)
    runtime._should_detect([], 1000.0, "cam1")
    # cam2 从未检测过 → 必须检测
    assert runtime._should_detect([], 1000.5, "cam2") is True
    runtime.store.close()
