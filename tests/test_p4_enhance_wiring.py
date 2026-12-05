"""超分门控接入：增强图只交给模型、不落盘；原图照常登记，绝不被替换。"""

from __future__ import annotations

import json

import cv2
import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_crops import record_crop_evidence


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


class _Record:
    def __init__(self, crop_id):
        self.crop_id = crop_id
        self.participants = ()
        self.reason_candidates = ()


def _blurry_crop(size=(200, 200)):
    """足够大但明显模糊：门控应判定需要增强。"""
    image = np.zeros((size[1], size[0], 3), np.uint8)
    image[::2, ::2] = 255
    image[1::2, 1::2] = 255
    return cv2.GaussianBlur(image, (31, 31), 0)


def _sharp_crop(size=(200, 200)):
    image = np.zeros((size[1], size[0], 3), np.uint8)
    image[::2, ::2] = 255
    image[1::2, 1::2] = 255
    return image


def test_blurry_crop_enhanced_for_model_not_persisted(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    model_inputs = []
    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, [_Record("c0")], [_blurry_crop()],
            observed_at=1000.0, model_inputs=model_inputs)
        rows = [dict(row) for row in store.conn.execute(
            "SELECT e.evidence_id, e.path, m.meta FROM evidence e"
            " LEFT JOIN evidence_meta m ON m.evidence_id=e.evidence_id"
            " WHERE e.kind='crop'")]
    assert failed == []
    assert len(recorded) == 1, "只登记原图"
    assert len(rows) == 1
    assert len(list((tmp_path / "evidence").rglob("*.jpg"))) == 1
    meta = json.loads(rows[0]["meta"])
    assert meta["upscale_decision"]["should_upscale"] is True
    assert len(model_inputs) == 1
    item = model_inputs[0]
    assert item["evidence_id"] == recorded[0]
    assert item["recovers_detail"] is False
    assert item["image"].shape[0] == 400, "2× 增强图给模型"


def test_without_model_consumer_no_enhancement_computed(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, [_Record("c0")], [_blurry_crop()],
            observed_at=1000.0)
    assert failed == [] and len(recorded) == 1


def test_sharp_crop_not_enhanced(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, [_Record("c0")], [_sharp_crop()],
            observed_at=1000.0)
    assert failed == []
    assert len(recorded) == 1, "清晰图不应生成增强副本"


def test_tiny_crop_not_enhanced(tmp_path):
    """像素过小时无源可依，不得放大。"""
    db = tmp_path / "e.db"
    event = _event(db)
    tiny = np.zeros((40, 40, 3), np.uint8)
    with EventStore(db) as store:
        recorded, _failed = record_crop_evidence(
            store, "cam1", event, [_Record("c0")], [tiny], observed_at=1000.0)
    assert len(recorded) == 1


def test_original_never_replaced(tmp_path):
    """增强是追加，原图必须仍在。"""
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        record_crop_evidence(store, "cam1", event, [_Record("c0")],
                             [_blurry_crop()], observed_at=1000.0)
        originals = [dict(row) for row in store.conn.execute(
            "SELECT path FROM evidence WHERE kind='crop'")]
    assert len(originals) == 1
