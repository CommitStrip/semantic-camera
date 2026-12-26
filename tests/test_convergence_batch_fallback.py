"""批量投影失败回退时不得自锁（真实缺陷回归）。"""

from __future__ import annotations

import time

import numpy as np
import pytest

from scam.convergence_detection import CameraDetection
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class OneShotAdapter:
    """每个相机制造一次批量投影，并在首个事件上触发失败路径。"""

    run_id = "run1"

    def __init__(self, camera_id, ts):
        self.camera_id = camera_id
        self._batch = [Observation.build(
            camera_id=camera_id, run_id="run1", kind="motion",
            observed_at=ts, frame_id="f-%s" % camera_id)]

    def read_frame(self):
        if not self._batch:
            return False, None, [], None
        batch = self._batch
        self._batch = []
        return True, "frame", batch, batch[0].observed_at

    def close(self):
        pass


class FailingDetector:
    """检测阶段抛错，制造批量路径异常 → 触发逐条回退。"""

    def detect(self, frame):
        raise RuntimeError("detector_boom")


# 60 秒而不是 20 秒：满负载全量跑时（同时加载模型、跑浏览器用例）两路相机
# 建事件会明显变慢，20 秒偶发不够用；真死锁则永远不会建出来，拉长等待
# 不会掩盖死锁，只是不再把“机器忙”误判成“自锁”。
def _wait_open(runtime, count, timeout=60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = runtime.status()
        failed = {e["camera"] for e in status["errors"]
                  if e["stage"] == "detect" and e["error"] == "RuntimeError"}
        if status["open_events"] >= count and len(failed) >= count:
            return status["open_events"]
        time.sleep(0.01)
    return runtime.status()["open_events"]


def test_two_cameras_both_open_events_under_fallback(tmp_path):
    """两路相机并发批量投影 + 检测异常回退，必须都建成事件且不死锁。"""
    adapters = {
        "cam1": OneShotAdapter("cam1", 1000.0),
        "cam2": OneShotAdapter("cam2", 1001.0),
    }
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"},
         {"id": "cam2", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        clock=lambda: 1001.0,
        adapter_factory=lambda camera: adapters[camera["id"]],
        detection_factory=lambda camera: CameraDetection(
            camera, FailingDetector()))
    runtime.start()
    try:
        opened = _wait_open(runtime, 2)
        assert opened == 2, (
            "等待 60 秒后只有 %d 个开放事件；errors=%s"
            % (opened, runtime.status()["errors"]))
        assert {e["camera"] for e in runtime.status()["errors"]
                if e["stage"] == "detect" and e["error"] == "RuntimeError"} == set(adapters)
    finally:
        runtime.stop()


def test_project_lock_is_reentrant():
    """回退路径在持有投影锁时再次进入；锁必须可重入。"""
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path := __import__("tempfile").mkdtemp()) + "/e.db",
        adapter_factory=lambda camera: OneShotAdapter("cam1", 1000.0))
    try:
        assert runtime._project_lock.__class__.__name__ == "RLock"
        with runtime._project_lock:
            with runtime._project_lock:      # 不可重入会在此自锁
                pass
    finally:
        runtime.stop()
