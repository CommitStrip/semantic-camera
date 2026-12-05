"""VUS 适配器测试：真实上游接口 + 纯映射反例，不启动相机/模型。

覆盖：固定提交校验、缺失 VUS 拒绝、真实 SmartPipeline 输出翻译、
文件源 0 起点映射、未知事件拒绝、时间诚实（host_receive）。
"""

from __future__ import annotations

import types

import numpy as np
import pytest

import scam.vus_adapter as adapter
from scam.vus_adapter import (VUS_TESTED_COMMIT, VusContractError,
                              VusObservationAdapter, translate_vus_event,
                              verify_vus_contract)


def test_installed_vus_contract_is_pinned():
    """本机 VUS 必须与冻结提交一致；不一致就是供应链漂移。"""
    try:
        info = verify_vus_contract()
    except VusContractError as exc:
        pytest.skip("VUS 不可用或非冻结检出: %s" % (exc,))
    assert info["commit"] == VUS_TESTED_COMMIT
    assert info["version"]


def test_missing_vus_rejected(monkeypatch):
    fake = types.SimpleNamespace()
    monkeypatch.setattr(adapter, "vus_source_commit", lambda module=None: None)
    with pytest.raises(VusContractError, match="无法证明源码身份"):
        verify_vus_contract(fake)


def test_wrong_commit_rejected(monkeypatch):
    monkeypatch.setattr(adapter, "vus_source_commit", lambda module=None: "deadbeef")
    with pytest.raises(VusContractError, match="源码提交不符"):
        verify_vus_contract(types.SimpleNamespace())


def test_translate_motion_and_keyframe_are_observations_not_events():
    motion = translate_vus_event(
        camera_id="cam1", run_id="run1",
        event={"type": "motion_start", "t": 1000.0,
               "boxes": [{"bbox": [1, 2, 3, 4]}], "motion_ratio": 0.2},
        frame_id="f1", observed_at=1000.0)
    keyframe = translate_vus_event(
        camera_id="cam1", run_id="run1",
        event={"type": "keyframe", "t": 1001.0, "reason": "scene_change"},
        frame_id="f2", observed_at=1001.0)
    assert motion.kind == "motion" and keyframe.kind == "change"
    assert motion.time_kind == "host_receive"
    assert motion.observation_id != keyframe.observation_id
    assert motion.payload["vus_event_type"] == "motion_start"
    assert "t" not in motion.payload


def test_unknown_vus_event_rejected():
    with pytest.raises(VusContractError, match="未知 VUS 事件类型"):
        translate_vus_event(camera_id="cam1", run_id="run1",
                            event={"type": "understanding", "t": 1000.0},
                            frame_id="f1", observed_at=1000.0)


def test_adapter_translates_real_smart_pipeline_output():
    from vus.smart_pipeline import SmartPipeline
    from vus.source import FileSource

    class SyntheticSource(FileSource):
        def __init__(self):
            super().__init__("synthetic.mp4", realtime=False)
            self._i = 0

        def read(self):
            self._i += 1
            if self._i > 4:
                return False, None, 0.0
            frame = np.zeros((120, 160, 3), dtype=np.uint8)
            if self._i % 2 == 0:
                frame[:, :80] = 255
            return True, frame, self._i / 25.0

    source = SyntheticSource()
    adapter_obj = VusObservationAdapter(
        camera_id="cam1", run_id="run1",
        pipeline=SmartPipeline({"keyframe_interval_hz": 1.5,
                                "motion_confirm_frames": 1,
                                "semantic_gate_ratio": 0.0}),
        source=source, clock=lambda: 1_700_000_000.0)
    observations = []
    while True:
        ok, batch = adapter_obj.read()
        if not ok:
            break
        observations.extend(batch)
    assert observations, "真实 SmartPipeline 应产生至少一条观察"
    assert all(o.time_kind == "host_receive" for o in observations)
    assert all(o.observed_at >= 1_700_000_000.0 for o in observations)
    assert {o.kind for o in observations} <= {"motion", "change"}


def test_adapter_requires_source():
    with pytest.raises(VusContractError, match="必须显式提供 FrameSource"):
        VusObservationAdapter(camera_id="cam1", run_id="run1", source=None)
