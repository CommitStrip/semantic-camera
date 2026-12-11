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
    return (REPO / "scam" / "setup_wizard.py").read_text(encoding="utf-8")


def _models_src() -> str:
    return (REPO / "scam" / "models.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------- 06
def test_setup_persists_l4_enabled():
    src = _setup_src()
    assert 'venue["l3"]["l4"] = {"enabled": bool(l4_enabled)}' in src
    # 显式 false 受尊重：不能无条件置 True
    assert "l4_enabled = bool(venue[\"l3\"].get(\"enabled\") is True)" in src


# --------------------------------------------------------------------- 07
def test_build_provider_default_base_is_still_explicit():
    """provider 工厂本身保留默认 base（供显式配置使用），但调用方不再隐式使用。"""
    src = _models_src()
    assert 'cfg.get("base", "http://127.0.0.1:11434")' in src
