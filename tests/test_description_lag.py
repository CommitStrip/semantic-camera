"""描述滞后必须可见：用户要能知道描述比事件晚了多久。"""

from __future__ import annotations

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState


def _event(db, ts=1000.0):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=ts, frame_id="f%s" % ts))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_detail_reports_description_lag(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        store.add_description("d1", event, 1, "vlm", "画面变化", "low",
                              t_created=1059.4)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["description_lag_s"] == 59.4


def test_detail_without_description_has_null_lag(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["description_lag_s"] is None
    assert detail["understanding"]["state"] == "not_requested"


def test_lag_uses_earliest_description(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        store.add_description("d2", event, 2, "vlm", "第二次", "low",
                              t_created=1070.0)
        store.add_description("d1", event, 1, "vlm", "第一次", "low",
                              t_created=1012.5)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["description_lag_s"] == 12.5
