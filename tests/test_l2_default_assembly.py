"""L2 默认装配：失败回归（先红后绿）。

上一轮的事实：最小生产配置没写 l2 段 → `_build_l2_runner` 直接返回 None
→ L2 从未推理。所以不能说"完整四层实际推理跑通"。

本轮目标：新配置缺省时**尝试装配**已有、兼容的本地 L2 runner；
显式关闭仍有效；缺模型/对象不支持时返回准确状态；不自动下载。
不要把"未写 l2 段"永久等同于用户明确关闭。
"""

from __future__ import annotations


def _venue(**extra):
    venue = {"version": "0.4", "policy_defaults": "generic",
             "cameras": [{"id": "c1", "enabled": True,
                          "source_kind": "file", "source": "x.mp4",
                          "detector": {"engine": "none"}}]}
    venue.update(extra)
    return venue


# ---- 一、缺省时尝试装配而不是永久关闭 ----

def test_missing_l2_section_is_not_treated_as_disabled():
    """未写 l2 段 ≠ 用户明确关闭：应进入"尝试装配"路径。"""
    from scam.nvr_runtime import _l2_assembly_decision
    decision, reason = _l2_assembly_decision(_venue())
    assert decision == "try", (
        "未写 l2 段应尝试装配，实际 %r（reason=%r）" % (decision, reason))


def test_explicit_disable_still_wins():
    from scam.nvr_runtime import _l2_assembly_decision
    decision, reason = _l2_assembly_decision(_venue(l2={"enabled": False}))
    assert decision == "off"
    assert reason == "explicit_disable"


def test_explicit_enable_always_tries():
    from scam.nvr_runtime import _l2_assembly_decision
    decision, _reason = _l2_assembly_decision(
        _venue(l2={"enabled": True, "backend": "relsgg"}))
    assert decision == "try"


# ---- 二、旧配置不被静默开启 ----

def test_legacy_config_does_not_auto_enable_l2():
    """旧配置（无标记）不静默装配 L2，避免悄悄新增模型加载。"""
    from scam.nvr_runtime import _l2_assembly_decision
    legacy = _venue()
    legacy.pop("policy_defaults")
    decision, reason = _l2_assembly_decision(legacy)
    assert decision == "off"
    assert "legacy" in reason


# ---- 三、不自动下载 ----

def test_assembly_does_not_trigger_download():
    """装配必须优先用本地缓存；网络下载只允许显式 allow_download。"""
    import inspect
    from scam import nvr_runtime as wc
    src = inspect.getsource(wc._build_relsgg_runner)
    assert "allow_download" in src or "local_files_only" in src, (
        "装配路径必须显式区分本地缓存与下载")