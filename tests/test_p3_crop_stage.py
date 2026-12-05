"""拆图接入：无框/无候选不伪造，证据真实登记。"""

from __future__ import annotations

import json

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_crop_stage import boxes_from_observations, crop_stage
from scam.win11_l2_contract import L2Budget, RelationCandidate, Uncertainty


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _candidate():
    return RelationCandidate("p1", "c1", "holding", "spatial", 0.8, "v1",
                             Uncertainty())


def _observation(object_ref, bbox):
    return {"object_ref": object_ref,
            "payload": json.dumps({"cls": "person", "bbox": bbox})}


def test_boxes_extracted_from_observations():
    boxes = boxes_from_observations([
        _observation("cam1:run1:t1", [0.1, 0.1, 0.2, 0.3]),
        _observation("cam1:run1:t2", [0.5, 0.5, 0.2, 0.2]),
        {"object_ref": None, "payload": "{}"},
        {"object_ref": "x", "payload": "not-json"},
        _observation("bad", [0.1, 0.2]),
    ])
    # 同时登记 object_ref 与「类别名 / 类别名#序号」两套键：
    # L2 三元组可能用 box_labels 作标识，只有 object_ref 会全部落空。
    assert {"cam1:run1:t1", "cam1:run1:t2"} <= set(boxes)
    assert "person" in boxes
    assert "person#0" in boxes and "person#1" in boxes


def test_no_boxes_reports_reason_without_cropping(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        summary = crop_stage(
            store=store, event_id=event, camera_id="cam1",
            frame_bgr=np.zeros((360, 640, 3), np.uint8),
            identity={"t_capture_ms": 1000000.0},
            candidates=[_candidate()], observations=[],
            budget=L2Budget(max_crops_total=3))
    assert summary["error"] == "no_object_boxes"
    assert summary["recorded"] == []


def test_no_candidates_is_noop(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        summary = crop_stage(
            store=store, event_id=event, camera_id="cam1",
            frame_bgr=np.zeros((360, 640, 3), np.uint8),
            identity={"t_capture_ms": 1000000.0},
            candidates=[], observations=[], budget=L2Budget())
    assert summary["requests"] == 0 and summary["recorded"] == []


def test_crops_recorded_when_candidate_and_boxes_present(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    observations = [
        _observation("p1", [0.10, 0.10, 0.20, 0.30]),
        _observation("c1", [0.45, 0.45, 0.20, 0.20]),
    ]
    identity = {"camera_id": "cam1", "run_id": "run1",
                "config_version": "cfg", "frame_id": "f1",
                "t_capture_ms": 1000000.0, "timestamp_kind": "host_receive"}
    frame = np.full((360, 640, 3), 120, np.uint8)
    with EventStore(db) as store:
        summary = crop_stage(
            store=store, event_id=event, camera_id="cam1",
            frame_bgr=frame, identity=identity,
            candidates=[_candidate()], observations=observations,
            budget=L2Budget(max_crops_total=3))
    assert summary["requests"] == 1
    assert summary["recorded"], summary
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT kind, sha256 FROM evidence WHERE kind='crop'").fetchall()
        assert rows and all(row["sha256"] for row in rows)


def test_stage_never_raises_on_bad_identity(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    observations = [
        _observation("p1", [0.10, 0.10, 0.20, 0.30]),
        _observation("c1", [0.45, 0.45, 0.20, 0.20]),
    ]
    with EventStore(db) as store:
        summary = crop_stage(
            store=store, event_id=event, camera_id="cam1",
            frame_bgr=np.zeros((360, 640, 3), np.uint8),
            identity={"t_capture_ms": 1000000.0},
            candidates=[_candidate()], observations=observations,
            budget=L2Budget())
    # 现在错误分类更精确：身份不合法在 make_crops 阶段被捕获。
    assert summary["error"] == "make_crops_failed"
    assert "ValueError" in (summary.get("error_detail") or "")
    assert summary["recorded"] == []
