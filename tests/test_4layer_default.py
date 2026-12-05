"""四层默认装配：失败回归（先红后绿）。

原计划要求：取消增强链“缺省即关闭”，新配置默认装配 L1→L2→L3→L4；
显式关闭保持有效；旧配置区分“明确关闭”与“未配置”并给迁移提示。

关键纪律：默认装配 != 无条件调用模型。缺模型/未授权/输入不适用时
各层返回对应状态，四层交接合同保留，不能整条链静默退回只有 L1。
"""

from __future__ import annotations


def _venue(**extra):
    venue = {"version": "0.4", "policy_defaults": "generic",
             "cameras": [{"id": "c1", "enabled": True,
                          "source_kind": "file", "source": "x.mp4",
                          "detector": {"engine": "none"}}]}
    venue.update(extra)
    return venue


def test_new_config_assembles_enhancement_by_default():
    """新配置（有 policy_defaults 标记）不写 enhancement 也要装配。"""
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue())
    assert built is not None, "新配置应默认装配增强链"


def test_new_config_default_is_production_not_evaluation():
    """默认装配必须是生产模式，不是 evaluation 冒充。"""
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue())
    assert getattr(built, "evaluation_only", None) is not True


def test_explicit_disable_still_works():
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue(enhancement={"enabled": False}))
    assert built is None, "显式关闭必须保持有效"


def test_legacy_config_without_marker_is_not_enabled():
    """旧配置（无标记）不静默新增云端调用/上传。"""
    from scam.win11_convergence import _build_enhancement
    legacy = _venue()
    legacy.pop("policy_defaults")
    built = _build_enhancement(legacy)
    assert built is None, "旧配置不应被静默开启增强链"


def test_missing_model_keeps_layers_with_status():
    """缺模型：装配成功但各层报 skipped_unavailable，不退回只有 L1。"""
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue(l3={"enabled": True}))
    assert built is not None, "缺模型不应导致整条链不装配"


def test_evidence_gate_does_not_block_assembly():
    """门禁应约束正式发布，不应阻断装配。"""
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue())
    assert built is not None, "无证据时仍应装配（门禁管发布）"


def test_no_evidence_marks_l4_publish_gated():
    """无证据时 L4 应标注为未通过发布门禁，而不是假装通过。"""
    from scam.win11_convergence import _build_enhancement
    built = _build_enhancement(_venue())
    assert getattr(built, "publish_gated", None) is True