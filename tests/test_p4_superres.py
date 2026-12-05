"""超分门控：只判断不生成，判据不足即拒绝。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.p4_superres import (EXPOSURE_HIGH, MIN_PIXELS, MIN_SHARPNESS,
                              evaluate, sharpness)


def _sharp(size=(200, 200)):
    """高对比棋盘格：拉普拉斯方差高。"""
    img = np.zeros((size[1], size[0], 3), np.uint8)
    img[::2, ::2] = 255
    img[1::2, 1::2] = 255
    return img


def _blurred(size=(200, 200)):
    import cv2
    return cv2.GaussianBlur(_sharp(size), (31, 31), 0)


def test_missing_crop_rejected():
    decision = evaluate(None)
    assert decision["should_upscale"] is False
    assert decision["reason"] == "crop_missing"


def test_tiny_region_rejected():
    decision = evaluate(np.zeros((40, 40, 3), np.uint8))
    assert decision["should_upscale"] is False
    assert decision["reason"] == "too_few_pixels"
    assert decision["pixels"] < MIN_PIXELS


def test_black_region_rejected_as_exposure():
    decision = evaluate(np.zeros((200, 200, 3), np.uint8))
    assert decision["reason"] == "exposure_extreme"


def test_white_region_rejected_as_exposure():
    decision = evaluate(np.full((200, 200, 3), 255, np.uint8))
    assert decision["reason"] == "exposure_extreme"
    assert decision["mean"] >= EXPOSURE_HIGH


def test_small_area_ratio_rejected():
    # 200x200=40000 像素，帧 40M 像素 → 占比 0.001，明显低于阈值。
    decision = evaluate(_sharp(), frame_area_px=40_000_000)
    assert decision["reason"] == "region_too_small"


def test_sharp_region_needs_no_upscale():
    decision = evaluate(_sharp(), frame_area_px=200 * 200 * 4)
    assert decision["should_upscale"] is False
    assert decision["reason"] == "already_sharp"
    assert decision["sharpness"] >= MIN_SHARPNESS


def test_blurry_region_requests_upscale():
    decision = evaluate(_blurred(), frame_area_px=200 * 200 * 4)
    assert decision["should_upscale"] is True
    assert decision["reason"] == "blurry_needs_upscale"
    assert decision["sharpness"] < MIN_SHARPNESS


def test_sharpness_none_for_missing():
    assert sharpness(None) is None


def test_evaluate_never_raises_on_bad_input():
    decision = evaluate(object())
    assert decision["should_upscale"] is False
    assert decision["reason"].startswith("evaluate_error") or \
        decision["reason"] == "crop_invalid"
