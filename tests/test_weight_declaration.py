"""自定义权重能力声明的可扩展性与安全边界。

目标：不要永久只允许两个硬编码文件名；用户可以声明自己的权重。
但"可扩展"不等于放松——未知类别名、未知输出结构仍必须安全拒绝。
"""

from __future__ import annotations

import pytest


def test_custom_weight_declaration_accepted():
    from scam.detector_weights import describe_weight
    profile = describe_weight(classes=["person", "car", "dog"],
                              has_label_output=True, input_size=640)
    assert profile["classes"] == ["person", "car", "dog"]
    assert profile["has_label_output"] is True
    assert profile["custom"] is True


def test_single_class_custom_without_label_channel():
    from scam.detector_weights import describe_weight
    profile = describe_weight(classes=["person"], has_label_output=False)
    assert profile["classes"] == ["person"]


def test_unknown_class_name_rejected():
    from scam.detector_weights import describe_weight
    with pytest.raises(ValueError):
        describe_weight(classes=["person", "not_a_coco_class"],
                        has_label_output=True)


def test_multiclass_without_label_channel_rejected():
    from scam.detector_weights import describe_weight
    with pytest.raises(ValueError):
        describe_weight(classes=["person", "car"], has_label_output=False)


def test_empty_class_list_rejected():
    from scam.detector_weights import describe_weight
    with pytest.raises(ValueError):
        describe_weight(classes=[], has_label_output=True)


def test_unknown_weight_file_still_rejected():
    """可扩展 ≠ 任意文件名都认：没声明过的仍然拒绝。"""
    from scam.detector_weights import resolve_weight_profile
    with pytest.raises(ValueError):
        resolve_weight_profile("some-random.onnx")


def test_bad_input_size_rejected():
    from scam.detector_weights import describe_weight
    for bad in (0, -1, 4096):
        with pytest.raises(ValueError):
            describe_weight(classes=["person"], has_label_output=True,
                            input_size=bad)


def test_default_weight_still_person_only():
    """本轮不换默认权重：生产默认仍是 person-only。"""
    from scam.detector_weights import WEIGHT_PROFILES
    assert WEIGHT_PROFILES["rtmdet-n-person"]["classes"] == ["person"]


def test_frozen_whitelist_does_not_include_coco():
    """COCO 候选权重未进冻结白名单——不擅自打包分发。"""
    import sys
    sys.path.insert(0, ".")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "fetch_models", "scripts/fetch_models.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "rtmdet-n-person" in module.MODELS
    assert not any("coco" in str(key).lower() for key in module.MODELS), (
        "COCO 权重未核对来源与许可证，不得进冻结白名单")