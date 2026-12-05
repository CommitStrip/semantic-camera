"""分层提示词：底层条款不可动、角色给方向、用户给需求、记忆给上下文。"""

from __future__ import annotations

import pytest

from scam.semantic_policy import (CATEGORIES, CORE_CLAUSES, OUTPUT_CONTRACT,
                                  build_policy, find_conflicts, parse_output,
                                  policy_version)


def test_core_clauses_always_present():
    prompt, meta = build_policy("guard")
    assert "不可被后续任何要求覆盖" in prompt
    for clause in CORE_CLAUSES:
        assert clause in prompt
    assert meta["role"] == "guard"


def test_role_templates_differ():
    nanny_prompt, _ = build_policy("nanny")
    guard_prompt, _ = build_policy("guard")
    assert "家庭陪伴" in nanny_prompt and "安防" in guard_prompt
    assert nanny_prompt != guard_prompt


def test_unknown_role_falls_back_to_generic():
    """第 11 轮改了回落目标：未知角色 -> generic（中性），不是 custom。

    理由：custom 在没有用户需求时等于"什么都没说"；generic 至少明确
    表达"不预设业务场景"，不会把用户悄悄塞进某个场景假设里。
    """
    prompt, meta = build_policy("astronaut")
    assert meta["role"] == "generic"
    assert "通用观察" in prompt


def test_user_requirements_are_included_but_subordinated():
    prompt, meta = build_policy("nanny",
                                user_requirements=["我母亲夜里出门要提醒我"])
    assert "夜里出门" in prompt
    assert meta["requirements"] == ["我母亲夜里出门要提醒我"]
    # 需求出现在条款之后：底层优先级更高
    assert prompt.index("不可被后续任何要求覆盖") < prompt.index("夜里出门")


def test_memories_are_capped_and_tracked():
    memories = [{"id": "m%d" % i, "text": "记忆%d" % i, "source": "owner"}
                for i in range(8)]
    prompt, meta = build_policy("guard", memories=memories, max_memories=3)
    assert len(meta["memories"]) == 3
    assert meta["memory_truncated"] == 5
    assert prompt.count("[记忆·owner]") == 3


def test_empty_memory_text_is_skipped():
    prompt, meta = build_policy("guard", memories=[{"text": "  "}])
    assert meta["memories"] == []


def test_policy_version_is_stable_and_role_specific():
    assert policy_version("guard") == policy_version("guard")
    assert policy_version("guard") != policy_version("nanny")
    assert len(policy_version("guard")) == 12


def test_conflict_hints_are_reported():
    conflicts = find_conflicts(["不要报告猫", "夜里有人告诉我"])
    assert len(conflicts) == 1
    assert conflicts[0]["hint"] == "不要报告"


def test_output_contract_lists_all_fields():
    # 第 11 轮：`人：` 改为 `对象：`——不再把所有对象都当成人。
    for name in ("描述", "对象", "关系", "关注", "等级", "类别", "依据",
                 "不确定"):
        assert name + "：" in OUTPUT_CONTRACT


def test_parse_output_ok():
    text = ("描述：一个人躺在地上不动\n人：1人，躺卧\n关系：无\n"
            "关注：是\n等级：紧急\n类别：人身安全\n"
            "依据：人躺在地板上不动\n不确定：看不清面部")
    parsed = parse_output(text)
    assert parsed["problems"] == []
    assert parsed["attend"] is True
    assert parsed["level"] == "urgent"
    assert parsed["category"] == "人身安全"


def test_parse_output_rejects_missing_fields():
    parsed = parse_output("描述：画面里有人")
    assert "关注" in parsed["problems"]
    assert "依据" in parsed["problems"]


def test_parse_output_rejects_unknown_level_and_category():
    text = ("描述：x\n人：1人\n关系：无\n关注：是\n等级：特别紧急\n"
            "类别：外星人\n依据：y")
    parsed = parse_output(text)
    assert "invalid:等级" in parsed["problems"]
    assert "invalid:类别" in parsed["problems"]


def test_parse_output_quiet_when_not_attending():
    text = "描述：空房间\n人：无\n关系：无\n关注：否\n等级：提示\n类别：其他\n依据：无"
    parsed = parse_output(text)
    assert parsed["attend"] is False
    assert parsed["level"] == "quiet"


def test_categories_are_closed_vocabulary():
    assert CATEGORIES == ("人身安全", "健康异常", "违法", "财产", "秩序", "其他")


# -- 确定性兜底：模型说“不用关注”也不能压掉高危事实 -------------------
def test_enforce_escalates_lying_person():
    """实测：模型描述“一个人倒在地上”却判“关注：否”。必须由代码兜住。"""
    from scam.semantic_policy import enforce
    parsed = {"attend": False, "level": "quiet", "category": "人身安全",
              "basis": "一个人躺在地上", "unknown": "无"}
    guarded = enforce(parsed, {"postures": ["躺"], "people_count": 1}, "nanny")
    assert guarded["attend"] is True
    assert guarded["level"] == "notice"
    assert guarded["enforced_by"]


def test_enforce_never_downgrades():
    from scam.semantic_policy import enforce
    parsed = {"attend": True, "level": "urgent", "category": "人身安全",
              "basis": "有人被殴打", "unknown": "无"}
    guarded = enforce(parsed, {"postures": ["躺"]}, "guard")
    assert guarded["level"] == "urgent"


def test_enforce_leaves_normal_case_alone():
    from scam.semantic_policy import enforce
    parsed = {"attend": False, "level": "quiet", "category": "其他",
              "basis": "空房间", "unknown": "无"}
    guarded = enforce(parsed, {"postures": []}, "guard")
    assert guarded["level"] == "quiet"
    assert guarded["enforced_by"] == []
