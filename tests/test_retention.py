"""保留策略：默认只出计划，删除必须显式执行；未闭合事件永不删除。"""

from __future__ import annotations

import os
import time

import numpy as np
import pytest

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.retention import apply, plan, render_text

DAY = 86400.0


def _seed(tmp_path):
    """两个旧事件（200 天前）+ 一个近期事件 + 一个未闭合旧事件。"""
    db = tmp_path / "events.db"
    now = time.time()
    created = {}
    with EventStore(str(db)) as store:
        for label, age, camera, close_it in (
                ("old1", 200, "cam1", True),
                ("old2", 220, "cam1", True),
                ("recent", 1, "cam1", True),
                ("open_old", 300, "cam1", False)):
            decisions = EventProjector(store).observe(Observation.build(
                camera_id=camera, run_id="run-" + label, kind="motion",
                observed_at=now - age * DAY, frame_id="f-" + label))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            if close_it:
                store.close_event(event_id, t_end=now - age * DAY + 5,
                                  end_reason="quiesce_timeout")
            store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                                  "描述 " + label, "low", model_ref="m",
                                  t_created=now - age * DAY)
            created[label] = event_id
    frames = {}
    for label, age in (("old1", 200), ("recent", 1)):
        unique = np.full((360, 640, 3), 7 if label == "old1" else 9, np.uint8)
        evidence_id, _err = save_event_frame(
            str(db), "cam1", created[label], unique,
            observed_at=now - age * DAY)
        frames[label] = evidence_id
    return db, created, frames, now


def _evidence_files(db):
    base = os.path.dirname(os.path.abspath(str(db)))
    found = []
    for root, _dirs, names in os.walk(base):
        for name in names:
            if name.endswith(".jpg"):
                found.append(os.path.join(root, name))
    return found


def test_plan_lists_old_but_not_recent(tmp_path):
    db, created, frames, now = _seed(tmp_path)
    planned = plan(str(db), now=now, events_days=90, evidence_days=30)
    listed = {item["event_id"] for item in planned["events"]}
    assert created["old1"] in listed
    assert created["old2"] in listed
    assert created["recent"] not in listed


def test_open_event_is_never_planned(tmp_path):
    """未闭合事件还在进行中，删掉就是丢事实。"""
    db, created, frames, now = _seed(tmp_path)
    planned = plan(str(db), now=now, events_days=90, evidence_days=30)
    listed = {item["event_id"] for item in planned["events"]}
    assert created["open_old"] not in listed


def test_plan_does_not_touch_data(tmp_path):
    db, created, frames, now = _seed(tmp_path)
    files_before = set(_evidence_files(db))
    plan(str(db), now=now, events_days=90, evidence_days=30)
    assert set(_evidence_files(db)) == files_before
    with EventStore(str(db)) as store:
        assert store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0] == 4
    assert "未删除任何数据" in render_text(
        plan(str(db), now=now, events_days=90, evidence_days=30))


def test_apply_removes_old_rows_and_files(tmp_path):
    db, created, frames, now = _seed(tmp_path)
    planned = plan(str(db), now=now, events_days=90, evidence_days=30)
    result = apply(planned, str(db))
    assert result["events_deleted"] == 2
    assert result["files_deleted"] == 1      # 只有 old1 的帧超期
    assert result["bytes_freed"] > 0
    with EventStore(str(db)) as store:
        remaining = {row["event_id"] for row in store.conn.execute(
            "SELECT event_id FROM events")}
        assert created["old1"] not in remaining
        assert created["recent"] in remaining
        assert created["open_old"] in remaining
        # 连带清理：旧事件的描述不能成为悬空行
        orphans = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions WHERE event_id=?",
            (created["old1"],)).fetchone()[0]
        assert orphans == 0


def test_missing_evidence_file_is_counted_not_fatal(tmp_path):
    db, created, frames, now = _seed(tmp_path)
    for path in _evidence_files(db):
        os.remove(path)
    planned = plan(str(db), now=now, events_days=90, evidence_days=30)
    result = apply(planned, str(db))
    assert result["files_missing"] >= 1
    assert result["failures"] == []


def test_apply_reports_unavailable_plan(tmp_path):
    result = apply({"available": False}, str(tmp_path / "nope.db"))
    assert result["failures"] == ["plan_unavailable"]
