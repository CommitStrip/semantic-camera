"""SSE 与运行时接线：批量路径必须发布通知。"""

from __future__ import annotations

import time

import numpy as np

from scam.convergence_bus import ConvergenceBus
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class Adapter:
    run_id = "r1"

    def __init__(self, total=14, active=(3, 8)):
        self.n = 0
        self.total = total
        self.active = active

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            time.sleep(0.05)
            return False, None, [], None
        observed_at = time.time() + self.n * 0.1
        observations = []
        if self.active[0] <= self.n <= self.active[1]:
            observations = [Observation.build(
                camera_id="cam1", run_id="r1", kind="motion",
                observed_at=observed_at, frame_id="f%d" % self.n)]
        return (True, np.zeros((360, 640, 3), np.uint8), observations,
                observed_at)

    def close(self):
        pass


def _drain(subscriber):
    events = []
    while not subscriber.empty():
        events.append(subscriber.get_nowait())
    return events


def test_runtime_publishes_event_opened(tmp_path):
    bus = ConvergenceBus()
    subscriber = bus.subscribe()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: Adapter(), quiesce_s=0.5, bus=bus)
    runtime.start()
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if bus.status()["published"]:
                break
            time.sleep(0.05)
        time.sleep(0.3)
    finally:
        runtime.stop()
    types = [item["type"] for item in _drain(subscriber)]
    assert "event_opened" in types, types


def test_runtime_without_bus_still_runs(tmp_path):
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: Adapter(), quiesce_s=0.5)
    assert runtime.bus is None
    runtime.start()
    try:
        time.sleep(1.0)
    finally:
        alive = runtime.stop()
    assert alive == []
