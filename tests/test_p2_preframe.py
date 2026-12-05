"""P2 验收：变化前帧在缓存预热后必须被取到；首帧缺失不伪造。"""

from __future__ import annotations

import time

import numpy as np

from scam.frame_ring import FrameRing
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class Adapter:
    run_id = "run1"

    def __init__(self, quiet_frames=0, total=30):
        self.n = 0
        self.quiet_frames = quiet_frames
        self.total = total

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            time.sleep(0.05)
            return False, None, [], None
        observations = []
        if self.n > self.quiet_frames:
            observations = [Observation.build(
                camera_id="cam1", run_id="run1", kind="motion",
                observed_at=1000.0 + self.n * 0.1, frame_id="f%d" % self.n)]
        return (True, np.full((360, 640, 3), 10 * self.n, np.uint8),
                observations, 1000.0 + self.n * 0.1)

    def close(self):
        pass


class Provider:
    def __init__(self):
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append([int(frame.mean()) for frame in frames_bgr])
        return {"text": "画面发生变化"}


def _run(tmp_path, quiet_frames):
    adapter = Adapter(quiet_frames=quiet_frames)
    provider = Provider()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        understanding_provider=provider, understanding_model_ref="stub")
    runtime.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not provider.calls:
        time.sleep(0.02)
    runtime.stop()
    return provider.calls


def test_pre_frame_included_after_warmup(tmp_path):
    calls = _run(tmp_path, quiet_frames=10)
    assert calls, "未产生任何理解调用"
    assert len(calls[0]) == 2, calls
    assert calls[0][0] < calls[0][1], "前一帧必须早于当前帧"


def test_first_frame_has_no_pre_frame_and_is_not_faked(tmp_path):
    calls = _run(tmp_path, quiet_frames=0)
    assert calls
    assert len(calls[0]) == 1, "首帧无前帧时必须只传 1 帧，不得复制当前帧冒充"


def test_before_is_strictly_earlier():
    ring = FrameRing(capacity=4)
    ring.push(np.zeros((2, 2, 3), np.uint8), 1000.0)
    assert ring.before(1000.0) is None      # 严格早于：同刻不算
    assert ring.before(1000.1) is not None
