"""P0-3：前端时间线与详情必须消费 events-v3，而不是旧库。"""

from __future__ import annotations

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState


def _seed(tmp_path):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        store.add_description("d1", event, 1, "vlm", "画面中有一名人员",
                              "low", model_ref="m1", t_created=1001.0,
                              payload={"object_facts": ["person×1"]})
    return db, event


def _state(tmp_path, db):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    return state


def test_list_serves_convergence_rows(tmp_path):
    db, event = _seed(tmp_path)
    payload = _state(tmp_path, db).list_event_facts_v2()
    assert payload["source"] == "convergence"
    ids = [row["event_id"] for row in payload["events"]]
    assert event in ids


def test_list_rows_carry_frontend_fields(tmp_path):
    db, _event = _seed(tmp_path)
    row = _state(tmp_path, db).list_event_facts_v2()["events"][0]
    # 前端时间线读取这些字段；缺任一列都会渲染空白。
    for field in ("event_id", "camera", "t_start", "state", "kinds",
                  "objects", "description_count"):
        assert field in row, field
    assert row["camera"] == "cam1"


def test_list_reports_description_count(tmp_path):
    db, _event = _seed(tmp_path)
    row = _state(tmp_path, db).list_event_facts_v2()["events"][0]
    assert row["description_count"] == 1


def test_detail_serves_convergence_and_aliases_camera(tmp_path):
    db, event = _seed(tmp_path)
    detail = _state(tmp_path, db).event_fact_detail(event)
    assert detail is not None
    assert detail.get("source") == "convergence"
    # 前端读 d.camera；新库字段名是 camera_id，必须补别名。
    assert detail.get("camera") == "cam1"
    assert len(detail.get("descriptions", [])) == 1


def test_no_convergence_db_falls_back_to_legacy(tmp_path):
    """未挂载新库时不得返回 convergence 来源（保持旧行为）。"""
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    payload = state.list_event_facts_v2()
    assert payload.get("source") != "convergence"


def test_unknown_event_detail_returns_none(tmp_path):
    db, _event = _seed(tmp_path)
    assert _state(tmp_path, db).event_fact_detail("nope") is None
