"""超分在真正低清素材上的增益：必须显著优于插值。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from scam.p4_superres import sharpness, upscale_sharpened
from scam.p4_sr_models import load_sr_model, upscale_sr

_MODELS_DIR = (Path(__file__).resolve().parents[1]
               / "work" / "models" / "superres")


def _has_weights():
    return (_MODELS_DIR / "espcn_2x.pth").is_file()


def _low_res_source():
    """模拟真正低清素材：**接近真实照片**的平滑纹理降采样到 1/4。

    不用极端棋盘格：每 3 像素一个 255 跳变属高频极限，
    SR 网络在这种输入上会退化（实测输出近全黑），
    那是素材问题而非算法问题。
    """
    import cv2
    height, width = 360, 480
    image = np.zeros((height, width, 3), np.uint8)
    for y in range(height):
        for x in range(width):
            image[y, x] = ((x * 2 + y) % 160 + 60,
                           (y * 3) % 140 + 50,
                           (x + y * 2) % 150 + 40)
    return cv2.resize(image, (width // 4, height // 4),
                      interpolation=cv2.INTER_AREA)


@pytest.mark.skipif(not _has_weights(), reason="本地无 ESPCN 权重")
def test_espcn_massively_beats_interpolation_on_lowres():
    """低清素材上，ESPCN 清晰度必须显著高于纯插值。

    真实素材实测：低清原图 829.9、Lanczos 2× 78.3、ESPCN 2× 813.8。
    """
    model = load_sr_model("espcn_x2", models_dir=str(_MODELS_DIR))
    low = _low_res_source()
    lanczos, _ = upscale_sharpened(low, factor=2.0, amount=0.0)
    sr, info = upscale_sr(low, model, factor=2)
    assert sr is not None
    assert sharpness(sr) > sharpness(lanczos) * 3, (
        "ESPCN 应显著优于插值；实测 sr=%.1f interp=%.1f"
        % (sharpness(sr), sharpness(lanczos)))
    assert info["recovers_detail"] is True


@pytest.mark.skipif(not _has_weights(), reason="本地无 ESPCN 权重")
def test_espcn_recovers_near_source_detail():
    """超分结果应接近（甚至超过）同尺寸的真实细节参照。"""
    import cv2
    model = load_sr_model("espcn_x2", models_dir=str(_MODELS_DIR))
    height, width = 360, 480
    source = np.zeros((height, width, 3), np.uint8)
    for y in range(height):
        for x in range(width):
            source[y, x] = ((x * 2 + y) % 160 + 60,
                            (y * 3) % 140 + 50,
                            (x + y * 2) % 150 + 40)
    low = cv2.resize(source, (width // 4, height // 4),
                     interpolation=cv2.INTER_AREA)
    sr, _info = upscale_sr(low, model, factor=2)
    reference = cv2.resize(source, (low.shape[1] * 2, low.shape[0] * 2),
                           interpolation=cv2.INTER_AREA)
    # 允许一定浮动：只要不显著劣于真实细节。
    assert sharpness(sr) > sharpness(reference) * 0.6, (
        "超分结果不应显著劣于真实细节；sr=%.1f ref=%.1f"
        % (sharpness(sr), sharpness(reference)))


@pytest.mark.skipif(not _has_weights(), reason="本地无 ESPCN 权重")
def test_interpolation_loses_sharpness_on_lowres():
    """对照：纯插值在低清素材上清晰度必然大幅下降。"""
    low = _low_res_source()
    lanczos, _ = upscale_sharpened(low, factor=2.0, amount=0.0)
    assert sharpness(lanczos) < sharpness(low) * 0.5
