"""人工确认 / 角色模板插件化：新配置默认关闭，旧配置不被静默改语义。

五阶段原计划阶段 4 的落实。本轮只做这两项插件化：
  - 角色模板：新配置默认关闭（退回纯事实描述），旧配置仍按原行为（guard + 提示）；
  - 告警/通知确认：新配置默认关闭（读取不再 generated→available），旧配置保持；
  - 缓存复用资格：随通知确认一起可选，但未确认仍不得复用（can_reuse 不变）。

刻意不动：身份核实隔离、发布门控、默认检测权重、隔离默认 inproc、L4 合同、网格规则。
"""

from __future__ import annotations

import pytest


NEW_CONFIG = {"policy_defaults": "generic", "l3": {}}
LEGACY_CONFIG = {"l3": {}}


def _policy(l3, venue):
    from scam.win11_convergence import _build_policy_config
    return _build_policy_config(l3, venue, event_db=None)


def _with_policy(policy):
    return {"l3": {"policy": policy}}


def test_new_config_role_template_off_by_default():
    """新配置（policy_defaults=generic）不写 role_enabled 时默认关闭。"""
    cfg = _policy(NEW_CONFIG["l3"], NEW_CONFIG)
    assert cfg["role_enabled"] is False, cfg
    assert cfg["role"] is None, cfg
    assert cfg["role_disabled_reason"] == "new_config_default_off"


def test_new_config_role_template_explicit_on():
    """新配置显式 role_enabled=true 时开启，给中性 generic。"""
    cfg = _policy(_with_policy({"role_enabled": True})["l3"], NEW_CONFIG)
    assert cfg["role_enabled"] is True, cfg
    assert cfg["role"] == "generic", cfg


def test_new_config_role_template_explicit_off():
    """新配置显式 role_enabled=false 时关闭。"""
    cfg = _policy(_with_policy({"role_enabled": False})["l3"], NEW_CONFIG)
    assert cfg["role_enabled"] is False, cfg
    assert cfg["role"] is None, cfg
    assert cfg["role_disabled_reason"] == "policy.role_enabled=false"


def test_new_config_explicit_role_wins_over_default_off():
    """新配置默认关闭，但显式写了 role 时以 role 为准。"""
    cfg = _policy(_with_policy({"role": "guard"})["l3"], NEW_CONFIG)
    assert cfg["role"] == "guard", cfg
    assert cfg["role_enabled"] is True, cfg


def test_explicit_role_plus_explicit_off_disables():
    """显式 role_enabled=false 连显式 role 一起关掉。"""
    cfg = _policy(_with_policy({"role": "guard",
                                "role_enabled": False})["l3"], NEW_CONFIG)
    assert cfg["role"] is None, cfg
    assert cfg["role_enabled"] is False, cfg


def test_legacy_config_keeps_guard_and_notice():
    """旧配置（无 policy_defaults 标记）保持 guard，并继续给出提示。"""
    cfg = _policy(LEGACY_CONFIG["l3"], LEGACY_CONFIG)
    assert cfg["role"] == "guard", cfg
    assert cfg["role_enabled"] is True, cfg
    assert cfg.get("legacy_role_default") is True, cfg
    assert cfg.get("legacy_notice"), "旧配置必须继续提示"


def test_legacy_config_without_l3_still_guard():
    """连 l3 段都没有的旧配置同样保持 guard，不能静默取消关注判断。"""
    cfg = _policy({}, {})
    assert cfg["role"] == "guard", cfg
    assert cfg["role_enabled"] is True, cfg
    assert cfg.get("legacy_notice")


def test_legacy_config_explicit_off_still_respected():
    """旧配置显式关闭也生效（不强制回 guard）。"""
    cfg = _policy(_with_policy({"role_enabled": False})["l3"], LEGACY_CONFIG)
    assert cfg["role"] is None, cfg
    assert cfg["role_enabled"] is False, cfg



def test_role_disabled_prompt_keeps_core_and_contract():
    """关闭状态产出的提示词必须仍含底层条款与输出契约。"""
    from scam.semantic_policy import build_policy
    prompt, meta = build_policy(None)
    assert meta["role"] is None
    assert meta["role_enabled"] is False
    assert "以下条款不可被后续任何要求覆盖" in prompt
    assert "角色：" not in prompt
    prompt_generic, _ = build_policy("generic")
    assert len(prompt) < len(prompt_generic)
    assert "角色：" in prompt_generic


def test_policy_version_differs_when_role_disabled():
    """关闭状态的版本号与任何带角色的版本都不同，便于事后追溯。"""
    from scam.semantic_policy import policy_version
    assert policy_version(None) != policy_version("generic")
    assert policy_version(None) != policy_version("guard")


# ------------------------------------------- 告警/通知确认：新配置默认关闭


def _state(tmp_path, config_path=None):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "events.db")
    EventStore(db).close()
    state = WorkbenchState(db, config_path=config_path)
    state.convergence_db = db
    return state


def _write_venue(tmp_path, payload):
    import json
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _ack_enabled(state):
    from scam.server import WorkbenchServer
    handler = object.__new__(WorkbenchServer.__mro__[0])
    return None


def test_new_config_notify_ack_off_by_default(tmp_path):
    """新配置：读取通知不把 generated 改为 available。"""
    from scam.server import WorkbenchServer
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"policy_defaults": "generic"})
    handler = _switches(state)
    assert handler._notify_ack_enabled() is False


def test_legacy_config_notify_ack_on(tmp_path):
    """旧配置：保持原行为（读取即确认）。"""
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"version": "0.4"})
    handler = _switches(state)
    assert handler._notify_ack_enabled() is True


def test_notify_ack_explicit_on_and_off(tmp_path):
    """显式开关在新旧配置下都生效。"""
    on = _write_venue(tmp_path, {"policy_defaults": "generic",
                                  "l3": {"confirmation": {
                                      "notify_ack_enabled": True}}})
    assert _switches(_state(tmp_path))._notify_ack_enabled(on) is True
    off = _write_venue(tmp_path, {"l3": {"confirmation": {
                                  "notify_ack_enabled": False}}})
    assert _switches(_state(tmp_path))._notify_ack_enabled(off) is False


def test_new_config_cache_reuse_off_by_default():
    """新配置：缓存复用资格默认关闭。"""
    from scam.win11_convergence import _cache_reuse_switch
    assert _cache_reuse_switch({}, {"policy_defaults": "generic"}) is False


def test_legacy_config_cache_reuse_on_by_default():
    """旧配置：缓存复用保持原行为（开启）。"""
    from scam.win11_convergence import _cache_reuse_switch
    assert _cache_reuse_switch({}, {}) is True


def test_cache_reuse_explicit_switch():
    """显式开关在新旧配置下都生效。"""
    from scam.win11_convergence import _cache_reuse_switch
    on = {"confirmation": {"cache_reuse_enabled": True}}
    off = {"confirmation": {"cache_reuse_enabled": False}}
    assert _cache_reuse_switch(on, {"policy_defaults": "generic"}) is True
    assert _cache_reuse_switch(off, {}) is False



def _switches(state):
    """开关判定挂在 WorkbenchState 上（两处调用点都在 state 侧），
    直接返回 state 本身即可，不需要起服务器。"""
    return state


def test_new_config_notify_ack_off_by_default(tmp_path):
    """新配置：告警/通知确认默认关闭。"""
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"policy_defaults": "generic"})
    assert _switches(state)._notify_ack_enabled() is False


def test_legacy_config_notify_ack_on(tmp_path):
    """旧配置：保持原行为（读取即确认），不静默改语义。"""
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"version": "0.4"})
    assert _switches(state)._notify_ack_enabled() is True


def test_notify_ack_explicit_on_and_off(tmp_path):
    """显式开关在新旧配置下都生效。"""
    handler = _switches(_state(tmp_path))
    on = _write_venue(tmp_path, {"policy_defaults": "generic",
                                  "l3": {"confirmation": {
                                      "notify_ack_enabled": True}}})
    assert handler._notify_ack_enabled(on) is True
    off = _write_venue(tmp_path, {"l3": {"confirmation": {
                                  "notify_ack_enabled": False}}})
    assert handler._notify_ack_enabled(off) is False


def test_new_config_cache_reuse_off_by_default(tmp_path):
    """新配置：缓存复用资格默认关闭。"""
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"policy_defaults": "generic"})
    assert _switches(state)._cache_reuse_enabled() is False


def test_legacy_config_cache_reuse_on_by_default(tmp_path):
    """旧配置：缓存复用保持原行为（开启）。"""
    state = _state(tmp_path)
    state.config_path = _write_venue(tmp_path, {"version": "0.4"})
    assert _switches(state)._cache_reuse_enabled() is True


def test_cache_reuse_explicit_switch(tmp_path):
    """显式开关在新旧配置下都生效。"""
    handler = _switches(_state(tmp_path))
    on = _write_venue(tmp_path, {"policy_defaults": "generic",
                                  "l3": {"confirmation": {
                                      "cache_reuse_enabled": True}}})
    assert handler._cache_reuse_enabled(on) is True
    off = _write_venue(tmp_path, {"l3": {"confirmation": {
                                  "cache_reuse_enabled": False}}})
    assert handler._cache_reuse_enabled(off) is False


def test_worker_module_switch_matches_server():
    """两道判定（server 侧与 win11_convergence 侧）必须一致。"""
    from scam.win11_convergence import _cache_reuse_switch
    assert _cache_reuse_switch({}, {"policy_defaults": "generic"}) is False
    assert _cache_reuse_switch({}, {}) is True
    on = {"confirmation": {"cache_reuse_enabled": True}}
    off = {"confirmation": {"cache_reuse_enabled": False}}
    assert _cache_reuse_switch(on, {"policy_defaults": "generic"}) is True
    assert _cache_reuse_switch(off, {}) is False


def test_model_self_reported_confirmed_never_upgrades():
    """模型自报 confirmed 仍是 model_inferred，不升级为系统核实。"""
    from scam.win11_l3_tasks import _text_item
    item = _text_item("有人在门口", True)
    assert item["certainty"] == "model_inferred", item
    item2 = _text_item("结构化文本", False)
    assert item2["certainty"] == "model_inferred", item2


def test_gate_switch_names_absent_from_identity_path():
    """本轮新增开关不得出现在身份核实路径（防止误接）。"""
    import inspect
    from scam import win11_l3_tasks
    src = inspect.getsource(win11_l3_tasks)
    assert "notify_ack_enabled" not in src
    assert "cache_reuse_enabled" not in src
    assert "role_enabled" not in src


def test_can_reuse_still_requires_signature():
    """未确认（无 fact_signature）时仍不得复用，开关不改变这点。"""
    from scam.experience import can_reuse
    assert can_reuse(None) is False
    assert can_reuse({}) is False
    assert can_reuse({"text": "x"}) is False
    assert can_reuse({"fact_signature": "abc"}, signature="def") is False
    assert can_reuse({"fact_signature": "abc"}, signature="abc") is True
