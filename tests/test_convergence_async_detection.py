"""P1 验收：慢速检测器不得拖慢相机读帧与事件落库。"""

from __future__ import annotations

import time

import numpy as np

from scam.convergence_detection import CameraDetection
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class SlowDetector:
    """每次检测阻塞 0.5 秒：同步实现会让读帧严重退化。"""

    def __init__(self, delay_s=0.5):
        self.delay_s = delay_s
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        time.sleep(self.delay_s)
        return [{"cls": "person", "conf": 0.9,
                 "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]


class CountingAdapter:
    run_id = "run1"

    def __init__(self, batches):
        self._batches = list(batches)
        self.reads = 0

    def read_frame(self):
        self.reads += 1
        if not self._batches:
            time.sleep(0.001)
            return False, None, [], None
        batch = self._batches.pop(0)
        return True, np.zeros((360, 640, 3), dtype=np.uint8), list(batch), 1000.0

    def close(self):
        pass


def _obs(i):
    return Observation.build(camera_id="cam1", run_id="run1", kind="motion",
                             observed_at=1000.0 + i * 0.1, frame_id="f%d" % i)


def test_slow_detector_does_not_block_reading(tmp_path):
    """读帧数必须随运行时间线性增长，不能被 0.5s/帧 的检测压住。"""
    adapter = CountingAdapter([[_obs(i)] for i in range(200)])
    detector = SlowDetector(delay_s=0.5)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, detector))
    runtime.start()
    try:
        time.sleep(2.0)
        reads_in_2s = adapter.reads
    finally:
        runtime.stop()
    # 同步实现：2 秒内最多 4 次读帧；异步实现应显著更多。
    assert reads_in_2s >= 20, (
        "2 秒仅读帧 %d 次，检测仍在同步阻塞相机线程" % (reads_in_2s,))
    assert detector.calls >= 1


def test_detection_queue_is_bounded_and_counted(tmp_path):
    """检测积压时丢旧保新并计数，不无限增长。"""
    adapter = CountingAdapter([[_obs(i)] for i in range(200)])
    detector = SlowDetector(delay_s=0.5)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, detector))
    runtime.start()
    try:
        time.sleep(1.5)
        status = runtime.status()
    finally:
        runtime.stop()
    assert status["detection_dropped"] >= 1, status
    for state in runtime._detection_queues.values():
        assert state["queue"].maxsize == runtime.DETECTION_QUEUE_SIZE


def test_events_still_recorded_with_slow_detector(tmp_path):
    adapter = CountingAdapter([[_obs(0)], [_obs(1)]])
    detector = SlowDetector(delay_s=0.3)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, detector))
    runtime.start()
    try:
        # 等“事件被记录”而不是“事件仍开放”：事件可能已按静默窗口闭合，
        # 只看开放列表会偶发落空（曾因此失败）。
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0] > 0:
                break
            time.sleep(0.01)
        total = runtime.store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        assert total > 0, "慢检测器不应阻止事件落库"
    finally:
        runtime.stop()
