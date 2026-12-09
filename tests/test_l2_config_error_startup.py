"""配置错误的启动处理：L2ConfigError 必须在启动边界被受控处理。

两个缺陷（p25 复核）：
1. L2ConfigError 从 build_runtime -> _build_enhancement 抛出后，
   run_from_config 与工作台 main 都没有捕获 -> 未处理异常堆栈。
2. backend="legacy" 但没给 repo_path/checkpoint 时，会掉进默认
   relsgg 分支 -> 静默换后端。

要求：明确报告字段/错误值/修正方式，受控返回失败；
不得输出未处理堆栈、不得静默禁用 L2、不得自动换后端。
"""

from __future__ import annotations

import json

import pytest


def _venue(**extra):
    v = {"version": "0.4", "policy_defaults": "generic",
         "cameras": [{"id": "c1", "enabled": True, "source": "x.mp4",
                      "source_kind": "file",
                      "detector": {"engine": "none"}}]}
    v.update(extra)
    return v


def _write_config(tmp_path, payload):
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload, ensure_ascii=False),
                    encoding="utf-8")
    return str(path)


# ---- 缺陷 2：legacy 缺路径必须报配置不完整 ----

def test_backend_legacy_without_paths_is_config_error():
    """显式 backend=legacy 但没给路径：配置错误，不得回落 RelSGG。"""
    from scam import win11_convergence as wc
    with pytest.raises(wc.L2ConfigError) as info:
        wc._build_l2_runner(_venue(l2={"enabled": True,
                                       "backend": "legacy"}))
    assert "legacy" in str(info.value)


def test_backend_legacy_with_only_repo_path_uses_legacy_branch():
    """只给 repo_path：走旧式分支并因不成对返回 None（既有兼容语义）。"""
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={"enabled": True,
                                          "backend": "legacy",
                                          "repo_path": "/nope/repo"})) is None


def test_backend_legacy_with_only_checkpoint_uses_legacy_branch():
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={"enabled": True,
                                          "backend": "legacy",
                                          "checkpoint": "/nope/c.pth"})) is None


def test_backend_legacy_error_lists_field_and_hint():
    """错误信息要带字段名与修正方式，不能只说一句失败。"""
    from scam import win11_convergence as wc
    with pytest.raises(wc.L2ConfigError) as info:
        wc._build_l2_runner(_venue(l2={"enabled": True,
                                       "backend": "legacy"}))
    text = str(info.value)
    assert "l2.backend" in text
    assert "repo_path" in text and "checkpoint" in text


def test_backend_legacy_with_paths_still_builds(tmp_path):
    """成对旧式路径仍优先，走 legacy 后端（既有契约不变）。"""
    from scam import win11_convergence as wc
    repo = tmp_path / "repo"
    ckpt = tmp_path / "ckpt.pth"
    repo.mkdir()
    ckpt.write_bytes(b"x")
    runner = wc._build_l2_runner(_venue(l2={
        "enabled": True, "backend": "legacy",
        "repo_path": str(repo), "checkpoint": str(ckpt)}))
    assert getattr(runner, "backend_kind", None) == "legacy"


def test_default_is_off_and_explicit_enable_still_relsgg():
    """默认关闭；显式开启仍走 relsgg（后端选择未被默认值改动）。"""
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue()) is None
    runner = wc._build_l2_runner(_venue(l2={"enabled": True}))
    assert getattr(runner, "backend_kind", None) == "unlimited-svg"


def test_explicit_disable_still_off():
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={"enabled": False})) is None


def test_legacy_config_compat():
    from scam import win11_convergence as wc
    legacy = _venue()
    legacy.pop("policy_defaults")
    assert wc._build_l2_runner(legacy) is None


# ---- 缺陷 1：启动边界必须受控处理 ----

def test_run_from_config_reports_config_error_without_traceback(tmp_path):
    """run_from_config 遇到 L2ConfigError 应受控失败并说明字段。"""
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "onnx"}))
    with pytest.raises(wc.L2ConfigError) as info:
        wc.run_from_config(cfg, event_db=str(tmp_path / "events-v3.db"))
    text = str(info.value)
    assert "onnx" in text, "必须报出错误值"
    assert "l2.backend" in text, "必须报出字段名"


def test_run_from_config_error_is_controlled_not_generic(tmp_path):
    """失败类型必须是可识别的配置错误，而不是裸 ValueError/Exception。"""
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "bogus"}))
    try:
        wc.run_from_config(cfg, event_db=str(tmp_path / "e.db"))
    except wc.L2ConfigError:
        pass
    except Exception as exc:
        pytest.fail("应抛 L2ConfigError，实际 %s: %s"
                    % (type(exc).__name__, exc))
    else:
        pytest.fail("应抛 L2ConfigError，实际成功")


def test_run_from_config_legacy_missing_paths_is_config_error(tmp_path):
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "legacy"}))
    with pytest.raises(wc.L2ConfigError) as info:
        wc.run_from_config(cfg, event_db=str(tmp_path / "e.db"))
    assert "checkpoint" in str(info.value)


def test_main_reports_config_error_without_traceback(tmp_path):
    """工作台 main 路径同样要受控失败。"""
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "onnx"}))
    code = wc.main(["--config", cfg, "--db", str(tmp_path / "e.db"),
                    "--no-workbench", "--seconds", "0.01"])
    assert code != 0, "配置错误时不得返回成功"


def test_main_config_error_message_mentions_field(tmp_path, capsys):
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "onnx"}))
    wc.main(["--config", cfg, "--db", str(tmp_path / "e.db"),
             "--no-workbench", "--seconds", "0.01"])
    captured = capsys.readouterr()
    combined = (captured.out or "") + (captured.err or "")
    assert "onnx" in combined, "输出必须包含错误值"
    assert "l2.backend" in combined or "backend" in combined
    assert "Traceback" not in combined, "不得输出未处理异常堆栈"


def test_main_config_error_does_not_silently_disable_l2(tmp_path, capsys):
    """不得把配置错误降级成“L2 静默关闭”。"""
    from scam import win11_convergence as wc
    cfg = _write_config(tmp_path, _venue(
        l2={"enabled": True, "backend": "onnx"}))
    code = wc.main(["--config", cfg, "--db", str(tmp_path / "e.db"),
                    "--no-workbench", "--seconds", "0.01"])
    captured = capsys.readouterr()
    combined = (captured.out or "") + (captured.err or "")
    assert code != 0
    assert "保持关闭" not in combined