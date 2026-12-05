"""附加观察与规则裁决测试：检测不建事件、规则不改事件边界。"""

from __future__ import annotations

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


@pytest.fixture()
def env(tmp_path):
    with EventStore(tmp_path / "e.db") as store:
        yield store, EventProjector(store)


def _obs(kind, t, frame, obj=None):
    return Observation.build(camera_id="cam1", run_id="run1", kind=kind,
                             observed_at=t, frame_id=frame, object_ref=obj)


def test_object_observation_without_event_is_not_created(env):
    store, projector = env
    decision = projector.attach_observation(
        _obs("object", 1000.0, "f1", obj="person-1"))
    assert decision.action == "unassociated"
    assert decision.event_id is None
    assert store.list_open_events() == []
    assert store.conn.execute(
        "SELECT COUNT(*) FROM events").fetchone()[0] == 0
    assert store.get_observation(
        _obs("object", 1000.0, "f1", obj="person-1").observation_id) is not None


def test_object_observation_attaches_to_open_event(env):
    store, projector = env
    opened = projector.observe(_obs("motion", 1000.0, "f1"))
    event_id = opened[0].event_id
    before = dict(store.get_event(event_id))
    decision = projector.attach_observation(
        _obs("object", 1000.5, "f2", obj="person-1"))
    assert decision.action == "attached"
    assert decision.event_id == event_id
    after = store.get_event(event_id)
    assert after["t_start"] == before["t_start"]
    assert after["t_last"] == before["t_last"]      # 边界不被对象推进
    assert after["observation_count"] == before["observation_count"]
    assert "object" in after["kinds_seen"]
    assert "person-1" in after["object_refs"]
    attachment = store.attachment_of(
        _obs("object", 1000.5, "f2", obj="person-1").observation_id)
    assert attachment["role"] == "member"


def test_rule_decision_does_not_change_event(env):
    store, projector = env
    opened = projector.observe(_obs("motion", 1000.0, "f1"))
    event_id = opened[0].event_id
    before = dict(store.get_event(event_id))
    assert store.add_rule_decision(
        "d1", "cam1", "enter-dwell", "high", "closed",
        1000.0, 1001.0, event_id=event_id, evidence_state="metadata_only")
    after = store.get_event(event_id)
    for key in ("t_start", "t_last", "t_end", "end_reason", "state",
                "observation_count"):
        assert after[key] == before[key]
    assert len(store.rule_decisions_of(event_id)) == 1
