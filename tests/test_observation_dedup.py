"""观察去重：同一目标静止时不重复落库，但保持心跳与离开可判。

为什么需要（实测数据）：单路摄像头静止目标 30 帧写 29 条对象观察，
外推单路每天约 260 万条、库增长约 1.37 GB。重复的"位置没变"观察
信息量几乎为零，却会持续吃存储。

去重纪律：
- 位置或置信度变化超过阈值 → 写新观察；
- 完全没变化 → 只记录最近见到时间，不新增行；
- 但必须有**心跳上限**，否则无法判断对象是否已经离开；
- 目标消失后立即停止写入。
"""

from __future__ import annotations

import pytest


def _det(**kw):
    base = {"cls": "person", "conf": 0.90, "bbox": [0.4, 0.4, 0.1, 0.2],
            "cx": 0.45, "cy": 0.5}
    base.update(kw)
    return base


class _Detector:
    """按队列依次给出检测结果的检测器。"""

    def __init__(self, batches):
        self.batches = list(batches)

    def detect(self, frame):
        if not self.batches:
            return []
        return self.batches.pop(0) or []


def _camera(batches, scale=1.0):
    from scam.convergence_detection import CameraDetection
    return CameraDetection({"id": "cam1"}, _Detector(batches),
                           dedup_scale=scale)


def _steps(camera, count, *, interval_ms=40, start=1000):
    total = 0
    for index in range(count):
        observations, _ = camera.step(
            "frame", start + index * interval_ms, "run1")
        total += len(observations)
    return total


def test_static_object_is_not_rewritten():
    """同一位置、同一置信度的目标不得每帧都写观察。"""
    camera = _camera([[_det()]] * 30)
    written = _steps(camera, 30)
    # 未去重时实测 29 条；去重后应降到个位数。
    assert written <= 5, "静止目标 30 帧写了 %d 条观察" % written
    assert written >= 1, "至少要有首条确认观察"


def test_moving_object_keeps_writing():
    """位置明显变化时必须继续写，否则跟踪轨迹会断。"""
    batches = [[_det(bbox=[0.10 + i * 0.08, 0.4, 0.1, 0.2],
                     cx=0.15 + i * 0.08)] for i in range(30)]
    camera = _camera(batches)
    written = _steps(camera, 30)
    assert written >= 20, "移动目标只写了 %d 条观察" % written


def test_heartbeat_keeps_object_alive():
    """完全静止也要按心跳补写，否则无法判断对象是否离开。

    变化门控（2026-11-14）下静止对象不再触发检测，心跳由 presence_tick
    用跟踪状态补写——这里只做两次确认检测，之后全靠在场推进。
    """
    camera = _camera([[_det()], [_det()]])
    _steps(camera, 2, interval_ms=40)              # 确认轨迹 + 首条观察
    written = 1
    # 静止 60 秒：每 5 秒心跳一条（模拟在场推进节拍）。
    for index in range(1, 61):
        observations, _ = camera.presence_tick(1000 + index * 1000, "run1")
        written += len(observations)
    assert written >= 10, "60 秒静止只写了 %d 条观察" % written
    assert written <= 16, "心跳过密：60 秒写了 %d 条" % written


def test_absent_object_stops_writing():
    """目标消失后不得继续写观察。"""
    camera = _camera([[_det()]] + [[]] * 60)
    written = _steps(camera, 61)
    assert written <= 5, "目标消失后仍写了 %d 条" % written


def test_confidence_change_is_rewritten():
    """置信度明显变化视为状态变化，应写新观察。"""
    camera = _camera([[_det(conf=0.90)], [_det(conf=0.45)]])
    _steps(camera, 1)
    observations, _ = camera.step("frame", 1040, "run1")
    assert len(observations) == 1, "置信度大幅变化应写新观察"


def test_dedup_reduces_storage_footprint():
    """端到端：去重后 60 秒的观察条数应显著下降。"""
    camera = _camera([[_det()]] * 1500)     # 60 秒 @25fps
    written = _steps(camera, 1500, interval_ms=40)
    # 未去重约 1499 条；去重后应至少降一个数量级。
    assert written < 150, "60 秒静止目标写了 %d 条观察" % written
