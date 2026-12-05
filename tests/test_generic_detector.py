"""通用检测权重适配回归（先红后绿）。

要解决的具体缺陷：`rtmdet_detector` 在模型**不输出类别通道**时，
把每个框都当成 `keep_indices[0]`——而默认配置的第一类就是 person。
这等于"看不见类别就假定是人"，对通用权重是错的。

本文件锁定：
1. 模型自己声明支持哪些类别（不靠猜）；
2. 声明与实际不匹配时 fail-closed；
3. 无类别通道时**不得**默认成 person；
4. 人物权重仍可用（不破坏既有部署）。
"""

from __future__ import annotations

import pytest


# ---- 一、权重类别声明 ----

def test_person_only_weights_declare_single_class():
    """人物专用权重的**类别能力**必须是 ["person"]，不能伪装成 80 类。

    第 46 轮更正：这里原断言 has_label_output is False，但读 ONNX 图确认
    rtmdet-n-person 实际输出含 labels 通道（[1, num_dets]）。那是**结构
    事实**，与"它认识几个类别"是两件事——单类权重的 labels 恒为 0。
    因此本用例改为断言真正要守的东西：类别能力是单类，且输入尺寸与
    结构一致；不再用"无标签通道"当作"只认人"的替代判据。
    """
    from scam.detector_weights import WEIGHT_PROFILES
    profile = WEIGHT_PROFILES["rtmdet-n-person"]
    assert profile["classes"] == ["person"]
    # 结构：真实 ONNX 是 320 输入、有 labels 通道
    assert profile["input_size"] == 320
    assert profile["has_label_output"] is True


def test_coco_weights_declare_coco_classes():
    from scam.detector_weights import WEIGHT_PROFILES
    profile = WEIGHT_PROFILES["rtmdet-tiny-coco"]
    assert "person" in profile["classes"]
    assert "car" in profile["classes"]
    assert profile["has_label_output"] is True


def test_unknown_weight_is_not_guessed():
    from scam.detector_weights import resolve_weight_profile
    with pytest.raises(ValueError):
        resolve_weight_profile("some/unknown.onnx")


# ---- 二、类别不得默认成人 ----

def test_missing_label_channel_does_not_default_to_person():
    """模型不输出类别通道时，多类配置必须报错，不得静默当 person。"""
    from scam.detector_weights import assert_label_channel_consistent
    with pytest.raises(ValueError):
        assert_label_channel_consistent(
            has_label_output=False,
            classes=["person", "car"])


def test_single_class_weight_without_labels_is_allowed():
    from scam.detector_weights import assert_label_channel_consistent
    # 单类权重没有类别通道是正常的：全部框就是那一类
    assert_label_channel_consistent(has_label_output=False,
                                    classes=["person"])


# ---- 三、配置校验能提示不匹配 ----

def test_config_validation_flags_multiclass_on_person_weights():
    from scam.detector_weights import validate_detector_classes
    problems = validate_detector_classes(
        model_path="models/rtmdet-n-person.onnx",
        classes=["person", "car"])
    assert problems, "人物权重配多类必须给出明确问题"


# ---- 四、L2 关系推理范围限制 ----

def test_relation_scope_limits_mixed_objects():
    """混合对象里只有 person 参与关系推理，其余明确标注未计算。"""
    from scam.p3_l2_relsgg import RelsggAdapter
    scope = RelsggAdapter.relation_scope(
        labels=["person", "person", "car", "backpack"])
    assert scope["supported"] == [0, 1]
    assert scope["unsupported"] == [2, 3]
    assert scope["partial"] is True
    assert "car" in scope["unsupported_kinds"]


def test_relation_scope_all_supported_when_persons_only():
    from scam.p3_l2_relsgg import RelsggAdapter
    scope = RelsggAdapter.relation_scope(labels=["person", "person"])
    assert scope["partial"] is False
    assert scope["unsupported"] == []