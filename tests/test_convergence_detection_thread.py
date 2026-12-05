"""检测线程生命周期：每相机一个、不泄漏、停止后退出。"""

from __future__ import annotations

import threading
import time

import numpy as np

from scam.convergence_detection import CameraDetection
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class Detector:
    def detect(self, frame):
        return []


class Adapter:
    run_id = "run1"

    def __init__(self, batch):
        self._batch = list(batch)

    def read_frame(self):
        if not self._batch:
            time.sleep(0.001)
            return False, None, [], None
        return True, np.zeros((360, 640, 3), np.uint8), [self._batch.pop(0)], 1000.0

    def close(self):
        pass


def _obs(camera, i):
    return Observation.build(camera_id=camera, run_id="run1", kind="motion",
                             observed_at=1000.0 + i * 0.1,
                             frame_id="f-%s-%d" % (camera, i))


def _thread_names():
    return [t.name for t in threading.enumerate()]


def _wait_for(predicate, *, timeout=15.0, interval=0.02):
    """等到条件成立；不成立返回 False，由调用方断言（不吞错）。

    这里不能用固定 sleep：检测线程是"首次有帧可检测时才创建"的，创建时机
    取决于相机线程取帧速度。全量跑时机器被几千个用例抢 CPU，固定 0.5 秒
    完全可能还没轮到 cam2 投递，于是"每相机一个线程"被误判成缺陷。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_one_detection_thread_per_camera(tmp_path):
    adapters = {c: Adapter([_obs(c, i) for i in range(50)])
                for c in ("cam1", "cam2")}
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"},
         {"id": "cam2", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapters[camera["id"]],
        detection_factory=lambda camera: CameraDetection(camera, Detector()))
    runtime.start()
    try:
        # 等两路都出现检测线程，再断言"恰好各一个"——断言本身没有放宽。
        ok = _wait_for(lambda: {"detection-cam1", "detection-cam2"}
                       <= set(_thread_names()) - {"detection"})
        names = _thread_names()
        assert ok, "检测线程未在超时内出现：%r" % (names,)
        assert names.count("detection-cam1") == 1
        assert names.count("detection-cam2") == 1
    finally:
        runtime.stop()
    assert _wait_for(lambda: not any(n.startswith("detection-")
                                     for n in _thread_names())), \
        "停止后检测线程未退出：%r" % (_thread_names(),)


def test_no_detection_thread_when_detection_absent(tmp_path):
    adapter = Adapter([_obs("cam1", 0)])
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter)
    runtime.start()
    try:
        time.sleep(0.3)
        assert not any(t.name.startswith("detection-")
                       for t in threading.enumerate())
    finally:
        runtime.stop()
