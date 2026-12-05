"""B1 回归：安装器 staging 装配（`scripts/stage_win11_candidate.py`）。

背景：`dotnet publish` 产出 `SemanticCamera.Desktop.exe`，而安装器合同要求
`语义摄像头.exe`。缺这一步时 `iscc` 会在编译期 `#error` 失败（G3 是手工补的，
本脚本把它固化为可复现步骤）。测试全部用临时小树，不编译、不打包、不执行产物。
"""

from __future__ import annotations

import importlib.util
import pathlib

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "stage_win11_candidate.py"


def _load():
    spec = importlib.util.spec_from_file_location("c_stage", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _publish(root: pathlib.Path) -> pathlib.Path:
    root.mkdir(parents=True)
    (root / "SemanticCamera.Desktop.exe").write_bytes(b"MZ-apphost")
    (root / "SemanticCamera.Desktop.dll").write_bytes(b"assembly")
    (root / "SemanticCamera.Desktop.deps.json").write_text("{}", encoding="utf-8")
    (root / "SemanticCamera.Desktop.runtimeconfig.json").write_text(
        "{}", encoding="utf-8")
    (root / "Microsoft.Web.WebView2.Core.dll").write_bytes(b"wv2")
    return root


def _backend(root: pathlib.Path) -> pathlib.Path:
    root.mkdir(parents=True)
    (root / "semantic-camera-backend.exe").write_bytes(b"MZ-backend")
    (root / "_internal").mkdir()
    (root / "_internal" / "base_library.zip").write_bytes(b"zip")
    return root


def test_stages_with_launch_name_and_keeps_assembly(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    back = _backend(tmp_path / "back")
    out = tmp_path / "stage"
    result = stage.stage(publish=pub, backend=back, out=out)

    assert (out / "语义摄像头.exe").is_file()
    assert (out / "SemanticCamera.Desktop.dll").is_file()
    assert (out / "SemanticCamera.Desktop.deps.json").is_file()
    assert (out / "backend" / "semantic-camera-backend.exe").is_file()
    assert (out / "backend" / "_internal" / "base_library.zip").is_file()
    assert result["launch_exe"] == "语义摄像头.exe"
    assert result["assembly"] == "SemanticCamera.Desktop.dll"
    assert not (out / "SemanticCamera.Desktop.exe").exists()


def test_rejects_existing_out(tmp_path):
    stage = _load()
    pub, back = _publish(tmp_path / "pub"), _backend(tmp_path / "back")
    out = tmp_path / "stage"
    out.mkdir()
    with pytest.raises(stage.StageError) as exc:
        stage.stage(publish=pub, backend=back, out=out)
    assert "out_exists" in str(exc.value)


def test_rejects_missing_apphost_or_backend(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    (pub / "SemanticCamera.Desktop.exe").unlink()
    back = _backend(tmp_path / "back")
    with pytest.raises(stage.StageError) as exc:
        stage.stage(publish=pub, backend=back, out=tmp_path / "s1")
    assert "publish_apphost_missing" in str(exc.value)

    pub2 = _publish(tmp_path / "pub2")
    back2 = _backend(tmp_path / "back2")
    (back2 / "semantic-camera-backend.exe").unlink()
    with pytest.raises(stage.StageError) as exc2:
        stage.stage(publish=pub2, backend=back2, out=tmp_path / "s2")
    assert "backend_exe_missing" in str(exc2.value)


def test_privacy_gate_blocks_webview2_user_data(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    profile = pub / "SemanticCamera.Desktop.exe.WebView2" / "EBWebView"
    profile.mkdir(parents=True)
    (profile / "Cookies").write_bytes(b"cookie")
    back = _backend(tmp_path / "back")
    out = tmp_path / "stage"
    # 隐私目录被整目录跳过，不进入 staging
    stage.stage(publish=pub, backend=back, out=out)
    assert not (out / "SemanticCamera.Desktop.exe.WebView2").exists()


def test_privacy_gate_blocks_sensitive_files_at_root(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    (pub / "app.log").write_text("log", encoding="utf-8")
    back = _backend(tmp_path / "back")
    with pytest.raises(stage.StageError) as exc:
        stage.stage(publish=pub, backend=back, out=tmp_path / "stage")
    assert "privacy_gate_hit" in str(exc.value)


def test_rejects_nested_paths(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    back = _backend(tmp_path / "back")
    with pytest.raises(stage.StageError) as exc:
        stage.stage(publish=pub, backend=back, out=pub / "stage")
    assert "nested_paths" in str(exc.value)


def test_cli_returns_nonzero_on_error(tmp_path):
    stage = _load()
    rc = stage.main(["--publish", str(tmp_path / "nope"),
                     "--backend", str(tmp_path / "nope2"),
                     "--out", str(tmp_path / "s")])
    assert rc == 1


def test_stdlib_cookies_module_is_not_treated_as_user_data(tmp_path):
    """`_deps/http/cookies.py` 是 Python 标准库，绝不能当浏览器 Cookies 拒绝。"""
    stage = _load()
    pub = _publish(tmp_path / "pub")
    back = _backend(tmp_path / "back")
    stdlib = back / "_deps" / "http"
    stdlib.mkdir(parents=True)
    (stdlib / "cookies.py").write_text("# stdlib", encoding="utf-8")
    out = tmp_path / "stage"
    stage.stage(publish=pub, backend=back, out=out)
    assert (out / "backend" / "_deps" / "http" / "cookies.py").is_file()


def test_webview2_profile_dirs_are_skipped_entirely(tmp_path):
    stage = _load()
    pub = _publish(tmp_path / "pub")
    for sub in ("EBWebView/Default/Local Storage", "EBWebView/Crashpad"):
        d = pub / "SemanticCamera.Desktop.exe.WebView2" / sub
        d.mkdir(parents=True)
        (d / "data.bin").write_bytes(b"x")
    back = _backend(tmp_path / "back")
    out = tmp_path / "stage"
    stage.stage(publish=pub, backend=back, out=out)
    assert not any(p.name == "SemanticCamera.Desktop.exe.WebView2"
                   for p in out.rglob("*"))
