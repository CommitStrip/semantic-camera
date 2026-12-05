"""连续变化必须归并为单一事件（真实画面素材的合成扰动回归）。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _motion_run(store, *, count, start=1000.0, step=0.1, camera="cam1"):
    projector = EventProjector(store, merge_gap_s=10.0, quiesce_s=30.0)
    opened = None
    for index in range(count):
        decisions = projector.observe(Observation.build(
            camera_id=camera, run_id="run1", kind="motion",
            observed_at=start + index * step,
            frame_id="f%d" % index))
        for decision in decisions:
            if decision.action == "opened":
                opened = decision.event_id
    return opened


def test_continuous_change_collapses_into_one_event(tmp_path):
    """81 条相邻观察（与真实扰动实测同量级）不得拆成多个事件。"""
    db = tmp_path / "events.db"
    with EventStore(db) as store:
        _motion_run(store, count=81)
        total = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        assert total == 1
        row = store.conn.execute(
            "SELECT observation_count FROM events").fetchone()
        assert row["observation_count"] == 81


def test_gap_longer_than_merge_window_opens_new_event(tmp_path):
    """间隔超过归并窗必须开新事件——归并不是无脑合并。"""
    db = tmp_path / "events.db"
    with EventStore(db) as store:
        projector = EventProjector(store, merge_gap_s=2.0, quiesce_s=30.0)
        first = projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="a"))[0].event_id
        second = projector.observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1010.0, frame_id="b"))
        actions = [d.action for d in second]
        assert "closed" in actions and "opened" in actions
        total = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        assert total == 2
        assert first != [d.event_id for d in second if d.action == "opened"][-1]
