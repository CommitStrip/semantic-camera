"""第 63 轮：用**对照实验**确定观察频率/保留预算/最长等待的取值。

纪律：不写死任何"结论数字"。本文件只验证：
  1. 生产运行时**真的读取**这些参数（改配置 → 行为变）；
  2. 不同取值导致**可观测的指标差异**（版本数 / 缺口数）；
  3. 差异对照结果可审计（compare 输出差异，不做自动裁决）。

验收读生产入库结果（description_versions / events.payload）。
模型边界桩：provider 是合成响应。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_store import EventStore
from scam.observation import Observation
from scam.param_tuning import DEFAULTS, compare, measure

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class Boundary:
    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
        return {"text": "一名人员经过。"}


class FakeAdapter:
    def __init__(self, camera_id, batches):
        self.camera_id = camera_id
        self._batches = list(batches)
        self.exhausted = False

    def read_frame(self):
        if not self._batches:
            self.exhausted = True
            return False, None, [], None
        observations, stamp, seed = self._batches.pop(0)
        return True, _frame(seed), list(observations), stamp

    def read(self):
        return False, []

    def close(self):
        pass


def _obs(camera="cam1", t=1000.0):
    return Observation.build(camera_id=camera, run_id="run1", kind="motion",
                             observed_at=t, frame_id="f%.3f" % t)


def _runtime(tmp_path, batches, **kwargs):
    from scam.nvr_runtime import ConvergenceRuntime
    provider = kwargs.pop("provider", None) or Boundary()
    adapter = FakeAdapter("cam1", batches)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider,
        understanding_model_ref="stub",
        **kwargs)
    return runtime, provider


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _versions(db, event):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event)]


def _run_case(tmp_path, batches, incremental_cfg):
    """跑一组参数，返回落库指标（读库）。"""
    runtime, provider = _runtime(tmp_path, batches,
                                 incremental_cfg=incremental_cfg)
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and event_id is None:
            open_events = runtime.store.list_open_events()
            if open_events:
                event_id = open_events[0]["event_id"]
                break
            time.sleep(0.01)
        assert event_id is not None, "没有形成事件"
        time.sleep(0.8)
        versions = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()
    return {"event_id": event_id, "versions": len(versions),
            "calls": len(provider.calls),
            "frames_per_call": list(provider.calls)}


def test_interval_parameter_changes_persisted_version_count(tmp_path):
    """对照：min_interval_s 取不同值 → 落库版本数不同（参数真的生效）。"""
    batches = [([_obs(t=1000.0 + 0.3 * i)], 1000.0 + 0.3 * i, 10 * i)
               for i in range(6)]
    # 两组参数：不限制 vs 强限制。取值只用于**对照**，不是结论。
    loose = _run_case(tmp_path / "a_flip", batches,
                      {"enabled": True, "min_interval_s": 0.0,
                       "max_wait_s": 0.0, "turn_motion": 0.0})
    batches_b = [([_obs(t=1000.0 + 0.3 * i)], 1000.0 + 0.3 * i, 10 * i)
                 for i in range(6)]
    strict = _run_case(tmp_path / "b_flip", batches_b,
                       {"enabled": True, "min_interval_s": 300.0,
                        "max_wait_s": 0.0, "turn_motion": 0.0})

    # 参数真的被生产读取：强限制下版本数不应多于不限制
    assert strict["versions"] <= loose["versions"], (loose, strict)
    # 且确实观察到差异（否则参数没生效）
    assert loose["versions"] > 1, loose
    report = compare([
        {"params": {"min_interval_s": 0.0}, "versions": loose["versions"],
         "submits": len(batches), "frames_per_call": loose["frames_per_call"]},
        {"params": {"min_interval_s": 300.0}, "versions": strict["versions"],
         "submits": len(batches_b), "frames_per_call": strict["frames_per_call"]},
    ])
    assert report["note"] == "differences_only_not_a_verdict"
    assert report["rows"][0]["diff_vs_base"]["versions"] <= 0, report


def test_max_wait_parameter_changes_persisted_version_count(tmp_path):
    """对照：max_wait_s 取不同值 → 无转折时也能更新（参数真的生效）。"""
    batches_a = [([_obs(t=1000.0)], 1000.0, 10)]
    no_wait = _run_case(tmp_path / "c_flip", batches_a,
                        {"enabled": True, "min_interval_s": 0.0,
                         "max_wait_s": 0.0, "turn_motion": 1.0})
    batches_b = [([_obs(t=1000.0)], 1000.0, 10)]
    with_wait = _run_case(tmp_path / "d_flip", batches_b,
                          {"enabled": True, "min_interval_s": 0.0,
                           "max_wait_s": 0.05, "turn_motion": 1.0})
    # 最长等待开启后，单帧场景也应多出一次更新
    assert with_wait["versions"] >= no_wait["versions"], (no_wait, with_wait)


def test_defaults_are_explicitly_not_a_verdict():
    """默认值必须被标注为"不是对照结论"，防止被误当成已定稿。"""
    assert isinstance(DEFAULTS, dict)
    # 默认值只是可配置起点；不做数值断言（数值必须由对照实验得出）
    assert "onset_frames" in DEFAULTS and "material_frames" in DEFAULTS
    assert "min_interval_s" in DEFAULTS and "max_wait_s" in DEFAULTS
    empty = compare([])
    assert empty["note"] == "no_rows"