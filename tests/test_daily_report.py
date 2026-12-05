"""主动报告：数字要能核对，且必须说清"这是报告，不是告警"。"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.daily_report import build, render_text
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path, *, now=None):
    now = now or time.time()
    db = tmp_path / "events.db"
    ids = []
    with EventStore(str(db)) as store:
        for index, (offset, camera) in enumerate((
                (-3600.0, "cam1"),      # 窗内
                (-7200.0, "cam2"),      # 窗内
                (-3 * 86400.0, "cam1"))):  # 窗外（三天前）
            decisions = EventProjector(store).observe(Observation.build(
                camera_id=camera, run_id="r%d" % index, kind="motion",
                observed_at=now + offset, frame_id="f%d" % index))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            ids.append(event_id)
            store.close_event(event_id, t_end=now + offset + 5,
                              end_reason="quiesce_timeout")
        # 只有第一个事件有描述
        store.add_description("desc:%s:v1" % ids[0], ids[0], 1, "vlm",
                              "一名穿白色上衣的人走过门口", "low",
                              model_ref="m", t_created=now - 3600.0)
        store.add_rule_decision("dec:1", "cam1", "rule:1", "high",
                                "closed", now - 3600.0, now - 3595.0,
                                event_id=ids[0])
    return db, ids, now


def test_missing_db_is_reported(tmp_path):
    report = build(str(tmp_path / "nope.db"))
    assert report["available"] is False
    assert "db_missing" in report["problems"]
    assert "不可用" in render_text(report)


def test_window_excludes_old_events(tmp_path):
    db, ids, now = _seed(tmp_path)
    report = build(str(db), since=now - 86400.0, until=now)
    assert report["summary"]["events"] == 2
    assert "cam1" in report["summary"]["events_by_camera"]
    assert "cam2" in report["summary"]["events_by_camera"]


def test_coverage_and_rule_hits(tmp_path):
    db, ids, now = _seed(tmp_path)
    report = build(str(db), since=now - 86400.0, until=now)
    understanding = report["understanding"]
    assert understanding["events"] == 2
    assert understanding["events_with_description"] == 1
    assert understanding["coverage"] == pytest.approx(0.5)
    assert report["summary"]["rule_hits"] == 1
    assert report["summary"]["rule_hits_by_severity"] == {"high": 1}


def test_camera_filter(tmp_path):
    db, ids, now = _seed(tmp_path)
    report = build(str(db), since=now - 86400.0, until=now, camera="cam2")
    assert report["summary"]["events"] == 1
    assert report["summary"]["events_by_camera"] == {"cam2": 1}


def test_report_states_it_is_not_an_alert(tmp_path):
    db, ids, now = _seed(tmp_path)
    report = build(str(db), since=now - 86400.0, until=now)
    assert any("不是告警" in note for note in report["notes"])
    assert "不是告警" in render_text(report)


def test_events_without_description_are_listed_for_attention(tmp_path):
    db, ids, now = _seed(tmp_path)
    report = build(str(db), since=now - 86400.0, until=now)
    assert report["attention"]["events_without_description"] == 1


def test_report_is_json_serialisable(tmp_path):
    db, ids, now = _seed(tmp_path)
    text = json.dumps(build(str(db), since=now - 86400.0, until=now),
                      ensure_ascii=False)
    assert "daily-report" in text


def test_http_endpoint(tmp_path):
    import threading
    import urllib.request
    from scam.server import WorkbenchServer, WorkbenchState
    db, ids, now = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://%s:%d/api/reports/daily?hours=24" % server.server_address[:2]
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert payload["schema"] == "scam.daily-report/v1"
        assert payload["summary"]["events"] == 2
    finally:
        server.shutdown()
        server.server_close()
