"""本地散文环境识别：解析稳健性、双接口兼容、失败不伪造。"""

from __future__ import annotations

import base64

import numpy as np
import pytest

from scam.environment import _validate_profile
from scam.environment_local import (
    FIELDS, PROMPT, LocalProseEnvironment, parse_prose, to_profile)


GOOD = (
    "场景类型：室内环境\n"
    "画面要素：房间内有家具、衣物、电脑设备等\n"
    "照明情况：自然光和人工光源混合\n"
    "风险提示：注意安全，避免跌落\n"
    "建议关注区域：天花板和墙壁")


def test_prompt_does_not_demand_json():
    """提示词绝不能要求严格 JSON——实测该模型会退化成重复或空输出。"""
    assert "不要输出JSON" in PROMPT


def test_parse_good_prose():
    parsed = parse_prose(GOOD)
    assert parsed is not None
    assert all(name in parsed for name in FIELDS)


def test_parse_rejects_missing_field():
    partial = "\n".join(GOOD.splitlines()[:-1])
    assert parse_prose(partial) is None


def test_parse_rejects_empty():
    assert parse_prose("") is None
    assert parse_prose(None) is None


def test_parse_rejects_garbage():
    assert parse_prose("这是一段没有任何字段的普通描述。") is None


def test_duplicate_field_keeps_first():
    text = GOOD + "\n场景类型：重复的第二个值"
    parsed = parse_prose(text)
    assert parsed["场景类型"] == "室内环境"


def test_profile_passes_existing_validation():
    profile = to_profile(parse_prose(GOOD))
    assert profile is not None
    assert _validate_profile(profile) is not None


def test_profile_splits_elements():
    profile = to_profile(parse_prose(GOOD))
    assert len(profile["elements"]) >= 2
    assert all(isinstance(item, str) and item for item in profile["elements"])


def test_toprofile_none_for_bad_prose():
    assert to_profile(None) is None


class _RawModel:
    """裸 provider 接口：understand(prompt, b64_list, context)。"""

    def __init__(self, text):
        self.text = text
        self.calls = []

    def understand(self, prompt, frames, context=None):
        self.calls.append(prompt)
        if self.text is None:
            return None
        return {"text": self.text}


class _FrameModel:
    """L3 后端接口：understand_frames(prompt, bgr_frames, meta)。"""

    def __init__(self, text):
        self.text = text
        self.calls = []
        self.frames = None

    def understand_frames(self, prompt, frames, meta):
        self.calls.append(prompt)
        self.frames = frames
        if self.text is None:
            return None
        return {"text": self.text}


def _b64_frame():
    import cv2
    frame = np.full((48, 64, 3), 90, np.uint8)
    ok, encoded = cv2.imencode(".jpg", frame)
    assert ok
    return base64.b64encode(encoded.tobytes()).decode("ascii")


def test_raw_interface_works():
    model = _RawModel(GOOD)
    result = LocalProseEnvironment(model).understand("x", [_b64_frame()],
                                             context={})
    assert result is not None
    assert _validate_profile(result) is not None


def test_frame_interface_works():
    """收敛链实际注入的是 L3 后端（只有 understand_frames），必须支持。"""
    model = _FrameModel(GOOD)
    result = LocalProseEnvironment(model).understand("x", [_b64_frame()],
                                             context={})
    assert result is not None
    assert _validate_profile(result) is not None
    # 必须真的把帧解码出来传给后端，而不是传 base64 字符串。
    assert model.frames and model.frames[0].shape == (48, 64, 3)


def test_adapter_uses_own_prompt_not_caller_prompt():
    """调用方传入严格 JSON 提示词时，必须改用散文提示词（否则会失败）。"""
    model = _RawModel(GOOD)
    LocalProseEnvironment(model).understand("只输出JSON", [_b64_frame()],
                                         context={})
    assert model.calls == [PROMPT]


def test_adapter_returns_none_when_model_fails():
    model = _RawModel(None)
    assert LocalProseEnvironment(model).understand(
        "x", [_b64_frame()], context={}) is None


def test_adapter_returns_none_without_frames():
    model = _RawModel(GOOD)
    assert LocalProseEnvironment(model).understand("x", [], context={}) is None


def test_adapter_returns_none_for_bad_base64():
    model = _FrameModel(GOOD)
    assert LocalProseEnvironment(model).understand("x", ["not-base64!!"],
                                              context={}) is None


def test_adapter_returns_none_when_model_lacks_both_interfaces():
    class _Nothing:
        pass
    assert LocalProseEnvironment(_Nothing()).understand(
        "x", [_b64_frame()], context={}) is None
