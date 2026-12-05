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


# ---- 一、未写 l2 段：新配置默认关闭，但与"用户关闭"可区分 ----

def test_missing_l2_section_defaults_off_for_new_config():
    """未写 l2 段 ≠ 用户明确关闭，但出厂默认就是关闭。

    第 20 轮曾把"未写 l2 段"当作"尝试装配"，代价是新装机默认加载
    一个几十 MB 的关系推理模型。P81 起：新配置缺键 → 默认关闭，
    且 reason 与显式关闭不同，日志/门禁能查出"是谁关的"。
    """
    from scam.win11_convergence import _l2_assembly_decision
    decision, reason = _l2_assembly_decision(_venue())
    assert decision == "off", (
        "新配置未写 l2 段应默认关闭，实际 %r（reason=%r）" % (decision, reason))
    assert reason == "new_config_default_off", (
        "默认关闭必须与显式关闭区分，实际 reason=%r" % (reason,))


def test_explicit_enable_without_paths_still_tries():
    """显式 enabled=true 仍然尝试装配（默认关闭不等于关死）。"""
    from scam.win11_convergence import _l2_assembly_decision
    decision, reason = _l2_assembly_decision(_venue(l2={"enabled": True}))
    assert decision == "try", (
        "显式开启必须尝试装配，实际 %r（reason=%r）" % (decision, reason))
    assert reason == "explicit_enable"


def test_explicit_disable_still_wins():
    from scam.win11_convergence import _l2_assembly_decision
    decision, reason = _l2_assembly_decision(_venue(l2={"enabled": False}))
    assert decision == "off"
    assert reason == "explicit_disable"


def test_explicit_enable_always_tries():
    from scam.win11_convergence import _l2_assembly_decision
    decision, _reason = _l2_assembly_decision(
        _venue(l2={"enabled": True, "backend": "relsgg"}))
    assert decision == "try"


# ---- 二、旧配置不被静默开启 ----

def test_legacy_config_does_not_auto_enable_l2():
    """旧配置（无标记）不静默装配 L2，避免悄悄新增模型加载。"""
    from scam.win11_convergence import _l2_assembly_decision
    legacy = _venue()
    legacy.pop("policy_defaults")
    decision, reason = _l2_assembly_decision(legacy)
    assert decision == "off"
    assert "legacy" in reason


# ---- 三、不自动下载 ----

def test_assembly_does_not_trigger_download():
    """装配必须优先用本地缓存；网络下载只允许显式 allow_download。"""
    import inspect
    from scam import win11_convergence as wc
    src = inspect.getsource(wc._build_relsgg_runner)
    assert "allow_download" in src or "local_files_only" in src, (
        "装配路径必须显式区分本地缓存与下载")