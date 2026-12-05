"""去场景化与通用监控适配回归（先红后绿）。

审计发现的四类硬编码：
1. 静默默认 role="guard" —— 没配策略就假定"安防/保安"场景；
2. 结构化输出把 人： 当固定字段 —— 默认所有对象都是人；
3. CORE_CLAUSES 把"人身安全"写成唯一强制关注项；
4. 能力不可用时没有显式"不支持/未执行"通道。

本文件锁定通用化后的行为：业务场景必须显式配置，不配就走中性；
对象用通用表述；未知/不支持有可追溯状态。
"""

from __future__ import annotations

import pytest


# ---- 一、不得静默默认某个业务场景 ----

def test_build_policy_requires_explicit_role():
    """不传 role 时不注入任何角色模板，不能静默默认 guard。

    第 35 轮：role=None 表示角色模板插件已关闭（新配置默认），
    产出纯事实描述——比 generic 更少：连「角色」段落都没有。
    """
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy(None)
    assert meta["role"] is None
    assert meta["role_enabled"] is False
    assert "角色：" not in prompt
    assert "保安" not in prompt
    assert "盗窃" not in prompt


def test_explicit_generic_still_available():
    """显式要 generic 时仍给中性角色模板。"""
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy("generic")
    assert meta["role"] == "generic"
    assert meta["role_enabled"] is True
    assert "角色：" in prompt


def test_explicit_guard_still_available():
    """业务规则仍可配置——只是不再默认。"""
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy("guard")
    assert meta["role"] == "guard"
    assert "财产" in prompt


def test_generic_role_has_no_scene_assumption():
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy("generic")
    for scene_word in ("保安", "保姆", "盗窃", "翻找柜台", "营业时间"):
        assert scene_word not in prompt, scene_word


def test_unknown_role_falls_back_to_generic_not_guard():
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy("nonexistent_role")
    assert meta["role"] == "generic"


# ---- 二、结构化输出不得默认对象是人 ----

def test_output_contract_is_object_generic():
    from scam.semantic_policy import OUTPUT_CONTRACT
    assert "对象：" in OUTPUT_CONTRACT


def test_understanding_extra_prompt_is_object_generic():
    from scam.understanding_extra import PROMPT, SECTIONS
    assert "对象：" in PROMPT
    assert "对象" in SECTIONS


# ---- 三、核心条款不得只保护人身安全 ----

def test_core_clauses_cover_non_person_harm():
    from scam.semantic_policy import CORE_CLAUSES
    text = "".join(CORE_CLAUSES)
    assert "人身安全" in text
    merged = text + "".join(CORE_CLAUSES)
    assert ("财产" in merged) or ("设施" in merged)


# ---- 四、能力不可用必须显式，不冒充"无关系" ----

def test_relation_capability_declares_person_only():
    """人物专用关系模型必须声明自己的能力边界。"""
    from scam.p3_l2_relsgg import RelsggAdapter
    caps = RelsggAdapter.capabilities()
    assert caps["kind"] == "relation"
    assert caps["trained_classes"] == ["person"]
    assert "vehicle" in caps["unsupported_classes"]


def test_l2_status_distinguishes_unsupported_from_empty():
    from scam.slow_path import L2_STATUSES
    assert "skipped_unsupported" in L2_STATUSES


# ---- 五、无人变化不得被当成"没有值得分析的事" ----

def test_gating_not_based_on_presence_of_persons():
    """门控只看画面变化；不得因"没人/只有一个框"就不送分析。"""
    import inspect
    from scam.win11_convergence import ConvergenceRuntime
    src = inspect.getsource(ConvergenceRuntime._should_detect)
    for token in ("person", "no_person"):
        assert token not in src, token