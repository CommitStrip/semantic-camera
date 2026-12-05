"""配置入口必须写入/保留通用默认标记（先红后绿）。

要防的两个真实风险：
1. **旧配置经界面保存后被误标成 generic** —— 用户只是改了个相机名字，
   关注项却被悄悄取消；
2. **新建配置漏写标记** —— 之后会被当成旧配置，反而回到 guard。

本文件走真实入口（ui_api 的增删改 + setup 首建），不只测策略解析函数。
"""

from __future__ import annotations

import json

import pytest


def _legacy_venue():
    """旧版本写出来的配置：没有 policy_defaults 标记。"""
    return {"version": "0.3", "venue": "win11-workstation",
            "l3": {"enabled": False},
            "cameras": [{"id": "c1", "name": "front", "enabled": True,
                         "source": "rtsp://h/x", "source_kind": "rtsp",
                         "detector": {"engine": "none"},
                         "grid": {"rows": 18, "cols": 22}, "zones": [],
                         "schedule": [{"from": "00:00", "to": "23:59"}]}]}


def _state(tmp_path, venue):
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")

    class State:
        config_path = str(path)
    return State(), path


# ---- 一、旧配置保存后不得变成 generic ----

def test_updating_legacy_config_keeps_it_legacy(tmp_path):
    """改相机名字后，配置仍是旧配置（无标记），运行时仍走 guard。"""
    from scam import ui_api
    from scam.win11_convergence import _build_policy_config
    state, path = _state(tmp_path, _legacy_venue())
    code = ui_api.update_camera(state, {"id": "c1", "name": "renamed"})
    assert code[1] == 200, code
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "policy_defaults" not in saved, (
        "保存旧配置不得写入 generic 标记——那会把它的关注项悄悄改掉")
    cfg = _build_policy_config(saved.get("l3") or {}, saved)
    assert cfg["role"] == "guard"


def test_adding_camera_to_legacy_config_keeps_it_legacy(tmp_path):
    from scam import ui_api
    state, path = _state(tmp_path, _legacy_venue())
    outcome = ui_api.create_camera(state, {
        "name": "back", "source": "rtsp://h/y", "source_kind": "rtsp"})
    assert outcome[1] == 200, outcome
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "policy_defaults" not in saved


# ---- 二、新配置必须写标记 ----

def test_setup_first_config_writes_marker(tmp_path):
    """首次向导写出的配置必须带 policy_defaults: generic。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue({
        "name": "front", "source": "rtsp://h/x",
        "source_kind": "rtsp", "monitor_only": True})
    assert venue.get("policy_defaults") == "generic", venue.keys()


def test_new_config_parses_to_generic(tmp_path):
    from scam.win11_convergence import _build_policy_config
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue({
        "name": "front", "source": "rtsp://h/x",
        "source_kind": "rtsp", "monitor_only": True})
    cfg = _build_policy_config(venue.get("l3") or {}, venue)
    # 第 35 轮：新配置默认关闭角色模板，退回纯事实描述。
    assert cfg["role"] is None
    assert cfg["role_enabled"] is False


# ---- 三、显式 role 始终优先 ----

def test_explicit_role_survives_ui_save(tmp_path):
    from scam import ui_api
    from scam.win11_convergence import _build_policy_config
    venue = _legacy_venue()
    venue["policy_defaults"] = "generic"
    venue["l3"] = {"enabled": False, "policy": {"role": "nanny"}}
    state, path = _state(tmp_path, venue)
    ui_api.update_camera(state, {"id": "c1", "name": "renamed"})
    saved = json.loads(path.read_text(encoding="utf-8"))
    cfg = _build_policy_config(saved.get("l3") or {}, saved)
    assert cfg["role"] == "nanny"


# ---- 四、保存路径绝不补标记（职责分离）----

def test_save_never_injects_marker(tmp_path):
    """保存是保存，新建是新建：保存不得替用户写入 generic 标记。"""
    import inspect
    from scam import ui_api
    src = inspect.getsource(ui_api._write_venue)
    assert "policy_defaults" not in src.split('"""')[-1], (
        "保存路径不得写入 policy_defaults")


def test_existing_marker_is_preserved(tmp_path):
    """已有 generic 标记的配置保存后仍是 generic。"""
    from scam import ui_api
    from scam.win11_convergence import _build_policy_config
    venue = _legacy_venue()
    venue["policy_defaults"] = "generic"
    state, path = _state(tmp_path, venue)
    ui_api.update_camera(state, {"id": "c1", "name": "renamed"})
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.get("policy_defaults") == "generic"
    cfg = _build_policy_config(saved.get("l3") or {}, saved)
    # 第 35 轮：新配置默认关闭角色模板，退回纯事实描述。
    assert cfg["role"] is None
    assert cfg["role_enabled"] is False