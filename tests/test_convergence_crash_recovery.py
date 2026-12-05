"""异常遗留事件必须在下次启动收口（设计 §7）。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class FrameAdapter:
    run_id = "run1"

    def __init__(self, batches=()):
        self._batches = list(batches)

    def read_frame(self):
        if not self._batches:
            return False, None, [], None
        return True, np.zeros((8, 8, 3), np.uint8), list(self._batches.pop(0)), 1.0

    def close(self):
        pass


def _leave_open_event(db):
    """模拟崩溃：写入开放事件后不调用 shutdown。"""
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_startup_closes_stale_open_event(tmp_path):
    db = tmp_path / "events.db"
    event = _leave_open_event(db)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(db), adapter_factory=lambda c: FrameAdapter())
    try:
        assert runtime.recovered_open_events == 1
        with EventStore(db) as store:
            row = store.get_event(event)
            assert row["state"] == "closed"
            assert row["end_reason"] == "crash_recovery"
    finally:
        runtime.stop()


def test_startup_with_no_stale_events_reports_zero(tmp_path):
    db = tmp_path / "events.db"
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(db), adapter_factory=lambda c: FrameAdapter())
    try:
        assert runtime.recovered_open_events == 0
    finally:
        runtime.stop()


def test_status_exposes_recovery_count(tmp_path):
    db = tmp_path / "events.db"
    _leave_open_event(db)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(db), adapter_factory=lambda c: FrameAdapter())
    try:
        assert runtime.status()["recovered_open_events"] == 1
    finally:
        runtime.stop()


def test_normal_shutdown_uses_shutdown_not_crash_recovery(tmp_path):
    db = tmp_path / "events.db"
    obs = Observation.build(camera_id="cam1", run_id="run1", kind="motion",
                            observed_at=1000.0, frame_id="f1")
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(db), adapter_factory=lambda c: FrameAdapter([[obs]]))
    runtime.start()
    time.sleep(0.2)
    runtime.stop()
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT state, end_reason FROM events").fetchall()
        assert rows, "应至少产生一个事件"
        for row in rows:
            assert row["state"] == "closed"
            assert row["end_reason"] == "shutdown"
