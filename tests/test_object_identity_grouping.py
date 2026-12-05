""""画面里有几个目标"以 object_ref 为准。

架构语义：检测观察逐条带 object_ref（L1 的稳定跟踪身份），同一 ref 在
连续帧重复出现就是同一个人；VUS 运动观察没有身份，只是"这块画面动了"。
真实故障：此前把事件内所有观察的框一律累加，8 帧里的同一个人变成 8 个
目标送进关系推理，只有一个人的画面也输出"两人之间像是…"。
"""

import numpy as np

from scam.understanding_worker import _boxes_from_observations


def _frame(w=1280, h=720):
    return np.zeros((h, w, 3), np.uint8)


def _det(ref, bbox, cls="person", conf=0.9):
    return {"object_ref": ref,
            "payload": {"bbox": list(bbox), "cls": cls, "conf": conf}}


def _motion(boxes, size=(320, 240)):
    return {"payload": {"boxes": boxes, "fast_size": list(size)}}


def test_same_identity_across_frames_counts_once():
    """同一个人在 8 帧里被检出 → 只算 1 个目标。"""
    observations = [_det("cam:run:cam:1000:1",
                         (0.30 + i * 0.002, 0.20, 0.10, 0.40))
                    for i in range(8)]
    boxes, labels, _ = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 1
    assert labels == ["person"]


def test_two_identities_count_twice():
    observations = [
        _det("cam:run:cam:1000:1", (0.10, 0.20, 0.10, 0.40)),
        _det("cam:run:cam:1000:2", (0.60, 0.20, 0.10, 0.40)),
    ]
    boxes, labels, _ = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 2
    assert labels == ["person", "person"]


def test_highest_confidence_represents_identity():
    observations = [
        _det("cam:run:cam:1000:1", (0.30, 0.20, 0.10, 0.40), conf=0.55),
        _det("cam:run:cam:1000:1", (0.302, 0.202, 0.10, 0.40), conf=0.95),
    ]
    boxes, labels, confs = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 1
    assert confs == [0.95]


def test_motion_box_overlapping_detection_does_not_add_a_target():
    """运动框与已识别目标重叠 = 同一个人在动，不能再算一个。"""
    observations = [
        _det("cam:run:cam:1000:1", (0.30, 0.20, 0.10, 0.40)),
        _motion([[100, 60, 40, 100]]),        # 小图坐标，换算后高度重叠
    ]
    boxes, labels, _ = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 1
    assert labels == ["person"]


def test_motion_box_without_detection_counts_as_unknown_target():
    observations = [_motion([[10, 20, 30, 40]])]
    boxes, labels, confs = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 1
    assert labels == ["unknown"]        # 不冒充"人"
    assert confs == [0.0]


def test_no_frame_yields_nothing():
    boxes, labels, confs = _boxes_from_observations(
        [_det("r1", (0.3, 0.2, 0.1, 0.4))], None)
    assert boxes == [] and labels == [] and confs == []


def test_malformed_inputs_are_skipped():
    observations = [
        {"object_ref": "r1", "payload": {"bbox": [1, 2, 3], "cls": "person"}},
        {"object_ref": "r2", "payload": {"bbox": "nope"}},
        _det("r3", (0.30, 0.20, 0.10, 0.40)),
    ]
    boxes, labels, _ = _boxes_from_observations(observations, _frame())
    assert len(boxes) == 1
    assert labels == ["person"]
