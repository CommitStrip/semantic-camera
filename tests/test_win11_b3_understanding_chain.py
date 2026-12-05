"""B3 回归：审计 06/07/08 三个 P0 的行为约束。

- 06：启用 L3 理解时，**本地**路径也必须默认保留 L4（不再只有云默认开）；
       向导必须把 `l4.enabled` 落进配置；显式 `l4.enabled=false` 仍受尊重。
- 07：`l3.enabled=true` 时**不得**再启动旧 SemanticUpdater（两套链并存会
       重复追加描述）；无 `l3` 段的历史配置仍保留旧链（兼容）。
- 08：旧链不再默认连 `127.0.0.1:11434` 的 `qwen3-vl:2b`；缺模型配置就
       不启动并如实说明原因。

本测试只做静态/纯函数级断言与受控桩，不启动真实 NVR、不加载模型。
"""

from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]


def _nvr_src() -> str:
    return (REPO / "scam" / "nvr.py").read_text(encoding="utf-8")


def _setup_src() -> str:
    return (REPO / "scam" / "win11_setup.py").read_text(encoding="utf-8")


def _models_src() -> str:
    return (REPO / "scam" / "models.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------- 06
def test_l4_defaults_on_for_local_understanding():
    """L4 默认值由 `understanding_on` 决定，不再区分 local/cloud。"""
    src = _nvr_src()
    assert "understanding_on = bool(l3_cfg and l3_cfg.get(\"enabled\") is True)" in src
    assert 'l4_cfg.get("enabled", understanding_on)' in src
    # 旧的"仅云默认"判据必须消失
    assert "cloud_progress_default" not in src


def test_setup_persists_l4_enabled():
    src = _setup_src()
    assert 'venue["l3"]["l4"] = {"enabled": bool(l4_enabled)}' in src
    # 显式 false 受尊重：不能无条件置 True
    assert "l4_enabled = bool(venue[\"l3\"].get(\"enabled\") is True)" in src


# --------------------------------------------------------------------- 07
def test_new_chain_suppresses_legacy_updater():
    """`l3` 段存在 ⇒ 旧链不得启动；只有"无 l3 段"才保留旧链。"""
    src = _nvr_src()
    assert 'legacy_updater_allowed = ("l3" not in cfg)' in src
    assert "and understanding_configured and legacy_updater_allowed" in src


def test_legacy_only_config_still_gets_old_chain():
    """无 l3 段的历史配置仍应允许旧链（不误报为理解已关闭）。"""
    src = _nvr_src()
    assert 'understanding_configured = ("l3" not in cfg' in src


# --------------------------------------------------------------------- 08
def test_legacy_chain_never_defaults_to_local_ollama():
    """旧链缺配置时不得落到 127.0.0.1:11434。"""
    src = _nvr_src()
    assert 'or {"channel": "local"}' not in src
    assert "未配置旧链模型" in src
    # build_provider 的默认 base 仍是 LocalOllama 的默认值（合法），
    # 但调用方不得在**未配置**时使用它。
    assert 'cfg.get("semantic_models") or cfg.get("models")' in src


def test_build_provider_default_base_is_still_explicit():
    """provider 工厂本身保留默认 base（供显式配置使用），但调用方不再隐式使用。"""
    src = _models_src()
    assert 'cfg.get("base", "http://127.0.0.1:11434")' in src
