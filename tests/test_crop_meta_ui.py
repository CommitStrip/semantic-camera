"""裁图列表必须带出增强标记与判断理由（后端详情投影）。

旧单文件页面的裁图面板已退场，页面断言随之删除；``/api/ui/events/<id>``
投影目前不包含 ``is_enhanced``/``meta``，因此增强标记与判断理由仍由
``convergence_event_detail`` 的 ``crop_evidence[].meta`` 保证，下面直接断言
该后端契约。
"""

from __future__ import annotations

import json

import cv2
import numpy as np

from scam.convergence_evidence import save_crop_image
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchState


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _state(tmp_path, db):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    return state


def test_crop_list_works_without_meta_table(tmp_path):
    """未写过元信息时 evidence_meta 不存在，列表仍须正常。"""
    db = tmp_path / "e.db"
    event = _event(db)
    evidence_id, error = save_crop_image(
        str(db), "cam1", event, np.full((60, 80, 3), 128, np.uint8),
        crop_id="c0", observed_at=1000.0)
    assert error is None
    rows = _state(tmp_path, db).convergence_event_detail(event)["crop_evidence"]
    assert [row["evidence_id"] for row in rows] == [evidence_id]
    assert rows[0]["meta"] is None
    assert rows[0]["is_enhanced"] is False


def test_enhanced_crop_flagged(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    save_crop_image(str(db), "cam1", event,
                    np.full((60, 80, 3), 128, np.uint8), crop_id="c0",
                    payload={"upscale_decision": {"should_upscale": False,
                                                  "reason": "already_sharp"}},
                    observed_at=1000.0)
    save_crop_image(str(db), "cam1", event,
                    np.full((120, 160, 3), 128, np.uint8),
                    crop_id="c0-enhanced2x",
                    payload={"derived_from": "crop:x",
                             "recovers_detail": False},
                    observed_at=1000.0)
    rows = _state(tmp_path, db).convergence_event_detail(event)["crop_evidence"]
    enhanced = [row for row in rows if row["is_enhanced"]]
    original = [row for row in rows if not row["is_enhanced"]]
    assert len(enhanced) == 1 and len(original) == 1
    assert enhanced[0]["meta"]["recovers_detail"] is False


def test_meta_reason_exposed_for_frontend(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    save_crop_image(str(db), "cam1", event,
                    np.full((60, 80, 3), 128, np.uint8), crop_id="c0",
                    payload={"upscale_decision": {
                        "should_upscale": True, "reason": "blurry_needs_upscale",
                        "sharpness": 2.0}}, observed_at=1000.0)
    row = _state(tmp_path, db).convergence_event_detail(
        event)["crop_evidence"][0]
    decision = row["meta"]["upscale_decision"]
    assert decision["reason"] == "blurry_needs_upscale"
    assert decision["sharpness"] == 2.0

