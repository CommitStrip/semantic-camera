"""语义复核的判定逻辑：描述为空但帧内有明显物体 → 漏述。

这里只测**判定函数本身**，不依赖任何外部产物目录，
避免把"某次跑出来的数据"固化成测试前提。
"""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from scam.review_matrix_check import is_underdescribed


def _frame(bright=230):
    frame = np.zeros((120, 160, 3), np.uint8)
    frame[20:100, 30:130] = 90
    frame[40:80, 60:100] = bright
    return frame


def test_empty_description_with_bright_object_is_underdescribed():
    """帧里有明显高亮物体，描述却说没有 → 漏述。"""
    assert is_underdescribed("画面中没有可观察到的内容。", _frame(230)) is True


def test_description_with_content_is_not_underdescribed():
    assert is_underdescribed("画面中有一个白色的矩形。", _frame(230)) is False


def test_empty_description_on_blank_frame_is_fine():
    """画面本来就空，说空是正确的，不算漏述。"""
    blank = np.zeros((120, 160, 3), np.uint8)
    blank[20:100, 30:130] = 90
    assert is_underdescribed("画面中没有可观察到的内容。", blank) is False


def test_uncertain_counts_as_empty():
    assert is_underdescribed("不确定。", _frame(230)) is True


def test_none_frame_is_not_judged():
    """没有帧就无从判断，不判漏述（缺证据≠有反证）。"""
    assert is_underdescribed("画面中没有可观察到的内容。", None) is False


def test_threshold_boundary():
    """阈值附近：刚好达到阈值算漏述，明显低于则不算。"""
    assert is_underdescribed("画面中没有可观察到的内容。", _frame(200)) is True
    assert is_underdescribed("画面中没有可观察到的内容。", _frame(150)) is False
