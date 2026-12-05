"""峰值代表帧：事件期间变化最强的帧必须进入闭合阶段的描述。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _runtime(tmp_path):
    from scam.win11_convergence import ConvergenceRuntime
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: None)
    return runtime


def test_track_peak_keeps_strongest_frame(tmp_path):
    """强度更大的帧必须替换已有的峰值帧。"""
    runtime = _runtime(tmp_path)
    weak = np.full((360, 640, 3), 10, np.uint8)
    strong = np.full((360, 640, 3), 200, np.uint8)

    class _Obs:
        def __init__(self, ratio):
            self.payload = json.dumps({"motion_ratio": ratio})

    runtime._track_peak("cam1", weak, 100.0, [_Obs(0.01)])
    runtime._track_peak("cam1", strong, 101.0, [_Obs(0.50)])
    runtime._track_peak("cam1", weak, 102.0, [_Obs(0.02)])
    peak = runtime._take_peak("cam1")
    assert peak is not None
    assert peak[0] == 0.50, peak[0]
    assert peak[2] == 101.0
    assert int(peak[1].max()) == 200
    runtime.store.close()


def test_take_peak_clears_slot(tmp_path):
    """取出后必须清空：否则下一个事件会复用上一事件的峰值帧。"""
    runtime = _runtime(tmp_path)

    class _Obs:
        payload = json.dumps({"motion_ratio": 0.3})

    frame = np.full((360, 640, 3), 90, np.uint8)
    runtime._track_peak("cam1", frame, 100.0, [_Obs()])
    assert runtime._take_peak("cam1") is not None
    assert runtime._take_peak("cam1") is None
    runtime.store.close()


def test_peak_absent_returns_none(tmp_path):
    """没有峰值帧时返回 None，绝不伪造。"""
    runtime = _runtime(tmp_path)
    assert runtime._take_peak("cam1") is None
    runtime.store.close()


def test_track_peak_ignores_missing_strength(tmp_path):
    """观察没有强度字段时按零处理，仍可作为兜底代表帧。"""
    runtime = _runtime(tmp_path)

    class _Obs:
        payload = "{}"

    frame = np.full((360, 640, 3), 70, np.uint8)
    runtime._track_peak("cam1", frame, 100.0, [_Obs()])
    peak = runtime._take_peak("cam1")
    assert peak is not None and peak[0] == 0.0
    runtime.store.close()
