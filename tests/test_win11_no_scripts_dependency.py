"""B1.1 回归：生产包不得依赖仓库 `scripts/` 目录。

背景：`scam/win11_l2_runtime.py` 曾 `from scripts.win11_source_frame_capture
import ...`，而该文件被 `.git/info/exclude` 屏蔽、不在版本库中；干净
checkout / 安装后该 import 必然失败，异常被吞后只留下一个丢弃计数
（功能静默失效，本机能过、干净环境必挂）。

本测试把该约束固化为静态检查：`scam/**/*.py` 不得 import `scripts`。
"""

from __future__ import annotations

import ast
import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]
SCAM = REPO / "scam"


def _iter_scam_modules():
    for path in sorted(SCAM.rglob("*.py")):
        yield path, path.read_text(encoding="utf-8", errors="replace")


def _imported_roots(source: str) -> set[str]:
    roots: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_production_package_never_imports_repo_scripts():
    offenders = []
    for path, source in _iter_scam_modules():
        if "scripts" in _imported_roots(source):
            offenders.append(str(path.relative_to(REPO)))
    assert not offenders, (
        "生产包不得 import scripts/（该目录未纳入版本库）："
        + ", ".join(offenders))


def test_source_capture_lives_in_package_and_is_importable():
    module = SCAM / "win11_source_capture.py"
    assert module.is_file(), "运行时实现应位于 scam/win11_source_capture.py"
    roots = _imported_roots(module.read_text(encoding="utf-8"))
    assert "scripts" not in roots
    # 运行时钩子必须从包内导入（不再走 scripts）
    runtime = (SCAM / "win11_l2_runtime.py").read_text(encoding="utf-8")
    assert "from .win11_source_capture import" in runtime
    assert "from scripts.win11_source_frame_capture import" not in runtime


def test_scripts_module_reexports_same_objects():
    """scripts 侧若存在，必须反向导入同一对象（避免两份实现漂移）。

    `scripts/` 是本地验收工具、**未纳入版本库**；干净 checkout 中不存在时
    本测试跳过——测试本身不得依赖未跟踪文件。
    """
    import importlib.util

    import pytest

    script = REPO / "scripts" / "win11_source_frame_capture.py"
    if not script.is_file():
        pytest.skip("local scripts/ acceptance tool is not tracked in git")

    spec = importlib.util.spec_from_file_location("c_b11_sfc", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    import scam.win11_source_capture as runtime

    for name in ("encode_png_bgr", "build_source_frame_bindings",
                 "dispatch_source_frame_capture"):
        assert getattr(module, name) is getattr(runtime, name), name
