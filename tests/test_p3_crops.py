"""P3 拆图：纯几何可验证，裁图登记为证据。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_crops import build_requests, make_crops, record_crop_evidence
from scam.win11_l2_contract import L2Budget, RelationCandidate, Uncertainty


def _candidate(subject, obj, relation="holding", graph="spatial"):
    return RelationCandidate(subject=subject, obj=obj, relation=relation,
                             graph=graph, score_raw=0.8,
                             vocabulary_id="v1", uncertainty=Uncertainty())


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_requests_built_for_valid_boxes():
    boxes = {"p1": [0.1, 0.1, 0.2, 0.3], "c1": [0.5, 0.5, 0.2, 0.2]}
    requests, skipped = build_requests([_candidate("p1", "c1")], boxes)
    assert len(requests) == 1 and skipped == []


def test_invalid_box_skipped_with_reason():
    boxes = {"p1": [0.1, 0.1, 0.2, 0.3], "c1": [9.0, 9.0, 0.2, 0.2]}
    requests, skipped = build_requests([_candidate("p1", "c1")], boxes)
    assert requests == []
    assert "object_box_invalid" in skipped[0]["reason"]


def test_missing_ref_skipped():
    requests, skipped = build_requests([_candidate("", "c1")], {})
    assert requests == []
    assert skipped[0]["reason"] == "candidate_ref_missing"


def test_crops_produced_and_budget_respected(tmp_path):
    frame = np.zeros((360, 640, 3), np.uint8)
    boxes = {"p1": [0.10, 0.10, 0.20, 0.30],
             "c1": [0.45, 0.45, 0.20, 0.20]}
    requests, _ = build_requests([_candidate("p1", "c1")], boxes)
    identity = {"camera_id": "cam1", "run_id": "run1",
                "config_version": "cfg", "frame_id": "f1",
                "t_capture_ms": 1000000.0, "timestamp_kind": "host_receive"}
    budget = L2Budget(max_crops_total=3)
    records, images, dropped, notes = make_crops(
        frame, identity, requests, budget, max_records=1)
    assert len(records) <= 1
    assert len(images) == len(records)
    # 契约返回：records/images/notes 为 tuple，dropped 为计数（int）。
    assert isinstance(dropped, int) and dropped >= 0
    assert isinstance(notes, tuple)


def test_crop_evidence_recorded_and_readable(tmp_path, monkeypatch):
    import scam.convergence_evidence as evidence_module
    monkeypatch.setattr(
        "scam.p3_crops.save_crop_image",
        evidence_module.save_crop_image,
        raising=False)
    db = tmp_path / "e.db"
    event = _event(db)
    frame = np.full((360, 640, 3), 128, np.uint8)
    boxes = {"p1": [0.10, 0.10, 0.20, 0.30],
             "c1": [0.45, 0.45, 0.20, 0.20]}
    requests, _ = build_requests([_candidate("p1", "c1")], boxes)
    identity = {"camera_id": "cam1", "run_id": "run1",
                "config_version": "cfg", "frame_id": "f1",
                "t_capture_ms": 1000000.0, "timestamp_kind": "host_receive"}
    records, images, _dropped, _notes = make_crops(
        frame, identity, requests, L2Budget(max_crops_total=3))
    assert records, "应至少产生一张裁图"
    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, records, images, observed_at=1000.0)
    assert failed == []
    assert recorded
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT kind, path, sha256 FROM evidence WHERE kind='crop'"
        ).fetchall()
        assert rows, "裁图必须登记为 crop 证据"
        for row in rows:
            assert row["sha256"]
            assert row["path"].startswith("evidence/")


def test_crop_evidence_missing_image_returns_failure(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)

    class Record:
        crop_id = "c1"
        participants = ()
        reason_candidates = ()

    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, [Record()], [None], observed_at=1000.0)
    assert recorded == []
    assert failed and failed[0]["error"] == "crop_missing"
