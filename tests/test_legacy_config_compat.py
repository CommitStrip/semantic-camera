"""旧配置语义兼容回归（先红后绿）。

背景：上一轮把 build_policy 的默认角色改成 generic。但**已有部署**的配置里
往往没有写 role —— 它们过去实际按 guard 运行。升级后静默变成 generic，
等于悄悄取消用户原有的关注项（盗窃/徘徊/翻越不再报），这是不可接受的。

要求：
1. 显式写了 role 的配置：原样保持；
2. 旧配置（没有 role）：保留原 guard 行为，并给出明确提示；
3. 新配置（由当前版本创建）：默认 generic；
4. 无法可靠区分时：不猜、不静默改写，明确报冲突。
"""

from __future__ import annotations

import pytest


# ---- 一、旧配置缺省角色 = 保留 guard ----

def test_legacy_config_without_role_keeps_guard():
    """旧配置没写 role：必须仍是 guard，不能静默变 generic。"""
    from scam.win11_convergence import _build_policy_config
    legacy_l3 = {"enabled": True, "provider": "local"}
    venue = {"version": "0.3", "l3": legacy_l3}
    cfg = _build_policy_config(legacy_l3, venue)
    assert cfg["role"] == "guard", "旧配置必须是 guard（原行为）"
    assert cfg.get("legacy_role_default") is True


def test_legacy_config_emits_explicit_notice():
    """旧配置沿用 guard 时必须有明确提示，不能悄悄发生。"""
    from scam.win11_convergence import _build_policy_config
    legacy_l3 = {"enabled": True}
    venue = {"version": "0.3", "l3": legacy_l3}
    cfg = _build_policy_config(legacy_l3, venue)
    notice = cfg.get("legacy_notice") or ""
    assert "guard" in notice
    assert "安防" in notice or "旧" in notice or "legacy" in notice.lower()


# ---- 二、新配置默认 generic ----

def test_new_config_role_template_off_by_default():
    """当前版本创建的配置：角色模板默认关闭（第 35 轮阶段 4）。

    之前是「默认 generic（中性模板）」，现在默认不注入角色模板，
    产出纯事实描述；用户可显式打开。
    """
    from scam.win11_convergence import _build_policy_config
    l3 = {"enabled": True, "policy": {}}
    venue = {"version": "0.4", "policy_defaults": "generic", "l3": l3}
    cfg = _build_policy_config(l3, venue)
    assert cfg["role"] is None
    assert cfg["role_enabled"] is False
    assert not cfg.get("legacy_role_default")


def test_new_config_role_template_can_be_enabled():
    """新配置可显式打开角色模板（给中性 generic）。"""
    from scam.win11_convergence import _build_policy_config
    l3 = {"enabled": True, "policy": {"role_enabled": True}}
    venue = {"version": "0.4", "policy_defaults": "generic", "l3": l3}
    cfg = _build_policy_config(l3, venue)
    assert cfg["role"] == "generic"
    assert cfg["role_enabled"] is True


# ---- 三、显式角色永远优先 ----

@pytest.mark.parametrize("role", ["guard", "nanny", "custom", "generic"])
def test_explicit_role_always_wins(role):
    from scam.win11_convergence import _build_policy_config
    l3 = {"enabled": True, "policy": {"role": role}}
    for venue in ({"version": "0.3"}, {"version": "0.4"}):
        cfg = _build_policy_config(l3, dict(venue, l3=l3))
        assert cfg["role"] == role
        assert not cfg.get("legacy_role_default")


# ---- 四、无法区分时不猜 ----

def test_config_without_marker_is_treated_as_legacy():
    """没有新标记就是旧配置——这是可靠判定，不是猜测。

    标记由当前版本写入；任何缺标记的配置都早于本次升级，
    而它们过去一律按 guard 运行。连 l3 段都没有的配置同样属于旧配置，
    不能因此静默取消关注判断（那等于悄悄关掉提醒）。
    """
    from scam.win11_convergence import _build_policy_config
    venue = {"cameras": []}          # 完全没有 l3 / version / 标记
    cfg = _build_policy_config({}, venue)
    assert cfg["role"] == "guard"
    assert cfg["legacy_role_default"] is True


# ---- 五、配置校验接受 generic ----

def test_validate_accepts_generic_role():
    from scam.config import validate_venue
    venue = {"version": "0.4", "cameras": [{
        "id": "c1", "enabled": True, "source_kind": "rtsp",
        "source": "rtsp://h/x",
        "detector": {"engine": "onnx", "model": "m.onnx",
                     "conf": 0.3, "classes": ["person"]},
    }], "l3": {"enabled": True, "policy": {"role": "generic"}}}
    errors = validate_venue(venue)
    assert not [e for e in errors if "role" in e], errors