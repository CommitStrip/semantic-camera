"""P2-4：事件闭合必须补投结束后帧（含静默闭合）。"""

from __future__ import annotations

import time

import numpy as np

from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class Adapter:
    run_id = "run1"

    def __init__(self, total=40, active=(5, 10)):
        self.n = 0
        self.total = total
        self.active = active

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            time.sleep(0.05)
            return False, None, [], None
        observations = []
        if self.active[0] <= self.n <= self.active[1]:
            observations = [Observation.build(
                camera_id="cam1", run_id="run1", kind="motion",
                observed_at=1000.0 + self.n * 0.1, frame_id="f%d" % self.n)]
        return (True, np.full((360, 640, 3), 10 * self.n, np.uint8),
                observations, 1000.0 + self.n * 0.1)

    def close(self):
        pass


class Provider:
    def __init__(self):
        self.frames_per_call = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.frames_per_call.append(len(frames_bgr))
        return {"text": "画面中有一名人员经过"}


def _runtime(tmp_path, provider, **kwargs):
    adapter = Adapter()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        understanding_provider=provider, understanding_model_ref="stub",
        **kwargs)
    runtime.start()
    return runtime


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_quiesce_close_submits_post_frame(tmp_path):
    """静默闭合也必须补投后帧（此前 tick 闭合被完全丢弃）。"""
    provider = Provider()
    runtime = _runtime(tmp_path, provider, quiesce_s=0.5,
                       merge_gap_s=10.0)
    try:
        assert _wait(lambda: runtime.understanding.status()["ok"] >= 2), \
            runtime.understanding.status()
        # onset 现在稳定带上前帧（2 帧），闭合阶段带峰值帧+结束帧（2 帧）。
        # 此前 onset 只有 1 帧是因为前帧取不到，不是期望行为。
        assert sorted(provider.frames_per_call) == [2, 2], \
            provider.frames_per_call
    finally:
        runtime.stop()
    import json
    with __import__("scam.event_store", fromlist=["EventStore"]).EventStore(
            tmp_path / "events.db") as store:
        stages = [json.loads(row["payload"])["stage"]
                  for row in store.conn.execute(
                      "SELECT payload FROM description_versions")]
        assert "onset" in stages and "close" in stages


def test_no_post_frame_available_does_not_fabricate(tmp_path):
    """事件在最后一帧附近闭合、没有更新后帧时不得伪造补投。"""
    provider = Provider()
    runtime = _runtime(tmp_path, provider, quiesce_s=60.0, merge_gap_s=60.0)
    try:
        assert _wait(lambda: runtime.understanding.status()["ok"] >= 1)
        time.sleep(0.5)
        # 没有闭合，因此不应有 close 阶段调用
        assert len(provider.frames_per_call) == 1
    finally:
        runtime.stop()
