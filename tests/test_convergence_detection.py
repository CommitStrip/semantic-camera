"""检测观察与区域规则接线测试：对象不建事件、规则不改边界。

停留模型（2026-11-14）：检测只在首帧与变化帧跑；静止对象的停留时长由
presence_tick 按跟踪状态 + 已流逝时间结算，不重跑检测；对象保持在场，
直到变化触发的检测连续错过它（宽限 PRESENCE_MISS_GRACE 轮）。
"""

from __future__ import annotations

import pytest

from scam.convergence_detection import CameraDetection


class StubDetector:
    def __init__(self, dets):
        self._dets = dets

    def detect(self, frame):
        return list(self._dets)


def _camera(zones=None):
    return {"id": "cam1", "grid": {"rows": 18, "cols": 22},
            "zones": zones or []}


def _det():
    return {"cls": "person", "conf": 0.9,
            "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}


def _dwell_zone(dwell_s=5):
    """中心格覆盖 _det() 的 enter-dwell 区域。"""
    return {"id": "door", "name": "door", "cells": [207],
            "rules": [{"cls": "person", "template": "enter-dwell",
                       "dwell_s": dwell_s, "severity": "high"}]}


def test_detector_none_yields_nothing():
    det = CameraDetection(_camera(), None)
    observations, decisions = det.step(None, 1000.0, "run1")
    assert observations == [] and decisions == []
    # 在场推进同样空手而归（没有检测器就没有跟踪状态可言）。
    assert det.presence_tick(2000.0, "run1") == ([], [])


def test_unconfirmed_track_produces_no_observation():
    det = CameraDetection(_camera(), StubDetector([_det()]))
    observations, _ = det.step(None, 1000.0, "run1")
    assert observations == []          # 首次未确认，不落对象观察


def test_confirmed_track_emits_object_observation():
    det = CameraDetection(_camera(), StubDetector([_det()]))
    det.step(None, 1000.0, "run1")
    observations, _ = det.step(None, 1100.0, "run1")
    assert len(observations) == 1
    assert observations[0].kind == "object"
    assert observations[0].object_ref == "cam1:run1:1"


def test_zone_rule_emits_decision_once():
    # 目标中心 (0.45, 0.5) → 18x22 网格第 207 格；区域必须覆盖该格。
    zone = {"id": "door", "name": "door", "cells": [207],
            "rules": [{"cls": "person", "template": "immediate",
                       "severity": "high"}]}
    det = CameraDetection(_camera([zone]), StubDetector([_det()]))
    det.step(None, 1000.0, "run1")
    _, first = det.step(None, 1100.0, "run1")
    assert len(first) == 1
    assert first[0]["severity"] == "high"
    _, second = det.step(None, 1200.0, "run1")
    assert second == []                # 同一轨迹/规则只裁决一次


# ---- 停留模型：跟踪状态 + 已流逝时间，不重跑检测 --------------------------

def test_dwell_fires_via_presence_tick_without_detection():
    """静止对象不再触发检测后，停留规则按已流逝时间到点触发。"""
    det = CameraDetection(_camera([_dwell_zone(dwell_s=5)]),
                          StubDetector([_det()]))
    # 变化帧：两次检测确认轨迹并进入区域（enter 时刻 2000ms）。
    det.step(None, 1000.0, "run1")
    det.step(None, 2000.0, "run1")
    # 画面静止：没有任何检测，只按在场推进。
    _, decisions_3s = det.presence_tick(5000.0, "run1")
    assert decisions_3s == [], "3 秒未到 enter-dwell 门槛"
    _, decisions_5s = det.presence_tick(7000.0, "run1")
    assert len(decisions_5s) == 1, "5 秒停留必须到点触发"
    assert decisions_5s[0]["payload"]["dwell_s"] == pytest.approx(5.0)
    # 已触发过的不重复（锁存），继续静止也不再裁决。
    _, again = det.presence_tick(9000.0, "run1")
    assert again == []


def test_presence_heartbeat_writes_object_observation():
    """静止对象的心跳观察由在场推进补写（不重跑检测）。"""
    det = CameraDetection(_camera(), StubDetector([_det()]))
    det.step(None, 1000.0, "run1")
    observations, _ = det.step(None, 2000.0, "run1")    # 确认 + 首条观察
    assert len(observations) == 1
    # 静止 6 秒（超过 5 秒心跳）：presence_tick 必须补写一条"还在"。
    heartbeats, _ = det.presence_tick(8000.0, "run1")
    assert len(heartbeats) == 1
    assert heartbeats[0].kind == "object"
    assert heartbeats[0].object_ref == observations[0].object_ref
    # 心跳间隔内不重复写。
    none, _ = det.presence_tick(8100.0, "run1")
    assert none == []


def test_object_stays_present_until_change_and_detection_miss():
    """对象保持在场，直到变化触发的检测连续错过它（宽限 2 轮）。"""
    class _Scripted:
        def __init__(self, batches):
            self.batches = list(batches)

        def detect(self, frame):
            if not self.batches:
                return []
            return self.batches.pop(0) or []

    # 单次漏检：仍在宽限内——心跳观察照常补写（对象推定还在）。
    det = CameraDetection(_camera(),
                          _Scripted([[_det()], [_det()], []]))
    det.step(None, 1000.0, "run1")
    det.step(None, 2000.0, "run1")            # 确认 + 首条观察
    det.step(None, 3000.0, "run1", change_regions=[(0, 0, 0.1, 0.1)])
    heartbeat, _ = det.presence_tick(8000.0, "run1")
    assert heartbeat != [], "别处变化不应判离场"
    # 第二轮错过：宽限耗尽 → 离场，不再补写心跳。
    det2 = CameraDetection(_camera(),
                           _Scripted([[_det()], [_det()], [], []]))
    det2.step(None, 1000.0, "run1")
    det2.step(None, 2000.0, "run1")
    det2.step(None, 3000.0, "run1")           # 错过 1
    det2.step(None, 3500.0, "run1")           # 错过 2 → 离场
    heartbeat, decisions = det2.presence_tick(9000.0, "run1")
    assert heartbeat == [] and decisions == []


def test_zone_dwell_resets_after_absence():
    """离场清理后再次进区，停留时长从零起算（不累计离开的那段）。"""
    class _Scripted:
        def __init__(self, batches):
            self.batches = list(batches)

        def detect(self, frame):
            if not self.batches:
                return []
            return self.batches.pop(0) or []

    det = CameraDetection(_camera([_dwell_zone(dwell_s=5)]),
                          _Scripted([[_det()], [_det()], [], [],
                                     [_det()], [_det()]]))
    det.step(None, 1000.0, "run1")
    det.step(None, 2000.0, "run1")            # 进区（enter=2000）
    det.step(None, 3000.0, "run1")            # 错过 1
    det.step(None, 4000.0, "run1")            # 错过 2 → 离场清零
    # 同一位置再次出现：匹配回旧轨迹并重新进区（enter=10000）。
    det.step(None, 10000.0, "run1")
    _, decisions = det.step(None, 11000.0, "run1")
    assert decisions == [], "重新进区 1 秒不应命中 5 秒门槛（旧滞留不得累计）"
    _, fired = det.presence_tick(16000.0, "run1")
    assert len(fired) == 1, "重新进区满 5 秒必须再次触发"
    assert fired[0]["payload"]["dwell_s"] == pytest.approx(5.0)


def test_unrelated_changes_do_not_age_stationary_track():
    detector = StubDetector([_det()])
    det = CameraDetection(_camera([_dwell_zone(dwell_s=30)]), detector)
    det.step(None, 1000, "r")
    det.step(None, 2000, "r")
    detector._dets = []
    det.step(None, 60000, "r", change_regions=[(0, 0, .1, .1)])
    obs, decisions = det.presence_tick(62000, "r")
    assert det.tracker.get_confirmed()
    assert decisions == []  # dwell already fired at the preceding step
    assert det._fired
    det.step(None, 63000, "r", change_regions=[(.4, .4, .1, .2)])
    assert det.presence_tick(70000, "r") == ([], [])
    assert not det.tracker.get_confirmed()
