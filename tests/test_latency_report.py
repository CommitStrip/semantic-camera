"""时延报告测试：按 kind 分组、分项统计、缺库拒绝、口径诚实。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.latency_report as latency
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(db) as store:
        change = Observation.build(camera_id="cam1", run_id="run1",
                                   kind="change", observed_at=1000.0,
                                   frame_id="f1")
        motion = Observation.build(camera_id="cam1", run_id="run1",
                                   kind="motion", observed_at=1000.0,
                                   frame_id="f2")
        store.record_observation(change, received_at=1000.25)
        store.record_observation(motion, received_at=1004.0)
        store.open_event("e1", "cam1", "run1", change.observation_id, 1000.0,
                         created_at=1000.3)
        store.attach_observation("e1", change.observation_id, "member")
        store.add_description("d1", "e1", 1, "vlm", "描述", "low",
                              t_created=1001.5)
        store.add_notification("n1", "e1", "initial_fact", "提醒",
                               dedupe_key="i", t_event=1000.0,
                               created_at=1000.4)
    return db


def test_measure_groups_by_kind(tmp_path):
    report = latency.measure(_seed(tmp_path))
    by_kind = report["change_to_record_by_kind"]
    assert by_kind["change"]["p50_ms"] == pytest.approx(250.0, abs=1)
    assert by_kind["motion"]["p50_ms"] == pytest.approx(4000.0, abs=1)
    assert report["change_to_first_understanding"]["p50_ms"] == pytest.approx(
        1500.0, abs=1)
    assert report["notification_delivery"]["p50_ms"] == pytest.approx(
        400.0, abs=1)
    assert "host_receive" in report["source"]


def test_missing_db_rejected(tmp_path):
    assert latency.main(["--db", str(tmp_path / "nope.db")]) == 2


def test_no_descriptions_yields_zero_count(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(db) as store:
        obs = Observation.build(camera_id="cam1", run_id="run1",
                                kind="motion", observed_at=1000.0,
                                frame_id="f1")
        store.record_observation(obs)
        store.open_event("e1", "cam1", "run1", obs.observation_id, 1000.0)
    report = latency.measure(db)
    assert report["change_to_first_understanding"]["count"] == 0
