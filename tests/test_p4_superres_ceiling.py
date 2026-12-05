"""插值类放大的能力上限：清晰度必然低于原图。

真实素材实测（海康 640×360 裁图 180×256，原图清晰度 579.2）：

| 方法 | 2× 放大后清晰度 |
| --- | --- |
| 最近邻 | 256.0 |
| 线性 | 32.5 |
| 立方 | 57.3 |
| Lanczos4 | 60.6 |

全部远低于原图。本文件锁定这一事实，防止把插值当成“超分”。
"""

from __future__ import annotations

import cv2
import numpy as np

from scam.p4_superres import sharpness, upscale_non_generative


def _textured(size=(180, 256)):
    """带高频纹理的合成图（棋盘 + 渐变），用于比较插值表现。"""
    height, width = size
    image = np.zeros((height, width, 3), np.uint8)
    image[::3, ::3] = 255
    image[1::3, 1::3] = 180
    gradient = np.linspace(0, 120, width).astype(np.uint8)
    image[:, :, 2] = gradient[None, :]
    return image


def test_lanczos_keeps_more_sharpness_than_cubic():
    source = _textured()
    lanczos, _ = upscale_non_generative(source, factor=2.0,
                                        interpolation=cv2.INTER_LANCZOS4)
    cubic, _ = upscale_non_generative(source, factor=2.0,
                                      interpolation=cv2.INTER_CUBIC)
    assert sharpness(lanczos) >= sharpness(cubic)


def test_default_is_lanczos4():
    source = _textured()
    _image, info = upscale_non_generative(source, factor=2.0)
    assert info["interpolation"] == "lanczos4"


def test_all_interpolations_lose_sharpness_vs_source():
    """插值放大后清晰度一律低于原图——这是方法上限，不是实现缺陷。"""
    source = _textured()
    baseline = sharpness(source)
    assert baseline is not None
    for method in (cv2.INTER_NEAREST, cv2.INTER_LINEAR, cv2.INTER_CUBIC,
                   cv2.INTER_LANCZOS4):
        upscaled, info = upscale_non_generative(source, factor=2.0,
                                                interpolation=method)
        assert sharpness(upscaled) < baseline, info["interpolation"]


def test_upscale_reports_generative_false_for_every_method():
    source = _textured()
    for method in (cv2.INTER_NEAREST, cv2.INTER_LINEAR, cv2.INTER_CUBIC,
                   cv2.INTER_LANCZOS4):
        _image, info = upscale_non_generative(source, factor=2.0,
                                              interpolation=method)
        assert info["generative"] is False


def test_roundtrip_downscale_upscale_still_worse_than_original():
    """降采样再放大（真实超分的典型场景）同样恢复不了原图清晰度。"""
    source = _textured((360, 512))
    small = cv2.resize(source, (256, 180), interpolation=cv2.INTER_AREA)
    restored, _info = upscale_non_generative(small, factor=2.0)
    assert sharpness(restored) < sharpness(source)
