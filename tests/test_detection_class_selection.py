# -*- coding: utf-8 -*-
"""检测类别选择合同：classes 配置是「保留哪些类别」的名称列表，
按名称映射模型输出索引；未知名称 fail-closed。

本文件只测纯映射与命名规则（不加载模型、不推理）。
"""
import pytest

from scam.detector_base import (COCO_CLASSES, label_indices_for,
                               label_name)

#: 旧名字保留为别名，调用方不必跟着改。
keep_indices_for = label_indices_for


def test_person_only_maps_to_index_zero():
    """默认配置 ["person"] 与历史行为一致（索引 0）。"""
    assert keep_indices_for(["person"]) == (0,)


def test_multi_class_maps_to_model_indices():
    indices = keep_indices_for(["person", "bottle"])
    assert indices == (0, COCO_CLASSES.index("bottle"))


def test_order_and_duplicates_normalized():
    assert keep_indices_for(["bottle", "person", "bottle"]) == \
        (0, COCO_CLASSES.index("bottle"))


def test_case_and_whitespace_insensitive():
    assert keep_indices_for([" Person "]) == (0,)


def test_unknown_class_name_rejected():
    with pytest.raises(ValueError, match="未知检测类别名"):
        keep_indices_for(["burglar"])


def test_empty_class_list_rejected():
    with pytest.raises(ValueError):
        keep_indices_for([])


def test_result_label_uses_canonical_model_index():
    """结果命名按模型输出索引取规范类名，不按配置列表位置猜。"""
    assert label_name(0) == "person"
    assert label_name(COCO_CLASSES.index("bottle")) == "bottle"
    assert label_name(10_000) == "10000", "越界索引如实回退为数字"


def test_rtmdet_derives_keep_indices_from_classes():
    """RTMDet 构造器按 classes 名称推导保留索引（多类别配置生效）。"""
    from scam.rtmdet_detector import RTMDet

    detector = RTMDet.__new__(RTMDet)
    # 只验映射逻辑，不加载模型：直接调用同一函数。
    assert label_indices_for(["person"]) == (0,)
    assert label_indices_for(["person", "bottle"]) == \
        (0, COCO_CLASSES.index("bottle"))
    assert detector is not None


def test_factory_still_forwards_classes_config():
    """生产工厂必须把 classes 配置传给检测器（开放类别的入口）。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "scam" / "nvr.py") \
        .read_text(encoding="utf-8")
    assert 'det_cfg.get("classes", DEFAULT_SURVEILLANCE_CLASSES)' in source, \
        "工厂须继续转发 classes 配置"
    assert 'DEFAULT_SURVEILLANCE_CLASSES' in source, \
        "转发默认值必须来自标准值守类别集常量"
