"""P0-3：提醒横幅必须读新库，且分页语义与旧实现一致。"""

from __future__ import annotations

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState


def _seed(tmp_path, count=3):
    db = tmp_path / "e.db"
    events = []
    for index in range(count):
        with EventStore(db) as store:
            decisions = EventProjector(store).observe(Observation.build(
                camera_id="cam1", run_id="r%d" % index, kind="motion",
                observed_at=1000.0 + index * 100, frame_id="f%d" % index))
            event = [d.event_id for d in decisions
                     if d.action == "opened"][-1]
            events.append(event)
            store.conn.execute(
                "insert into notifications (notification_id, event_id, kind,"
                " dedupe_key, channel, t_event, created_at, state, text)"
                " values (?,?,?,?,?,?,?,?,?)",
                ("n%d" % index, event, "initial_fact", "", "workbench",
                 1000.0 + index * 100, 1000.5 + index * 100, "generated",
                 "提醒%d" % index))
            store.conn.commit()
    return db, events


def _state(tmp_path, db):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    return state


def test_notifications_come_from_convergence(tmp_path):
    db, _events = _seed(tmp_path)
    payload = _state(tmp_path, db).list_initial_notifications_v2(limit=10)
    assert payload["source"] == "convergence"
    assert len(payload["notifications"]) == 3


def test_generated_marked_available(tmp_path):
    db, _events = _seed(tmp_path, count=1)
    state = _state(tmp_path, db)
    first = state.list_initial_notifications_v2(limit=10)
    assert first["notifications"][0]["state"] == "available"
    # 幂等：再次读取仍是 available，不会回退。
    second = state.list_initial_notifications_v2(limit=10)
    assert second["notifications"][0]["state"] == "available"


def test_notifications_sorted_newest_first(tmp_path):
    db, _events = _seed(tmp_path)
    rows = _state(tmp_path, db).list_initial_notifications_v2(
        limit=10)["notifications"]
    created = [row["created_at"] for row in rows]
    assert created == sorted(created, reverse=True)


def test_cursor_given_only_when_page_full(tmp_path):
    db, _events = _seed(tmp_path, count=3)
    state = _state(tmp_path, db)
    full = state.list_initial_notifications_v2(limit=3)
    assert full["next_cursor"], "整页取满时必须给游标"
    partial = state.list_initial_notifications_v2(limit=10)
    assert partial["next_cursor"] is None


def test_cursor_paginates_without_duplicates(tmp_path):
    db, _events = _seed(tmp_path, count=4)
    state = _state(tmp_path, db)
    first = state.list_initial_notifications_v2(limit=2)
    second = state.list_initial_notifications_v2(
        limit=2, cursor=first["next_cursor"])
    first_ids = {row["notification_id"] for row in first["notifications"]}
    second_ids = {row["notification_id"] for row in second["notifications"]}
    assert not (first_ids & second_ids)


def test_user_confirmed_flag_is_boolean(tmp_path):
    db, events = _seed(tmp_path, count=1)
    with EventStore(db) as store:
        store.conn.execute(
            "update notifications set user_confirmed_at=? where"
            " notification_id='n0'", (2000.0,))
        store.conn.commit()
    row = _state(tmp_path, db).list_initial_notifications_v2(
        limit=10)["notifications"][0]
    assert row["user_confirmed"] is True


def test_no_convergence_db_keeps_legacy_shape(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    payload = state.list_initial_notifications_v2(limit=10)
    assert payload.get("source") != "convergence"
    assert payload["notifications"] == []
