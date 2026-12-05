"""A single real detection can produce a local hint, never a formal alarm."""
import pytest
import queue
from types import SimpleNamespace
import sqlite3

from scam.convergence_detection import CameraDetection
from scam.event_store import EventStore
from scam.win11_convergence import ConvergenceRuntime


ZONE = {"id": "zone", "cells": [207], "rules": [
    {"cls": "object", "template": "enter-dwell", "dwell_s": 5}]}
HIT = {"cls": "object", "conf": .9, "bbox": [.4, .4, .1, .2]}


class Detector:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = 0

    def detect(self, frame):
        self.calls += 1
        return next(self.results)


@pytest.mark.parametrize("initially_empty", [False, True])
def test_hint_threshold_idempotence_and_real_confirmation(tmp_path, initially_empty):
    detector = Detector(([[], [HIT], [HIT]] if initially_empty else [[HIT], [HIT]]))
    camera = CameraDetection({"id": "cam", "zones": [ZONE]}, detector)
    store = EventStore(tmp_path / "events.db")
    start = 1001 if initially_empty else 1000
    try:
        if initially_empty:
            assert camera.step(None, 1000000, "run") == ([], [])
        assert camera.step(None, start * 1000, "run") == ([], [])
        assert camera.due_hints((start + 4) * 1000, "run") == []
        camera.presence_tick((start + 5) * 1000, "run")
        hints = camera.due_hints((start + 5) * 1000, "run")
        assert len(hints) == 1
        hint = hints[0]
        assert hint["identity_status"] == "unconfirmed"
        assert hint["detection_count"] == 1
        assert hint["first_detected_at"] == start
        assert hint["threshold_s"] == 5
        assert hint["evidence_state"] == "metadata_only"
        assert store.add_candidate_hint(hint)
        assert not store.add_candidate_hint(camera.due_hints((start + 8) * 1000, "run")[0])
        assert len(store.list_candidate_hints()) == 1
        assert store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert store.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
        assert store.conn.execute("SELECT COUNT(*) FROM rule_decisions").fetchone()[0] == 0
        assert detector.calls == (2 if initially_empty else 1)
        observations, decisions = camera.step(None, (start + 9) * 1000, "run")
        assert observations and observations[0].kind == "object"
        assert camera.due_hints((start + 10) * 1000, "run") == []
        for transition in camera.candidate_transitions():
            store.transition_candidate_hints(**transition)
        assert store.list_candidate_hints()[0]["status"] == "confirmed_followup"
        assert detector.calls == (3 if initially_empty else 2)
    finally:
        store.close()


def test_changed_empty_retracts_historical_hint(tmp_path):
    camera = CameraDetection({"id": "cam", "zones": [ZONE]},
                             Detector([[HIT], []]))
    store = EventStore(tmp_path / "events.db")
    try:
        camera.step(None, 1000000, "run")
        store.add_candidate_hint(camera.due_hints(1005000, "run")[0])
        camera.step(None, 1006000, "run", change_regions=[(.4, .4, .1, .2)])
        for transition in camera.candidate_transitions():
            store.transition_candidate_hints(**transition)
        rows = store.list_candidate_hints()
        assert len(rows) == 1
        assert rows[0]["status"] == "retracted"
        assert rows[0]["transition_reason"] == "changed_region_negative"
        assert rows[0]["transition_at"] == 1006
    finally:
        store.close()


def test_runtime_persists_without_formal_event_or_extra_detection(tmp_path):
    detector = Detector([[HIT], [HIT]])
    camera = CameraDetection({"id": "cam", "zones": [ZONE]}, detector)
    runtime = ConvergenceRuntime([{"id": "cam", "source": "synthetic"}],
                                 event_db=str(tmp_path / "runtime.db"),
                                 adapter_factory=lambda _: None)
    adapter = SimpleNamespace(run_id="run")
    runtime._detection_queues["cam"] = {
        "queue": queue.Queue(), "detection": camera, "adapter": adapter}
    try:
        runtime._detect("cam", adapter, camera, object(), 1000, [])
        assert runtime.store.list_candidate_hints() == []
        runtime._presence_tick("cam", 1004)
        assert runtime.store.list_candidate_hints() == []
        runtime._presence_tick("cam", 1005)
        runtime._presence_tick("cam", 1010)
        assert detector.calls == 1
        assert len(runtime.store.list_candidate_hints()) == 1
        assert runtime.store.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert runtime.store.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0
        runtime._detect("cam", adapter, camera, object(), 1011, [])
        assert runtime.store.list_candidate_hints()[0]["status"] == "confirmed_followup"
        assert detector.calls == 2
    finally:
        runtime.store.close()


def test_v11_database_adds_candidate_table_without_losing_events(tmp_path):
    path = tmp_path / "migration.db"
    store = EventStore(path)
    store.open_event("real", "cam", "run", "obs", 1000)
    store.close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE candidate_hints")
    conn.execute("PRAGMA user_version=11")
    conn.close()
    migrated = EventStore(path)
    try:
        assert migrated.conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert migrated.get_event("real") is not None
        assert migrated.list_candidate_hints() == []
        assert list(tmp_path.glob("migration.db.bak-v11-*"))
    finally:
        migrated.close()
