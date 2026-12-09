"""relsgg 后端装配：启用即用真实模型，缺失时明确关闭。"""

from __future__ import annotations

import scam.win11_convergence as conv


def _venue(l2):
    return {"version": "0.3",
            "cameras": [{"id": "cam1", "enabled": True,
                         "source": "synthetic", "source_kind": "file",
                         "detector": {"engine": "none"}}],
            "l2": l2}


def test_relsgg_backend_builds_runner():
    runner = conv._build_l2_runner(_venue({
        "enabled": True, "backend": "relsgg",
        "repo_id": "maelic/relsgg-vits16plus", "device": "cpu",
        "vocabulary": ["beside"], "vocabulary_id": "relsgg"}))
    assert callable(runner)


def test_relsgg_backend_not_enabled_returns_none():
    assert conv._build_l2_runner(_venue({
        "enabled": False, "backend": "relsgg"})) is None


def test_enabled_without_backend_or_paths_uses_default_relsgg():
    """第 23 轮契约：enabled=true 且未写 backend/路径 -> 默认 relsgg。

    此前这里返回 None，把“没写配置”误当成“不能装配”，
    导致新配置的 L2 被记为 disabled/no_l2_runner。
    """
    runner = conv._build_l2_runner(_venue({"enabled": True}))
    assert callable(runner)
    assert getattr(runner, "backend_kind", None) == "unlimited-svg"


def test_explicit_legacy_paths_still_win(tmp_path):
    """显式写旧式路径时，仍以它为准（不转向默认 relsgg）。"""
    runner = conv._build_l2_runner(_venue({
        "enabled": True,
        "repo_path": str(tmp_path / "no-repo"),
        "checkpoint": str(tmp_path / "no-ckpt")}))
    assert runner is None, "旧式路径缺失时应返回 None"

def test_relsgg_runner_raises_when_no_frame():
    """没有帧时必须抛 L2Unavailable，不得返回空列表冒充无关系。

    注意：这个用例需要本机存在 relsgg 包（上游克隆或已安装）；
    否则模型加载会先失败，测不到“缺帧”这条分支。缺包时跳过并说明原因，
    不能因为环境缺依赖就报成代码缺陷。
    """
    import pytest

    from scam.p3_l2 import L2Unavailable

    runner = conv._build_l2_runner(_venue({
        "enabled": True, "backend": "relsgg", "device": "cpu"}))
    try:
        runner({"frames": []})
    except L2Unavailable as exc:
        if "relsgg_missing" in str(exc):
            pytest.skip("本机没有 relsgg 包（L2 模型未安装）：" + str(exc)[:120])
        assert "l2_no_frame" in str(exc)
    else:
        raise AssertionError("缺帧时必须抛 L2Unavailable")


def test_crop_budget_defaults_without_config():
    budget = conv._crop_budget({"l2": {}})
    assert budget.max_crops_total >= 1


def test_crop_hook_none_without_l2():
    assert conv._build_crop_hook({"l2": {"enabled": False}}) is None
