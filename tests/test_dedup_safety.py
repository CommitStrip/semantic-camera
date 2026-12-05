"""去重安全性：真实跟踪轨迹下，移动目标不得被吞掉。

用可控检测器（直接给出移动框）驱动 CameraDetection，
绕开检测精度问题，只验证去重逻辑本身。
"""

from __future__ import annotations

import pytest


POSITION_EPSILON = 0.01


def _moving_batches(frames=40, step=0.02):
    """目标每帧横移 step（归一化），模拟人走过。"""
    batches = []
    for index in range(frames):
        x = 0.10 + index * step
        batches.append([{"cls": "person", "conf": 0.90,
                         "bbox": [x, 0.40, 0.10, 0.30],
                         "cx": x + 0.05, "cy": 0.55}])
    return batches


class _QueueDetector:
    def __init__(self, batches):
        self.batches = list(batches)

    def detect(self, frame):
        if not self.batches:
            return []
        return self.batches.pop(0) or []


def _camera(batches):
    from scam.convergence_detection import CameraDetection
    return CameraDetection({"id": "cam1"}, _QueueDetector(batches))


def _run(camera, frames, *, interval_ms=40):
    total = 0
    for index in range(frames):
        observations, _ = camera.step(
            "frame", 1000 + index * interval_ms, "run1")
        total += len(observations)
    return total


def test_moving_target_is_not_deduped():
    """每帧位移远超阈值时，观察数应接近帧数（几乎不去重）。"""
    batches = _moving_batches(frames=40, step=0.02)
    camera = _camera(batches)
    written = _run(camera, 40)
    assert written >= 30, "移动目标只写了 %d 条观察（应接近 40）" % written


def test_slow_drift_still_written():
    """缓慢漂移（每帧位移小于阈值）也必须被累积触发，不能永久静默。"""
    # 每帧位移 0.004（小于 1% 阈值），但累积很快超过阈值。
    batches = _moving_batches(frames=40, step=0.004)
    camera = _camera(batches)
    written = _run(camera, 40)
    assert written >= 8, "缓慢漂移只写了 %d 条观察" % written


def test_dedup_ratio_between_static_and_moving():
    """静止与移动的去重比例必须显著不同——否则去重判据失效。"""
    static_written = _run(_camera([[
        {"cls": "person", "conf": 0.90, "bbox": [0.4, 0.4, 0.1, 0.2],
         "cx": 0.45, "cy": 0.5}]] * 60), 60)
    moving_written = _run(_camera(_moving_batches(frames=60)), 60)
    assert moving_written > static_written * 3, (
        "移动 %d 条 vs 静止 %d 条，区分度不足"
        % (moving_written, static_written))


def test_leave_after_move_stops_writing():
    """目标走过之后消失，不得继续写观察。"""
    batches = _moving_batches(frames=25) + [[]] * 40
    camera = _camera(batches)
    written = _run(camera, 65)
    moving_only = _run(_camera(_moving_batches(frames=25)), 25)
    # 消失后的 40 帧不应产生明显额外观察。
    assert written <= moving_only + 10, (
        "离开后仍写了 %d 条（移动阶段 %d 条）" % (written, moving_only))
