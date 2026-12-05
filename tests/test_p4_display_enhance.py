"""显示增强型放大：清晰度上升但结构不变，不得称为超分。"""

from __future__ import annotations

import cv2
import numpy as np

from scam.p4_superres import sharpness, upscale_sharpened


def _textured(size=(180, 256)):
    height, width = size
    image = np.zeros((height, width, 3), np.uint8)
    image[::3, ::3] = 255
    image[1::3, 1::3] = 180
    image[:, :, 2] = np.linspace(0, 120, width).astype(np.uint8)[None, :]
    return image


def _ssim_gray(a, b):
    a = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float64)
    b = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float64)
    mu_a, mu_b = a.mean(), b.mean()
    va, vb = a.var(), b.var()
    cov = ((a - mu_a) * (b - mu_b)).mean()
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    return ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / (
        (mu_a ** 2 + mu_b ** 2 + c1) * (va + vb + c2))


def test_sharpening_raises_sharpness():
    source = _textured()
    plain, _ = upscale_sharpened(source, factor=2.0, amount=0.0)
    sharp, _ = upscale_sharpened(source, factor=2.0, amount=1.0)
    assert sharpness(sharp) > sharpness(plain)


def test_info_declares_no_detail_recovery():
    """必须显式声明不恢复细节，防止被当成超分。"""
    _image, info = upscale_sharpened(_textured(), amount=1.0)
    assert info["generative"] is False
    assert info["recovers_detail"] is False
    assert info["purpose"] == "display_enhancement"


def _natural(size=(180, 256)):
    """接近真实照片的平滑纹理：避免极端棋盘格造成的往返损耗。"""
    height, width = size
    image = np.zeros((height, width, 3), np.uint8)
    for y in range(height):
        for x in range(0, width, 1):
            image[y, x] = ((x * 2 + y) % 160 + 60, (y * 3) % 140 + 50,
                           (x + y * 2) % 150 + 40)
    return image


def test_roundtrip_structure_unchanged():
    """锐化后降回原尺寸，结构应与原图几乎一致（只强化边缘）。

    用接近真实照片的平滑纹理：极端棋盘格属高频极限，
    往返损耗来自降采样本身而非锐化。
    """
    source = _natural()
    for amount in (1.0, 2.0, 3.0):
        upscaled, _info = upscale_sharpened(source, factor=2.0, amount=amount)
        back = cv2.resize(upscaled, (source.shape[1], source.shape[0]),
                          interpolation=cv2.INTER_AREA)
        assert _ssim_gray(back, source) > 0.95, amount


def test_flat_region_noise_not_amplified():
    """平坦区不应被放大噪点：标准差变化必须很小。"""
    source = np.full((180, 256, 3), 120, np.uint8)
    source[80:100, 100:140] = 200        # 一处边缘
    upscaled, _info = upscale_sharpened(source, factor=2.0, amount=2.0)
    flat = upscaled[20:100, 20:100]
    assert float(flat.std()) < 8.0


def test_rejects_missing_and_invalid():
    assert upscale_sharpened(None) == (None, "crop_missing")
    assert upscale_sharpened(_textured(), factor=1.0) == (None, "factor_invalid")
    assert upscale_sharpened(_textured(), amount=-1) == (None, "amount_invalid")


def test_zero_amount_equals_plain_upscale():
    source = _textured()
    plain, info = upscale_sharpened(source, factor=2.0, amount=0.0)
    assert info["unsharp_amount"] == 0.0
    assert plain.shape[:2] == (source.shape[0] * 2, source.shape[1] * 2)
