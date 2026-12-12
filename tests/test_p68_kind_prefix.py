"""第 68 轮：新前缀与非行首「描述：」的回归锁（任务书点名）。

本轮真实验证发现两类新问题（不是回改已收口的口径，是新库暴露的边界）：

  1) 否定判定用**前缀匹配**：`_is_negated_uncertainty("没有看清")` 返回 True，
     于是「不确定：没有看清。」被判 observation——把"真的看不清"读成"没有不确定"。
     实测 7 个前缀用例里 4 个被读反（没有看清 / 暂无法判断 × 有无句号）。
  2) 「描述：」标签只认行首：L4 融合版写成 `（材料不全）描述：…`，抽不到正文，
     分级退回自由文本（含"不确定"标签 → 直接 unknown）。

修复（只修这两处，不动已收口的判定来源表）：
  - 否定改成**整值集合**匹配：只有整值（剥尾部标点后）在 {空, 无, 没有, 暂无,
    无不确定, 没有不确定, 暂无不确定, 无异常, 没有异常, 无异常情况} 里才算否定；
  - 「描述：」允许**整段括号注释**前缀（`（材料不全）`）和纯标点/空白前缀；
    正文里顺嘴提到的「这不是描述：」仍不算标签。
"""

from __future__ import annotations

import pytest

from scam.understanding_worker import UnderstandingWorker

NL = chr(10)


def _k(text):
    return UnderstandingWorker.classify_text(text)


# ===== 残留 1：否定判定必须是整值，不是前缀 =====

@pytest.mark.parametrize("value", [
    "没有看清", "没有看清。", "暂无法判断", "暂无法判断。",
    "未能看清", "未能看清细节。", "无法判断", "无法判断。",
    "看不清", "看不清。", "没看清", "没看清。", "无法确认", "无法确认。",
    "细节不足", "细节不足。", "不清楚", "不清楚。",
])
def test_real_uncertainty_words_are_never_negated(value):
    """这些都说"看不清"——必须以否定词开头也不能被读成"没有不确定"。"""
    assert UnderstandingWorker._is_negated_uncertainty(value) is False, value
    text = "描述：门口有个人。" + NL + "不确定：" + value
    assert _k(text) == "unknown", (value, _k(text))


@pytest.mark.parametrize("value", [
    "", "  ", "无", "无。", "无．", "无.", "没有", "没有。",
    "暂无", "暂无。", "无不确定", "没有不确定", "暂无不确定",
    "无异常", "没有异常", "无异常情况",
])
def test_genuine_negations_are_recognised(value):
    """这些是"没有不确定"，必须判为非 unknown。"""
    assert UnderstandingWorker._is_negated_uncertainty(value) is True, value
    text = "描述：门口有个人。" + NL + "不确定：" + value
    assert _k(text) != "unknown", (value, _k(text))


def test_negation_set_is_exact_not_prefix():
    """核心回归：否定是**整值**集合，不是前缀规则。"""
    # 以否定词开头但不是否定的
    for value in ("没有看清", "暂无异常但看不清", "无异常但看不清细节"):
        assert not UnderstandingWorker._is_negated_uncertainty(value), value
    # 真正的否定
    for value in ("没有", "暂无", "无"):
        assert UnderstandingWorker._is_negated_uncertainty(value), value


# ===== 残留 2：「描述：」非行首 =====

def test_description_with_bracketed_annotation_is_extracted():
    """L4 的「（材料不全）描述：…」必须抽得到正文。"""
    text = "（材料不全）描述：一个人在门口。" + NL + "不确定：无。"
    assert UnderstandingWorker._description_field(text) == "一个人在门口。"
    assert _k(text) == "observation"


def test_description_with_other_annotations_is_extracted():
    """其它常见包裹形式也应抽得到。"""
    for prefix in ("【融合】", "[补充]", "「复核」", "（推断）", "(推断)"):
        text = prefix + "描述：一个人在门口。"
        assert UnderstandingWorker._description_field(text) == "一个人在门口。", prefix


def test_description_with_punctuation_lead_is_extracted():
    """纯标点/空白前缀（列表符号之类）也算标签。"""
    for prefix in ("- ", "* ", "· ", "  ", chr(12288)):
        text = prefix + "描述：一个人在门口。"
        assert UnderstandingWorker._description_field(text) == "一个人在门口。", repr(prefix)


def test_inline_mention_is_not_a_field_label():
    """正文里顺嘴提到的「这不是描述：」**不算**标签（行文不是字段）。"""
    for text in ("他说这不是描述：随便写的",
                 "画面里，描述：门口有个人。",
                 "请注意这段文字不是描述：而是说明"):
        assert UnderstandingWorker._description_field(text) is None, text


def test_inline_mention_falls_back_to_free_text():
    """抽不到正文时按自由文本判级（不改旧行为）。"""
    text = "画面里，描述：门口有个人。" + NL + "不确定：无。"
    # 有「不确定：」字段时按字段判；字段是否定则看正文——正文抽不到即 body=""
    assert _k(text) == "observation"


# ===== 不回归：已收口的口径 =====

def test_attend_and_basis_fields_still_do_not_participate():
    """第 67 轮收口的「关注/依据不参与分级」不得回改。"""
    text = NL.join(["描述：一个人站在门口。", "关注：不确定",
                    "依据：可能在等人", "不确定：无。"])
    assert _k(text) == "observation"


def test_free_text_vocabulary_unchanged():
    """自由文本词表一字未改。"""
    assert _k("画面中可能有人经过") == "inference"
    assert _k("细节不足，无法判断") == "unknown"
    assert _k("画面中有一名人员走过") == "observation"
    assert _k("") == "unknown"