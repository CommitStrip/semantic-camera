"""第 66 轮：结构化输出的「不确定：」字段不得让 kind 塌缩为 unknown。

**这是本轮真实运行发现的质量缺陷**（不是猜测）：
用真实 InternVL + 真实录像跑生产入口，18 条落库描述里 **16 条被判 unknown**。
原因：`semantic_policy.OUTPUT_CONTRACT` 要求模型写
「不确定：你不知道什么；没有就写无」，于是**每一份**结构化输出都带「不确定」
这个词；`classify_text` 做纯子串匹配，把「不确定：无」（= 我确定没有含糊处）
也判成 unknown。

后果：观察 / 推断 / 未知 的三分在结构化输出下**始终塌缩成 only-unknown**，
任务书要求的「L3 是否区分直接观察、推断和无法确认」在真实数据上不成立。

本文件锁死修正后的语义（自由文本部分的行为一并保留）：
  - 字段缺省 → 沿用原词表；
  - 字段为 无/没有/空 → 不算含糊，按其余内容判 observation 或 inference；
  - 字段有实际内容（如「看不清」）→ unknown。
"""

from __future__ import annotations

import pytest

from scam.understanding_worker import UnderstandingWorker


def _classify(text):
    return UnderstandingWorker.classify_text(text)


def test_free_text_vocabulary_unchanged():
    """自由文本（无结构化字段）的既有词表行为不变。"""
    assert _classify("画面中有一名人员走过") == "observation"
    assert _classify("画面中可能有人经过") == "inference"
    assert _classify("大概是有人拿走了物品") == "inference"
    assert _classify("细节不足，无法判断") == "unknown"
    assert _classify("不确定是否有人员") == "unknown"
    assert _classify("") == "unknown"


def test_negated_uncertainty_field_does_not_collapse_to_unknown():
    """**核心回归**：字段写「不确定：无」时不得判 unknown。"""
    text = "描述：一个人打开门。\n对象：人\n关系：无\n不确定：无"
    assert _classify(text) == "observation", _classify(text)


def test_negated_field_still_allows_inference():
    """剔除该字段后仍按其余内容判推断。"""
    text = "描述：一个人似乎打开门。\n不确定：无"
    assert _classify(text) == "inference", _classify(text)


def test_asserted_uncertainty_field_is_unknown():
    """字段确实写了含糊内容时必须仍是 unknown。"""
    for value in ("看不清", "无法判断", "细节不足", "不确定"):
        text = "描述：一个人打开门。\n不确定：%s" % (value,)
        assert _classify(text) == "unknown", (value, _classify(text))


def test_empty_and_none_variants_are_negations():
    """「无」「没有」「空值」都是"没有不确定"，不是含糊。"""
    for value in ("无", "没有", "暂无", "", "  "):
        text = "描述：一个人打开门。\n不确定：%s" % (value,)
        assert _classify(text) == "observation", (value, _classify(text))


def test_absent_field_keeps_old_behaviour():
    """没有该字段时完全沿用原词表（旧记录/自由文本不受影响）。"""
    assert _classify("描述：一个人打开门。") == "observation"
    assert _classify("描述：一个人可能打开门。") == "inference"
    assert _classify("描述：看不清。") == "unknown"


def test_field_detection_helpers():
    """两个辅助方法的边界：只认「不确定：」后的值，不误吞正文。"""
    assert UnderstandingWorker._uncertainty_field("无关文本") is None
    assert UnderstandingWorker._uncertainty_field("描述：x\n不确定：无") == "无"
    assert UnderstandingWorker._uncertainty_field("描述：x\n不确定: 看不清") == \
        "看不清"
    assert UnderstandingWorker._is_negated_uncertainty(None) is False
    assert UnderstandingWorker._is_negated_uncertainty("无") is True
    assert UnderstandingWorker._is_negated_uncertainty("看不清") is False


def test_kind_three_way_is_reachable_on_structured_output():
    """三分在结构化输出下**可达**（修复前只可能得到 unknown）。"""
    samples = [
        ("描述：一名人员站在门口。\n不确定：无", "observation"),
        ("描述：一名人员似乎在门口停留。\n不确定：无", "inference"),
        ("描述：一名人员站在门口。\n不确定：看不清脸", "unknown"),
    ]
    got = [_classify(text) for text, _want in samples]
    assert len(set(got)) == 3, "三分没有真正区分开：%r" % (got,)
    assert got == [want for _t, want in samples], got