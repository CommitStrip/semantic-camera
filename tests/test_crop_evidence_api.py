"""工作台暴露裁图证据：按事件路径过滤，不跨事件串味。"""

from __future__ import annotations

import json

import numpy as np

from scam.convergence_evidence import save_crop_image
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState


def _event(db, run="r1", ts=1000.0):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id=run, kind="motion",
            observed_at=ts, frame_id="f-%s-%s" % (run, ts)))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _crop(db, event, crop_id="crop-0"):
    return save_crop_image(
        str(db), "cam1", event,
        np.full((60, 80, 3), 128, np.uint8),
        crop_id=crop_id, observed_at=1000.0)


def test_crop_evidence_listed_for_its_event(tmp_path):
    db = tmp_path / "e.db"
    first = _event(db, "r1", 1000.0)
    second = _event(db, "r2", 2000.0)
    evidence_id, error = _crop(db, first)
    assert error is None and evidence_id
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(first)
    ids = [row["evidence_id"] for row in detail["crop_evidence"]]
    assert evidence_id in ids
    # 第二个事件不应看到第一个事件的裁图
    other = state.convergence_event_detail(second)
    assert all(row["evidence_id"] != evidence_id
               for row in other["crop_evidence"])


def test_crop_evidence_carries_hash_and_size(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    evidence_id, _error = _crop(db, event)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    row = [r for r in state.convergence_event_detail(event)["crop_evidence"]
           if r["evidence_id"] == evidence_id][0]
    assert len(row["sha256"]) == 64
    assert row["size_bytes"] > 0
    assert row["state"] == "available"


def test_no_crop_evidence_yields_empty_list(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    assert detail["crop_evidence"] == []


def test_crop_evidence_readable_via_evidence_reader(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    evidence_id, _error = _crop(db, event)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    verdict, content = state.read_convergence_evidence(evidence_id)
    assert verdict == "ok"
    assert content and content[:2] == b"\xff\xd8"      # JPEG 魔数
