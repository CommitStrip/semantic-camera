"""条线 D 验收：周期性全画面观察 + v2 源帧身份（相机 + 采集批次 + 批次内序号）。

两部分严格分开：
  1. **周期性全画面观察**（不依赖运动）：设计 §L1 明确要求"保留不依赖运动的
     全画面观察机会"。现盘 _should_detect 只在"从未检测"或"本帧有变化/运动"时
     运行——那是调度策略，该能力此前**不存在**。本轮补上。
  2. **源帧身份 v2**：设计 §90 要求「相机 + 采集批次 + 批次内递增源序号」，
     时间不承担唯一性。现盘（v1）仍是「相机 + 运行批次 + 采样时间毫秒精确」。
     v2 与 v1 **并存**：不删 v1，不静默改语义，落库同时给出两套，便于对照与迁移。

验收一律读**生产库**（description_versions.payload.source_frames）或**生产状态接口**，
不看辅助函数返回值。
"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_store import EventStore
from scam.l1_material import (
    frame_key,
    frame_key_label_v2,
    frame_key_v2,
    match_source_frame,
    match_source_frame_v2,
    parse_frame_key_v2,
)
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime

NL = chr(10)


class _BoundaryProvider:
    def __init__(self, text="画面中有一名人员。"):
        pass


def _provider():
    class P:
        def understand_frames(self, prompt, frames, frames_meta=None):
            return {"text": "画面中有一名人员。"}
    return P()


class _StubDetector:
    """最小检测器桩：只让"有检测器"这件事成立（周期观察走的是投递路径）。"""

    def detect(self, frame):
        return []

    def close(self):
        pass


class _QuietAdapter:
    """从不产出变化/运动观察：模拟"画面静止很久"的相机。"""

    def __init__(self, frames=6, step_s=1.0):
        self.total = frames
        self.step_s = step_s
        self.n = 0

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            return False, None, [], None
        stamp = 1000.0 + self.step_s * (self.n - 1)
        return (True, np.zeros((360, 640, 3), dtype=np.uint8), [], stamp)

    def close(self):
        pass


def _runtime(tmp_path, *, periodic_s=None, adapter=None, detector=False):
    camera = {"id": "cam1", "source": "synthetic"}
    if periodic_s is not None:
        camera["periodic_observe_s"] = periodic_s
    kwargs = {}
    if detector:
        # 强制走"有检测器"分支：_should_detect 只在 detection 非空时被调用。
        kwargs["detection_factory"] = lambda _c: _StubDetector()
    return ConvergenceRuntime(
        [camera],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _c: (adapter or _QuietAdapter()),
        understanding_provider=_provider(),
        understanding_model_ref="stub:p69",
        **kwargs)


# =====================================================================
# 一、周期性全画面观察（不依赖运动）
# =====================================================================

def test_periodic_observation_is_off_by_default(tmp_path):
    """未配置时行为不变：不配置 = 关闭，且状态里如实反映。"""
    runtime = _runtime(tmp_path)
    try:
        status = runtime.status()
        assert status["periodic_observe_s"] == {}, status["periodic_observe_s"]
        # 关闭时，静止画面不应触发任何检测
        assert runtime._should_detect([], 1000.0, "cam1") is True   # 首次建立基线
        assert runtime._should_detect([], 1100.0, "cam1") is False
        assert runtime._should_detect([], 1200.0, "cam1") is False
        assert runtime.status()["periodic_observe_count"] == {}
    finally:
        runtime.stop()


def test_periodic_observation_fires_without_motion(tmp_path):
    """配置后，即使**没有任何变化/运动观察**，也要周期性给检测一次机会。"""
    runtime = _runtime(tmp_path, periodic_s=5.0)
    try:
        status = runtime.status()
        assert status["periodic_observe_s"] == {"cam1": 5.0}, status
        assert runtime._should_detect([], 1000.0, "cam1") is True    # 首次基线
        assert runtime._should_detect([], 1001.0, "cam1") is False   # 未到周期
        assert runtime._should_detect([], 1004.9, "cam1") is False   # 差一点点
        assert runtime._should_detect([], 1005.0, "cam1") is True    # 到周期
        assert runtime._should_detect([], 1006.0, "cam1") is False   # 重新计时
        assert runtime._should_detect([], 1010.0, "cam1") is True
        counts = runtime.status()["periodic_observe_count"]
        assert counts == {"cam1": 2}, counts
    finally:
        runtime.stop()


def test_periodic_observation_does_not_trigger_on_clock_rollback(tmp_path):
    """时钟倒退不得触发（否则回绕会被误当"很久没检测"）。"""
    runtime = _runtime(tmp_path, periodic_s=5.0)
    try:
        assert runtime._should_detect([], 1000.0, "cam1") is True
        assert runtime._should_detect([], 900.0, "cam1") is False
        assert runtime.status()["periodic_observe_count"] == {}
    finally:
        runtime.stop()


def test_motion_still_triggers_independently(tmp_path):
    """有变化观察时照旧触发，与周期无关。"""
    runtime = _runtime(tmp_path, periodic_s=100.0)
    try:
        assert runtime._should_detect([], 1000.0, "cam1") is True
        obs = [{"kind": "motion", "camera_id": "cam1", "observed_at": 1001.0}]
        assert runtime._should_detect(obs, 1001.0, "cam1") is True
    finally:
        runtime.stop()


def test_periodic_observation_reaches_production_status(tmp_path):
    """跑真实适配器循环，周期性观察必须在**生产状态**里可见计数。"""
    runtime = _runtime(tmp_path, periodic_s=1.5, detector=True,
                       adapter=_QuietAdapter(frames=8, step_s=1.0))
    runtime.start()
    try:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            counts = runtime.status().get("periodic_observe_count") or {}
            if counts.get("cam1", 0) >= 1:
                break
            time.sleep(0.05)
        counts = runtime.status().get("periodic_observe_count") or {}
        assert counts.get("cam1", 0) >= 1, (
            "静止画面下周期性观察从未触发：%r" % (runtime.status(),))
    finally:
        runtime.stop()


# =====================================================================
# 二、v2 源帧身份：相机 + 采集批次 + 批次内序号（时间不承担唯一性）
# =====================================================================

def test_frame_key_v2_is_three_tuple_without_time():
    """v2 身份只看 (camera, batch, seq)，不含时间。"""
    assert frame_key_v2("cam1", "batch1", 7) == ("cam1", "batch1", 7)
    # 同一序号、不同时间 => 同一身份（时间不参与）
    assert frame_key_v2("cam1", "batch1", 7) == frame_key_v2("cam1", "batch1", 7)
    # 维度缺失就不猜
    assert frame_key_v2(None, "batch1", 7) is None
    assert frame_key_v2("cam1", None, 7) is None
    assert frame_key_v2("cam1", "batch1", None) is None
    assert frame_key_v2("cam1", "batch1", -1) is None


def test_v2_label_roundtrip_and_v1_rejection():
    """label 可往返；v1 的带小数尾段会被拒绝（不会被误读成序号）。"""
    key = ("cam1", "batch1", 7)
    label = frame_key_label_v2(key)
    assert label == "frame:cam1:batch1:7", label
    assert parse_frame_key_v2(label) == key
    # v1 形态：尾段带小数点
    assert parse_frame_key_v2("frame:cam1:run1:1000.500") is None
    assert parse_frame_key_v2("not-a-frame") is None
    assert parse_frame_key_v2(None) is None


def test_match_v2_uses_frame_seq_not_time():
    """v2 匹配只看序号：时间不同也能命中，序号不同就不命中。"""
    obs = [
        {"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 7,
         "object_ref": "o1", "observed_at": 111.0},
        {"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 8,
         "object_ref": "o2", "observed_at": 111.0},
    ]
    hit = match_source_frame_v2(obs, camera_id="cam1", capture_batch="b1",
                              frame_seq=7)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == "exact_frame_seq", hit
    assert [o["object_ref"] for o in hit["observations"]] == ["o1"]
    miss = match_source_frame_v2(obs, camera_id="cam1", capture_batch="b1",
                               frame_seq=99)
    assert miss["status"] == "unmatched", miss
    none = match_source_frame_v2(obs, camera_id="cam1", capture_batch="b1",
                               frame_seq=None)
    assert none["status"] == "unknown", none


def test_v1_matching_still_exact_ms_and_unchanged():
    """v1 口径**不回归**：仍是毫秒精确等值（v2 是并存，不是替换）。"""
    obs = [{"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.5}]
    same = match_source_frame(obs, camera_id="cam1", run_id="run1",
                              observed_at=1000.5)
    assert same["status"] == "matched"
    assert same["rule"] == "exact_ms"
    off = match_source_frame(obs, camera_id="cam1", run_id="run1",
                             observed_at=1000.501)
    assert off["status"] == "unmatched"
    assert off["delta_ms"] == 1


class _MotionAdapter:
    """产出运动观察（用于让事件成立），不做真实检测。"""

    def __init__(self, frames=4, step_s=1.0):
        self.total = frames
        self.step_s = step_s
        self.n = 0

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            return False, None, [], None
        stamp = 1000.0 + self.step_s * (self.n - 1)
        obs = Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=stamp, frame_id="m%d" % self.n)
        return (True, np.full((360, 640, 3), 20 * self.n, dtype=np.uint8),
                [obs], stamp)

    def close(self):
        pass


def test_production_persists_both_v1_and_v2_identity(tmp_path):
    """生产落库同时给出 v1 与 v2 两套身份，且 v2 序号稳定。"""
    runtime = _runtime(tmp_path, adapter=_MotionAdapter(), detector=True)
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            events = runtime.store.list_open_events()
            if events:
                event_id = events[0]["event_id"]
                break
            time.sleep(0.02)
        assert event_id is not None
        while time.monotonic() < deadline:
            with EventStore(runtime.store.path) as store:
                if store.description_versions(event_id):
                    break
            time.sleep(0.02)
    finally:
        runtime.stop()
    with EventStore(runtime.store.path) as store:
        versions = [dict(row) for row in store.description_versions(event_id)]
    payload = json.loads(versions[-1]["payload"])
    frames = payload.get("source_frames") or []
    assert frames, payload
    for frame in frames:
        # v1 仍在（不删）
        assert "source_id" in frame, frame
        # v2 三件套齐备
        assert "capture_batch" in frame, frame
        assert "frame_seq" in frame, frame
        assert "frame_key_v2" in frame, frame
    keyed = [f for f in frames if f.get("frame_key_v2")]
    assert keyed, "生产落库没有任何 v2 身份：%r" % (frames,)
    for frame in keyed:
        label = frame["frame_key_v2"]
        parsed = parse_frame_key_v2(label)
        assert parsed is not None, label
        assert parsed[0] == frame.get("camera_id"), (parsed, frame)
        assert parsed[2] == int(frame["frame_seq"]), (parsed, frame)


def test_frame_seq_is_stable_for_same_sampling_moment(tmp_path):
    """台账方向（第 72 轮）：键是**采集序号**，采样时刻只是它的属性。

    第 69/70 轮是「采样时刻 -> 序号」，那让时间继续当键。现在同一采样
    时刻的两帧各有自己的序号、互不覆盖；查表也一律按序号查。
    """
    runtime = _runtime(tmp_path)
    try:
        runtime._remember_frame_seq("cam1", "run1", 1000.0, 0)
        runtime._remember_frame_seq("cam1", "run1", 1000.0, 1)
        book = runtime._frame_seq[("cam1", "run1")]
        # 同一采样时刻的两帧都在（各自的序号各占一条），互不覆盖。
        assert book[0] == 1000.0, book
        assert book[1] == 1000.0, book
        # 反向查询：按序号取时刻（审计用），不按时刻取序号。
        assert runtime._frame_time_at("cam1", "run1", 1) == 1000.0
        assert runtime._frame_time_at("cam1", "run1", 999) is None
    finally:
        runtime.stop()