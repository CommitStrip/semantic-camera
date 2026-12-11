"""第 67 轮：结构化分级的两处残留误判（真实运行发现，非猜测）。

第 66 轮修了「不确定：无」被判 unknown，但**真实生产库回放**又暴露出两类残留，
根因相同——**把字段标签或别的字段取值当成了语义**：

  1) 「不确定：无。」带句号：`strip()` 只去空白，取值为「无。」，
     与「无」不相等 → 否定判定失效 → 仍判 unknown。
  2) 「关注：不确定」：这是**关注字段的取值**（模型在说"要不要关注还不确定"），
     不是对画面事实的不确定；但 unknown 词表对全文本做子串匹配 → 命中 → 判 unknown。

修复口径（本轮）：
  - 结构化输出（有「描述：」或「不确定：」字段）只按**描述正文 + 不确定字段取值**判级；
    其它字段（关注/等级/类别/依据）的取值不参与分级；
  - 否定判定先剥尾部标点，再要求**整值**是「无」（`无法判断` 不能被前缀放过）；
  - 自由文本（无这些字段）完全沿用原词表，行为不变。

**重要**：本文件**不**用"把整段去掉字段后的计数"当函数结果——
每条断言都是直接对 `classify_text` 的返回，并且逐条给出输入原文。
"""

from __future__ import annotations

import pytest

from scam.understanding_worker import UnderstandingWorker

NL = chr(10)


def _structured(body_fields, uncertainty):
    """拼一份真实形状的结构化输出（字段顺序与 OUTPUT_CONTRACT 一致）。"""
    lines = ["描述：" + body_fields]
    lines.append("对象：人")
    lines.append("关系：无")
    lines.append("关注：" + ("不确定" if uncertainty == "attend_unsure" else "是"))
    lines.append("等级：注意")
    lines.append("类别：人身安全/健康异常")
    lines.append("依据：画面所见")
    if uncertainty == "attend_unsure":
        lines.append("不确定：无。")
    else:
        lines.append("不确定：" + uncertainty)
    return NL.join(lines)


# ===== 残留 1：否定值带句号 =====

@pytest.mark.parametrize("value", ["无。", "无", "无．", "无.", "没有。", "没有",
                                   "暂无。", " 无 。 "])
def test_negated_value_with_trailing_punctuation_is_not_unknown(value):
    """「不确定：无。」「无。」「没有。」等写法都必须判为"没有不确定"。"""
    text = _structured("一个人站在门口。", value)
    got = UnderstandingWorker.classify_text(text)
    assert got != "unknown", (value, got, text)
    assert got == "observation", (value, got)


def test_negated_with_period_still_detects_inference():
    """剥掉句号后仍按描述正文判推断。"""
    text = "描述：一个人似乎正在开门。" + NL + "不确定：无。"
    assert UnderstandingWorker.classify_text(text) == "inference"


def test_negated_with_period_still_detects_real_uncertainty_in_body():
    """描述正文里说"看不清"，即使字段写「无。」也应当是 unknown。"""
    text = "描述：门口看不清，只能看到一团黑影。" + NL + "不确定：无。"
    assert UnderstandingWorker.classify_text(text) == "unknown"


# ===== 残留 2：「关注：不确定」不是对事实的不确定 =====

def test_attend_uncertain_value_does_not_make_kind_unknown():
    """「关注：不确定」是关注字段的取值，不是事实含糊。"""
    text = NL.join([
        "描述：一个人站在门口。",
        "对象：人",
        "关系：无",
        "关注：不确定",
        "等级：注意",
        "类别：人身安全/健康异常",
        "依据：画面所见",
        "不确定：无。",
    ])
    got = UnderstandingWorker.classify_text(text)
    assert got == "observation", (got, text)


def test_attend_uncertain_without_uncertainty_field_is_not_unknown():
    """连「不确定」字段都没有、只有「关注：不确定」时也不能判 unknown。"""
    text = NL.join([
        "描述：一个人站在门口。",
        "关注：不确定",
    ])
    got = UnderstandingWorker.classify_text(text)
    assert got == "observation", (got, text)


def test_real_uncertainty_field_still_wins_over_attend_value():
    """字段确实写「看不清」时仍是 unknown（不能被描述正文的干净掩盖）。"""
    text = NL.join([
        "描述：一个人站在门口。",
        "关注：不确定",
        "不确定：看不清。",
    ])
    assert UnderstandingWorker.classify_text(text) == "unknown"


# ===== 不回归：自由文本行为完全不变 =====

@pytest.mark.parametrize("text,want", [
    ("画面中有一名人员走过", "observation"),
    ("画面中可能有人经过", "inference"),
    ("大概是有人拿走了物品", "inference"),
    ("细节不足，无法判断", "unknown"),
    ("不确定是否有人员", "unknown"),
    ("", "unknown"),
])
def test_free_text_vocabulary_unchanged(text, want):
    """自由文本（没有结构化字段）沿用原词表，一个字都没改。"""
    assert UnderstandingWorker.classify_text(text) == want


# ===== 三分在结构化输出下确实可达 =====

def test_three_way_reachable_on_structured_output():
    """同一模板下三种分级都能产出（修复前只可能是 unknown）。"""
    obs = _structured("一个人站在门口。", "无。")
    inf = _structured("一个人似乎在门口停留。", "无。")
    unk = "描述：一个人站在门口。" + NL + "不确定：看不清。"
    got = [UnderstandingWorker.classify_text(t) for t in (obs, inf, unk)]
    assert got == ["observation", "inference", "unknown"], got


# ===== 字段提取的边界 =====

def test_description_field_only_matches_line_start():
    """正文里提到「描述」二字不算字段标签。"""
    assert UnderstandingWorker._description_field("他说这不是描述：随便写的") is None
    assert UnderstandingWorker._description_field("描述：画面里有一名人员") == "画面里有一名人员"


def test_uncertainty_field_strips_trailing_punct_only_in_negation():
    """取原值时保留原文（便于审计），否定判定才剥标点。"""
    text = "描述：x" + NL + "不确定：无。"
    assert UnderstandingWorker._uncertainty_field(text) == "无。"
    assert UnderstandingWorker._is_negated_uncertainty("无。") is True
    assert UnderstandingWorker._is_negated_uncertainty("无法判断") is False
    assert UnderstandingWorker._is_negated_uncertainty("看不清。") is False