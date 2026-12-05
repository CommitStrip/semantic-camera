# -*- coding: utf-8 -*-
"""状态字典与词表的行为合同（替代旧的页面内联脚本合同）。

旧的单文件页面把「跳过不覆盖用户选择」「未知状态不假装」这类行为写在
一段内联 JS 里，只能靠正则抠脚本来断言。拆成模块后，这些约束落在
``js/lib/states.js`` 与 ``js/copy.js``，本文件直接对它们做静态/结构断言：

1. 每个后端事件状态都有标签与语气，且 ``partial`` / ``failed`` /
   ``no_finding`` / ``disabled`` 的文案两两不同（不能互相冒充）；
2. 跳过原因只有四类说法，未知原因不编造（返回 None）；
3. 事件状态推导：待确认来自通知，不来自"有没有描述"；
4. 所有文案只从词表取：组件里不出现中文字面量。
"""
from __future__ import annotations

import re

from tests.ui_assets import (
    COMPONENT_MODULES, PAGE_MODULES, copy_flat, read_ui_js,
)

EVENT_STATE_KEYS = (
    "analyzing", "queued", "described", "no_finding", "partial", "retry",
    "failed", "disabled", "no_evidence", "pending", "confirmed", "delivered",
    "unknown",
)


def test_every_event_state_has_label_or_is_intentionally_silent():
    states = read_ui_js("lib/states.js")
    flat = copy_flat()
    for key in EVENT_STATE_KEYS:
        assert key in states, f"states.js 缺少状态键 {key}"
        if key == "described":
            continue                    # 已生成描述不显示标签
        label_key = re.search(
            r"%s:\s*\{\s*label:\s*'([^']+)'" % key, states)
        assert label_key, f"{key} 缺少 label 键"
        path = label_key.group(1)
        assert path in flat, f"{key} 的文案键 {path} 不在词表里"


def test_partial_failed_no_finding_disabled_read_differently():
    flat = copy_flat()
    labels = {
        key: flat[f"state.event.{key}"]
        for key in ("partial", "failed", "noFinding", "disabled")
    }
    assert len(set(labels.values())) == 4, labels
    assert "未分析" in labels["partial"]
    assert "失败" in labels["failed"]
    assert "没有值得记录" in labels["noFinding"]
    assert "未开启" in labels["disabled"]


def test_skip_reasons_are_four_fixed_sentences_and_unknown_is_none():
    states = read_ui_js("lib/states.js")
    flat = copy_flat()
    for key in ("off", "failed", "noObjects", "budget"):
        assert f"skip.{key}" in flat
        assert key in states
    # 未知原因不编造解释：函数在没有映射时返回 null。
    assert "return key ? t(key) : null" in states


def test_event_status_prefers_notification_over_description_state():
    states = read_ui_js("lib/states.js")
    body = states[states.index("export function eventStatusOf"):
                   states.index("function firstDescription")]
    # 待确认/已确认优先于描述状态：规则提醒命中与"有没有描述"无关。
    assert body.index("if (pending)") < body.index("if (text)")
    assert "row.pending === true" in body
    assert "row.notification_state === 'confirmed'" in body


def test_components_have_no_hardcoded_chinese_copy():
    """组件里出现中文字面量说明文案绕过了词表，必须回到 copy.js。"""
    text = "\n".join(read_ui_js(relative) for relative in (
        "main.js", "store.js", "api.js", "router.js",
    ))
    for relative in COMPONENT_MODULES + PAGE_MODULES:
        text += "\n" + read_ui_js(relative)
    offenders = []
    for match in re.finditer(
            r"(?m)^.*\b(?:text|title|placeholder|label):\s*'([^']*[\u4e00-\u9fff][^']*)'",
            text):
        offenders.append(match.group(1))
    assert not offenders, "组件里不得硬编码中文：" + repr(offenders[:5])


def test_unknown_enum_warns_once_instead_of_inventing_a_state():
    states = read_ui_js("lib/states.js")
    assert "eventUnknownWarned" in states
    assert "console.warn('[states] 未知事件状态'" in states
