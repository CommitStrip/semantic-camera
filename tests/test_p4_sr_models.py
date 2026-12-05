"""真实超分：ESPCN 启用、FSRCNN 明确不启用。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from scam.p4_sr_models import (MODELS, UNAVAILABLE_MODELS, SRUnavailable,
                               load_sr_model, upscale_sr)

_MODELS_DIR = (Path(__file__).resolve().parents[1]
               / "work" / "models" / "superres")


def _has_weights():
    return (_MODELS_DIR / "espcn_2x.pth").is_file()


def _frame():
    return np.full((90, 120, 3), 120, np.uint8)


def test_espcn_registered():
    assert "espcn_x2" in MODELS


def test_fsrcnn_marked_unavailable():
    """FSRCNN 权重结构与实现不匹配，必须显式标为不可用。"""
    assert "fsrcnn_x2" not in MODELS
    assert UNAVAILABLE_MODELS.get("fsrcnn_x2") == "weights_structure_mismatch"


def test_unknown_model_rejected():
    with pytest.raises(SRUnavailable, match="unknown_model"):
        load_sr_model("nope", models_dir=str(_MODELS_DIR))


def test_missing_weights_rejected(tmp_path):
    with pytest.raises(SRUnavailable, match="weights_missing"):
        load_sr_model("espcn_x2", models_dir=str(tmp_path))


def test_upscale_rejects_missing_inputs():
    assert upscale_sr(None, object()) == (None, "frame_missing")
    assert upscale_sr(_frame(), None) == (None, "model_missing")


def test_upscale_rejects_invalid_frame():
    bad = np.full((10, 10), 120, np.uint8)
    assert upscale_sr(bad, object())[1] == "frame_invalid"


@pytest.mark.skipif(not _has_weights(), reason="本地无 ESPCN 权重")
def test_espcn_really_reconstructs_detail():
    """真实权重：ESPCN 输出必须标 recovers_detail 且尺寸翻倍。"""
    model = load_sr_model("espcn_x2", models_dir=str(_MODELS_DIR))
    frame = _frame()
    image, info = upscale_sr(frame, model, factor=2)
    assert image is not None
    assert image.shape[0] == frame.shape[0] * 2
    assert image.shape[1] == frame.shape[1] * 2
    assert info["generative"] is False
    assert info["recovers_detail"] is True
    assert info["method"] == "conv_sr"


@pytest.mark.skipif(not _has_weights(), reason="本地无 ESPCN 权重")
def test_espcn_beats_interpolation_on_texture():
    """真实权重：在带纹理输入上，ESPCN 清晰度应高于纯插值。"""
    import cv2

    from scam.p4_superres import sharpness, upscale_sharpened
    model = load_sr_model("espcn_x2", models_dir=str(_MODELS_DIR))
    frame = np.zeros((90, 120, 3), np.uint8)
    frame[::3, ::3] = 255
    frame[1::3, 1::3] = 180
    plain, _ = upscale_sharpened(frame, factor=2.0, amount=0.0)
    sr, _info = upscale_sr(frame, model, factor=2)
    assert sharpness(sr) > sharpness(plain)
