"""构建必须注册运行时 hook，否则包内自检不存在。"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_build_registers_runtime_hook():
    source = (REPO / "packaging" / "build_win11.py").read_text(encoding="utf-8")
    assert '"--runtime-hook"' in source
    assert "runtime_hook_deps.py" in source


def test_runtime_hook_file_exists():
    assert (REPO / "packaging" / "runtime_hook_deps.py").is_file()
