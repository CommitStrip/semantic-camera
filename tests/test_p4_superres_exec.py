"""非生成式放大：只插值，不造细节；清晰度可测量但不冒充新增信息。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.p4_superres import evaluate, sharpness, upscale_non_generative


def _sharp(size=(120, 120)):
    img = np.zeros((size[1], size[0], 3), np.uint8)
    img[::2, ::2] = 255
    img[1::2, 1::2] = 255
    return img


def test_upscale_doubles_dimensions():
    upscaled, info = upscale_non_generative(_sharp(), factor=2.0)
    assert upscaled is not None
    assert upscaled.shape[:2] == (240, 240)
    assert info["generative"] is False
    assert info["factor"] == 2.0


def test_upscale_rejects_missing():
    upscaled, reason = upscale_non_generative(None)
    assert upscaled is None and reason == "crop_missing"


def test_upscale_rejects_invalid_factor():
    upscaled, reason = upscale_non_generative(_sharp(), factor=1.0)
    assert upscaled is None and reason == "factor_invalid"


def test_upscale_is_deterministic():
    first, _ = upscale_non_generative(_sharp())
    second, _ = upscale_non_generative(_sharp())
    assert np.array_equal(first, second)


def test_upscale_does_not_invent_structures():
    """插值放大不会凭空增加边缘数量级：像素值范围仍受原图约束。"""
    source = _sharp()
    upscaled, _info = upscale_non_generative(source)
    # uint8 直接相减会下溢（0-1 回绕成 255），必须先转 int。
    assert int(upscaled.min()) >= int(source.min()) - 1
    assert int(upscaled.max()) <= int(source.max()) + 1


def test_upscaled_sharpness_is_measured_not_asserted_improved():
    """放大后清晰度可测量；本测试不宣称“变清晰”，只验证可测。"""
    source = _sharp()
    upscaled, _info = upscale_non_generative(source)
    before = sharpness(source)
    after = sharpness(upscaled)
    assert before is not None and after is not None
    assert isinstance(before, float) and isinstance(after, float)


def test_blurred_upscale_still_flagged_blurry():
    """模糊图放大后仍应被判为模糊——插值不解决失焦。"""
    import cv2
    blurred = cv2.GaussianBlur(_sharp((200, 200)), (31, 31), 0)
    upscaled, _info = upscale_non_generative(blurred)
    decision = evaluate(upscaled, frame_area_px=400 * 400 * 4)
    assert decision["should_upscale"] is True
    assert decision["reason"] == "blurry_needs_upscale"
