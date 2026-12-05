"""共用预处理：三个检测器必须走同一套几何，否则改一处漏两处。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.onnx_prep import (IMAGENET_MEAN, IMAGENET_STD, clip_normalise,
                            letterbox_bgr, to_blob, unletterbox)


def test_letterbox_preserves_aspect_and_pads():
    frame = np.zeros((240, 320, 3), np.uint8)
    canvas, scale, left, top = letterbox_bgr(frame, 320)
    assert canvas.shape == (320, 320, 3)
    assert scale == pytest.approx(1.0)      # 320/320
    assert left == 0
    assert top == pytest.approx(40)         # (320-240)//2


def test_letterbox_fills_padding_with_114():
    frame = np.full((240, 320, 3), 7, np.uint8)
    canvas, _scale, _left, top = letterbox_bgr(frame, 320)
    assert int(canvas[0, 0, 0]) == 114      # 补边区域
    assert int(canvas[top + 1, 1, 0]) == 7  # 图像区域


def test_letterbox_scale_for_wide_frame():
    frame = np.zeros((100, 400, 3), np.uint8)
    _canvas, scale, left, _top = letterbox_bgr(frame, 320)
    assert scale == pytest.approx(0.8)      # 320/400
    assert left == 0


def test_to_blob_unit_normalisation():
    canvas = np.full((320, 320, 3), 255, np.uint8)
    blob = to_blob(canvas, rgb=True, normalize="unit")
    assert blob.shape == (1, 3, 320, 320)
    assert float(blob.max()) == pytest.approx(1.0)


def test_to_blob_imagenet_normalisation():
    canvas = np.zeros((320, 320, 3), np.uint8)
    blob = to_blob(canvas, rgb=True, normalize="imagenet")
    assert float(blob[0, 0, 0, 0]) == pytest.approx(float(-IMAGENET_MEAN[0, 0, 0, 0]
                                                          / IMAGENET_STD[0, 0, 0, 0]))


def test_to_blob_rejects_unknown_normalisation():
    with pytest.raises(ValueError):
        to_blob(np.zeros((8, 8, 3), np.uint8), normalize="whatever")


def test_to_blob_swaps_channel_order():
    canvas = np.zeros((320, 320, 3), np.uint8)
    canvas[:, :, 0] = 10     # B
    canvas[:, :, 2] = 200    # R
    blob = to_blob(canvas, rgb=True, normalize="none")
    assert float(blob[0, 0, 0, 0]) == pytest.approx(200)   # R 在前
    blob_bgr = to_blob(canvas, rgb=False, normalize="none")
    assert float(blob_bgr[0, 0, 0, 0]) == pytest.approx(10)


def test_unletterbox_inverts_letterbox():
    box = unletterbox((10, 50, 110, 150), 1.0, 0, 40)
    assert box == pytest.approx((10, 10, 110, 110))


def test_clip_normalise_clips_and_normalises():
    result = clip_normalise((-10, -10, 320, 240), 320, 240)
    assert result == pytest.approx([0.0, 0.0, 1.0, 1.0])


def test_clip_normalise_drops_degenerate():
    assert clip_normalise((10, 10, 10, 50), 320, 240) is None
    assert clip_normalise((10, 300, 100, 400), 320, 240) is None
