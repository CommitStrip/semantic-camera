"""RTMDet 适配器：返回契约必须与检测链一致，否则接进管线就会错位。"""

from __future__ import annotations

import types

import numpy as np
import pytest

from scam.detector_factory import _is_rtmdet_output


class _Tensor:
    def __init__(self, shape, type_="tensor(float)"):
        self.shape = shape
        self.type = type_


def test_detects_mmdeploy_style_outputs():
    outputs = [_Tensor([1, "num_dets", 5]), _Tensor([1, "num_dets"],
                                                    "tensor(int64)")]
    assert _is_rtmdet_output(outputs) is True


def test_rejects_single_output():
    assert _is_rtmdet_output([_Tensor([1, 84, 8400])]) is False


def test_rejects_float_labels():
    outputs = [_Tensor([1, 100, 5]), _Tensor([1, 100], "tensor(float)")]
    assert _is_rtmdet_output(outputs) is False


def test_rejects_wrong_box_width():
    outputs = [_Tensor([1, 100, 84]), _Tensor([1, 100], "tensor(int64)")]
    assert _is_rtmdet_output(outputs) is False


def test_matches_real_model_if_available():
    import os
    path = "work/detector-eval/rtmdet-n-person.onnx"
    if not os.path.isfile(path):
        pytest.skip("评估用模型不在本机")
    from scam.detector_factory import detect_model_kind
    assert detect_model_kind(path) == "rtmdet"


def test_default_model_is_recognised():
    """仓库配置里的默认检测模型必须能被工厂认出来。"""
    import os
    path = "models/rtmdet-n-person.onnx"
    if not os.path.isfile(path):
        pytest.skip("默认检测模型不在本机：先跑 scripts/fetch_models.py")
    from scam.detector_factory import detect_model_kind
    assert detect_model_kind(path) == "rtmdet"


# -- 适配器数学 -------------------------------------------------------
class _FakeSession:
    def __init__(self, dets, labels=None):
        self._dets = dets
        self._labels = labels
        self.inputs = [types.SimpleNamespace(name="input", shape=[1, 3, 320, 320])]

    def get_inputs(self):
        return self.inputs

    def run(self, _names, _feed):
        outputs = [self._dets]
        if self._labels is not None:
            outputs.append(self._labels)
        return outputs


def _build(dets, labels=None, conf=0.4, classes=("person",)):
    from scam.detector_base import label_indices_for
    from scam.rtmdet_detector import RTMDet

    detector = object.__new__(RTMDet)
    detector.classes = list(classes)
    detector.conf = conf
    detector.input_size = 320
    detector.input_name = "input"
    detector.keep_indices = label_indices_for(list(classes))
    detector.sess = _FakeSession(dets, labels)
    return detector


def test_bbox_is_normalised_and_inverted():
    import cv2
    frame = np.zeros((240, 320, 3), np.uint8)   # 宽 320 高 240 -> scale=1，上下各留 40px
    dets = np.array([[[10.0, 50.0, 110.0, 150.0, 0.9]]], np.float32)
    labels = np.array([[0]], np.int64)
    detector = _build(dets, labels)
    results = detector.detect(frame)
    assert len(results) == 1
    box = results[0]["bbox"]
    assert results[0]["cls"] == "person"
    assert box[0] == pytest.approx(10 / 320, abs=1e-6)
    assert box[1] == pytest.approx((50 - 40) / 240, abs=1e-6)
    assert box[2] == pytest.approx(100 / 320, abs=1e-6)
    assert box[3] == pytest.approx(100 / 240, abs=1e-6)


def test_low_confidence_is_dropped():
    frame = np.zeros((240, 320, 3), np.uint8)
    dets = np.array([[[10.0, 50.0, 110.0, 150.0, 0.2]]], np.float32)
    assert _build(dets, np.array([[0]], np.int64)).detect(frame) == []


def test_non_person_label_is_dropped():
    frame = np.zeros((240, 320, 3), np.uint8)
    dets = np.array([[[10.0, 50.0, 110.0, 150.0, 0.9]]], np.float32)
    assert _build(dets, np.array([[3]], np.int64)).detect(frame) == []


def test_degenerate_box_after_clipping_is_dropped():
    frame = np.zeros((240, 320, 3), np.uint8)
    # 完全落在填充区（y<40），裁剪后高度为 0，必须丢弃而不是给出负尺寸。
    dets = np.array([[[10.0, 5.0, 110.0, 30.0, 0.9]]], np.float32)
    assert _build(dets, np.array([[0]], np.int64)).detect(frame) == []
