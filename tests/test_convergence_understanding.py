"""收敛运行时理解集成：唯一 worker、失败不阻断事件、重启后版本一致。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class FrameAdapter:
    run_id = "run1"

    def __init__(self, batches):
        self._batches = list(batches)

    def read_frame(self):
        if not self._batches:
            return False, None, [], None
        batch = self._batches.pop(0)
        # 真实尺寸：低于 MIN_FRAME_PIXELS 的帧会被理解链路主动拒绝。
        return True, np.zeros((360, 640, 3), dtype=np.uint8), list(batch), 1000.0

    def close(self):
        pass


class Provider:
    def __init__(self, text="画面发生变化"):
        self.text = text

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": self.text}


class Failing:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise RuntimeError("model_timeout")


def _obs(t=1000.0, frame="f1"):
    return Observation.build(camera_id="cam1", run_id="run1", kind="motion",
                             observed_at=t, frame_id=frame)


def _start(tmp_path, provider, batches):
    adapter = FrameAdapter(batches)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider, understanding_model_ref="m1")
    runtime.start()
    return runtime


def _wait(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_runtime_writes_one_description_version(tmp_path):
    runtime = _start(tmp_path, Provider(), [[_obs()]])
    try:
        assert _wait(lambda: runtime.understanding.status()["ok"] >= 1)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        # ok 计数在写事务内递增，提交可能稍晚于计数可见。
        assert _wait(lambda: len(runtime.store.description_versions(event_id)) >= 1)
        versions = runtime.store.description_versions(event_id)
        assert len(versions) == 1
        assert versions[0]["model_ref"] == "m1"
        assert versions[0]["source"] == "vlm"
    finally:
        runtime.stop()


def test_model_failure_keeps_event_and_evidence(tmp_path):
    runtime = _start(tmp_path, Failing(), [[_obs()]])
    try:
        assert _wait(lambda: runtime.understanding.status()["failed"] >= 1)
        events = runtime.store.list_open_events()
        assert len(events) == 1
        event_id = events[0]["event_id"]
        assert runtime.store.description_versions(event_id) == []
        assert runtime.store.notifications_of(event_id)
    finally:
        runtime.stop()


def test_no_provider_drops_without_blocking(tmp_path):
    runtime = _start(tmp_path, None, [[_obs()]])
    try:
        assert _wait(lambda: runtime.understanding.status()["dropped"] >= 1)
        assert len(runtime.store.list_open_events()) == 1
    finally:
        runtime.stop()


def test_versions_survive_restart(tmp_path):
    runtime = _start(tmp_path, Provider("第一次描述"), [[_obs()]])
    try:
        assert _wait(lambda: runtime.understanding.status()["ok"] >= 1)
        event_id = runtime.store.list_open_events()[0]["event_id"]
    finally:
        runtime.stop()
    # 重启后只读同一事件库：描述版本仍存在且唯一
    from scam.event_store import EventStore
    with EventStore(tmp_path / "events.db") as store:
        versions = store.description_versions(event_id)
        assert len(versions) == 1
        assert versions[0]["text"] == "第一次描述"
        assert store.get_event(event_id)["state"] == "closed"
        assert store.get_event(event_id)["end_reason"] == "shutdown"
