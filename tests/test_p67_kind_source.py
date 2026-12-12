"""第 67 轮：分级口径的**终版**定义与回归锁（与 kind 词表解耦）。

真实运行发现两处残留误判后（见 test_p67_kind_residue.py），
这里把**「不确定」的判定来源**固定下来，避免以后再被字段标签/别的字段取值污染：

| 来源 | 是否参与 unknown 判定 | 理由 |
|---|---|---|
| 「不确定：」字段取值 | **是**（非否定即 unknown） | 这是模型自报的"我不知道什么" |
| 「描述：」正文 | **是**（含糊词 → unknown） | 正文里说看不清就是看不清 |
| 「关注：」取值 | **否** | "要不要关注还不确定"是**决策**上的犹豫，不是事实含糊 |
| 「依据：」取值 | **否** | 依据里出现"可能"是推断语句，由 inference 类承担 |
| 「等级/类别/对象/关系」 | **否** | 描述性字段，不表达确定性 |

实测支撑（`field-inventory.json`，真实生产库 18 条描述）：
  - 「关注」字段含含糊词 8 条、「依据」含推测词 5 条 → 若参与判定会把它们全部变成 unknown；
  - 「描述」正文含含糊词 0 条、「不确定」字段含含糊词 8 条 → 这两个才是真正的信号来源。

本文件只断言**规则边界**，不复述具体业务文本。
"""

from __future__ import annotations

import pytest

from scam.understanding_worker import UnderstandingWorker

NL = chr(10)


def _k(text):
    return UnderstandingWorker.classify_text(text)


def test_attend_field_is_not_a_fact_uncertainty_signal():
    """「关注：不确定」不影响事实分级（实测 8/18 条含此写法）。"""
    clean = NL.join(["描述：一个人站在门口。", "关注：是", "不确定：无。"])
    unsure_attend = NL.join(["描述：一个人站在门口。",
                             "关注：不确定", "不确定：无。"])
    assert _k(clean) == _k(unsure_attend) == "observation"


def test_basis_field_inference_words_do_not_force_inference():
    """「依据：」里的推测词不参与分级（实测 5/18 条含）。"""
    text = NL.join(["描述：一个人站在门口。",
                    "依据：可能在等人",
                    "不确定：无。"])
    assert _k(text) == "observation"


def test_description_body_inference_words_do_count():
    """「描述」正文里的推测词要计入（这是真正的推断信号）。"""
    text = NL.join(["描述：一个人可能在等门。", "不确定：无。"])
    assert _k(text) == "inference"


def test_description_body_hedge_words_do_count():
    """「描述」正文里的含糊词要判 unknown。"""
    text = NL.join(["描述：门口看不清，只有一团黑影。", "不确定：无。"])
    assert _k(text) == "unknown"


def test_uncertainty_field_asserted_value_counts():
    """「不确定：」字段写了实际内容就是 unknown。"""
    text = NL.join(["描述：一个人站在门口。", "不确定：无法判断衣着。"])
    assert _k(text) == "unknown"


@pytest.mark.parametrize("field_value", ["无。", "无", "没有。", "暂无", "", " 。"])
def test_uncertainty_field_negations_do_not_count(field_value):
    """这些写法都是"没有不确定"，不能判 unknown。"""
    text = NL.join(["描述：一个人站在门口。", "不确定：" + field_value])
    assert _k(text) != "unknown", (field_value, _k(text))


def test_absent_fields_fall_back_to_free_text_vocabulary():
    """没有结构化字段时完全按自由文本词表（不改变旧行为）。"""
    assert _k("画面中可能有人经过") == "inference"
    assert _k("细节不足，无法判断") == "unknown"
    assert _k("画面中有一名人员走过") == "observation"