"""收敛运行时证据帧集成：事件打开时保存原帧并绑定。"""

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
        self.closed = False

    def read_frame(self):
        if not self._batches:
            return False, None, [], None
        batch = self._batches.pop(0)
        return True, np.zeros((32, 48, 3), dtype=np.uint8), list(batch), 1000.0

    def close(self):
        self.closed = True


def test_event_open_saves_frame_evidence(tmp_path):
    observation = Observation.build(
        camera_id="cam1", run_id="run1", kind="motion",
        observed_at=1000.0, frame_id="f1")
    adapter = FrameAdapter([[observation]])
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter)
    runtime.start()
    # 全量并发下相机线程可能被抢占数秒才建立事件：给足窗口。
    # 断言不放宽（仍要求事件确实建立），只是不把调度延迟当成缺陷。
    deadline = time.monotonic() + 20.0
    event_id = None
    while time.monotonic() < deadline:
        rows = runtime.store.list_open_events()
        if rows:
            event_id = rows[0]["event_id"]
            break
        time.sleep(0.01)
    assert event_id
    # 全量并发下事件刚建立时证据可能尚未落库：给足等待并带诊断，
    # 而不是靠缩短断言掩盖竞态。
    deadline = time.monotonic() + 15.0
    payload = {}
    while time.monotonic() < deadline:
        row = runtime.store.get_event(event_id)
        payload = json.loads(row["payload"] or "{}")
        if payload.get("best_frame_evidence_id"):
            break
        time.sleep(0.02)
    payload = json.loads(runtime.store.get_event(event_id)["payload"] or "{}")
    evidence_id = payload.get("best_frame_evidence_id")
    assert evidence_id and evidence_id.startswith("frame:"), (
        "事件建立后未写入证据帧；payload=%r，库内证据数=%d"
        % (payload, runtime.store.conn.execute(
            "SELECT COUNT(*) FROM evidence").fetchone()[0]))
    evidence = runtime.store.conn.execute(
        "SELECT * FROM evidence WHERE evidence_id=?",
        (evidence_id,)).fetchone()
    assert evidence["camera_id"] == "cam1"
    assert evidence["sha256"]
    assert (tmp_path / evidence["path"]).is_file()
    runtime.stop()
