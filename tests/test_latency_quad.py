"""四维延迟：无样本即失败，负延迟单独暴露。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.latency_quad as quad
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path, *, with_description=True, with_notification=True,
          v2=False):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if with_description:
            store.add_description("d1", event, 1, "vlm", "描述一", "low",
                                  model_ref="m", t_created=1005.0,
                                  payload={"kind": "observation"})
        if v2:
            store.add_description("d2", event, 2, "vlm", "融合", "low",
                                  model_ref="m", t_created=1010.0,
                                  payload={"stage": "fused"})
        if with_notification:
            store.conn.execute(
                "insert into notifications (notification_id, event_id, kind,"
                " dedupe_key, channel, t_event, created_at, state, text)"
                " values (?,?,?,?,?,?,?,?,?)",
                ("n1", event, "initial_fact", "", "workbench", 1000.0,
                 1002.0, "available", "提醒"))
        store.conn.commit()
    return db


def test_missing_db_reports_problem(tmp_path):
    report = quad.collect(tmp_path / "nope.db")
    assert "db_missing" in report["problems"]
    assert quad.main(["--db", str(tmp_path / "nope.db")]) == 1


def test_no_events_reports_problem(tmp_path):
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    report = quad.collect(db)
    assert "no_events" in report["problems"]


def test_metrics_computed_from_real_timestamps(tmp_path):
    db = _seed(tmp_path, v2=True)
    report = quad.collect(db)
    assert report["metrics"]["record"]["n"] == 1
    assert report["metrics"]["v1_visible"]["n"] == 1
    assert report["metrics"]["v2_fused"]["n"] == 1
    assert report["metrics"]["notify"]["n"] == 1
    assert report["metrics"]["v1_visible"]["p50"] == 5.0
    assert report["metrics"]["v2_fused"]["p50"] == 10.0
    assert report["metrics"]["notify"]["p50"] == 2.0


def test_missing_description_reports_no_samples(tmp_path):
    db = _seed(tmp_path, with_description=False)
    report = quad.collect(db)
    assert report["metrics"]["v1_visible"] is None
    assert "no_samples:v1_visible" in report["problems"]


def test_missing_v2_reports_no_samples(tmp_path):
    db = _seed(tmp_path, v2=False)
    report = quad.collect(db)
    assert report["metrics"]["v2_fused"] is None
    assert "no_samples:v2_fused" in report["problems"]


def test_negative_latency_counted_not_hidden(tmp_path):
    """描述早于事件开始（时钟映射错误）必须单独计数，不能当正常样本。"""
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        store.add_description("d1", event, 1, "vlm", "描述", "low",
                              model_ref="m", t_created=900.0,
                              payload={"kind": "observation"})
        store.conn.commit()
    report = quad.collect(db)
    assert report["negative_counts"]["v1"] >= 1
    assert report["metrics"]["v1_visible"] is None


def test_cli_writes_json(tmp_path):
    db = _seed(tmp_path, v2=True)
    out = tmp_path / "lat.json"
    code = quad.main(["--db", str(db), "--json-out", str(out)])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schema"] == "scam.latency-quad/v1"
