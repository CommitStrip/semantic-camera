"""L1 对象框必须进入理解上下文，否则 L2 与拆图永不触发。"""

from __future__ import annotations

import json

import numpy as np

from scam.understanding_worker import _boxes_from_observations


def _frame(width=640, height=360):
    return np.zeros((height, width, 3), np.uint8)


def _obs(bbox, cls="person", conf=0.8):
    return {"payload": json.dumps({"bbox": bbox, "cls": cls, "conf": conf})}


def test_normalized_bbox_converted_to_pixels():
    boxes, labels, confidences = _boxes_from_observations(
        [_obs([0.5, 0.5, 0.25, 0.25])], _frame())
    assert boxes == [[320.0, 180.0, 480.0, 270.0]]
    assert labels == ["person"]
    assert confidences == [0.8]


def test_multiple_observations_all_converted():
    boxes, labels, _conf = _boxes_from_observations(
        [_obs([0.1, 0.1, 0.2, 0.2]), _obs([0.6, 0.6, 0.2, 0.2], cls="bottle")],
        _frame())
    assert len(boxes) == 2
    assert labels == ["person", "bottle"]


def test_no_frame_returns_empty():
    """没有帧就无法把归一化框转成像素，必须返回空而不是猜。"""
    boxes, labels, confidences = _boxes_from_observations(
        [_obs([0.1, 0.1, 0.2, 0.2])], None)
    assert boxes == [] and labels == [] and confidences == []


def test_invalid_bbox_skipped():
    boxes, _labels, _conf = _boxes_from_observations(
        [{"payload": json.dumps({"bbox": [0.1, 0.2]})},
         {"payload": "not-json"},
         {"payload": json.dumps({"bbox": [0.1, 0.1, 0.2, 0.2]})}],
        _frame())
    assert len(boxes) == 1


def test_missing_confidence_defaults_zero():
    boxes, _labels, confidences = _boxes_from_observations(
        [{"payload": json.dumps({"bbox": [0.1, 0.1, 0.2, 0.2]})}], _frame())
    assert len(boxes) == 1
    assert confidences == [0.0]


def test_payload_dict_accepted():
    """观察可能已是 dict（不是 JSON 字符串）。"""
    boxes, labels, _conf = _boxes_from_observations(
        [{"payload": {"bbox": [0.2, 0.2, 0.1, 0.1], "cls": "car"}}],
        _frame())
    assert labels == ["car"]


def test_empty_observations():
    assert _boxes_from_observations([], _frame()) == ([], [], [])
