"""交付前核查：收敛链不得依赖旧重型调度，且不得误删在用的模块。

方案 §P5 第 3 条要求移除"无人调用的第二代重型调度死代码
（win11_l2_runtime.py 等）"。实际核查结果与之不符：

- `win11_l2_runtime` 被 **Linux NVR 入口**（`scam/nvr.py`）使用；
- Win11 收敛链（`win11_convergence`）**完全不引用它**。

两个产品共用一个 `scam/` 包，删掉会直接打断 Linux NVR。
因此正确的约束是"**收敛链不依赖旧调度**"，而不是"删掉这个文件"。

本模块把这条约束固化为测试，防止将来又把旧链接回来。
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCAM = REPO / "scam"

#: 收敛链的入口模块（Win11 唯一生产入口 + 其直接装配面）。
CONVERGENCE_ENTRIES = (
    "win11_convergence",
    "understanding_worker",
    "event_store",
    "event_projector",
)

#: 旧重型调度与旧事件进度模块：收敛链**不得**依赖。
LEGACY_MODULES = (
    "win11_l2_runtime",
    "win11_event_progress",
    "win11_pipeline",
    "win11_event_materials",
)


def _relative_imports(path):
    """该文件的同包相对导入名（只取顶层模块名）。

    **跳过函数体内的导入**：`--legacy` 对照开关里的延迟导入不参与
    默认链，把它算进来会把整条 Linux NVR 链拉进闭包（已实测）。
    """
    text = path.read_text(encoding="utf-8", errors="ignore")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    found = set()

    def _collect(nodes):
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue                   # 函数体内的延迟导入不算依赖
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                if node.module:
                    found.add(node.module.split(".")[0])
                else:
                    for alias in node.names:
                        found.add(alias.name.split(".")[0])
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                      ast.ClassDef)):
                    continue
                _collect([child])

    _collect(tree.body)
    return found


def _closure(entries):
    """从入口出发的相对导入闭包。"""
    seen = set()
    stack = list(entries)
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        path = SCAM / (name + ".py")
        if not path.is_file():
            continue
        seen.add(name)
        for dep in _relative_imports(path):
            if dep not in seen:
                stack.append(dep)
    return seen


def test_convergence_closure_excludes_legacy_schedulers():
    """收敛链的相对导入闭包里不得出现旧重型调度模块。"""
    closure = _closure(CONVERGENCE_ENTRIES)
    assert closure, "闭包为空说明入口模块没找到"
    offenders = sorted(set(LEGACY_MODULES) & closure)
    assert offenders == [], (
        "收敛链又依赖回旧调度了：%s" % (offenders,))


def test_legacy_modules_still_exist_for_legacy_runtime():
    """旧调度模块**必须保留**：`--legacy` 运行时仍在用。"""
    nvr = SCAM / "nvr.py"
    assert nvr.is_file()
    text = nvr.read_text(encoding="utf-8", errors="ignore")
    assert "win11_l2_runtime" in text, (
        "若 --legacy 运行时已不再使用旧调度，才可以考虑移除；"
        "当前仍在使用，删除会打断 --legacy 入口")


def test_win11_entry_does_not_import_legacy():
    """Win11 收敛入口自身不得出现旧模块引用。"""
    entry = SCAM / "win11_convergence.py"
    assert entry.is_file()
    text = entry.read_text(encoding="utf-8", errors="ignore")
    for name in LEGACY_MODULES:
        assert name not in text, "Win11 收敛入口引用了旧模块：" + name


def test_all_scam_modules_are_reachable_or_documented():
    """不存在"既无引用、也非 CLI 入口"的模块。

    CLI 工具（如 discover）没有代码引用是正常的，允许保留；
    这里只保证没有既不被导入、也不带 `__main__` 的孤立文件。
    """
    orphans = []
    for path in SCAM.glob("*.py"):
        name = path.stem
        if name.startswith("_"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "__main__" in text:
            continue                     # 独立 CLI，允许无引用
        referenced = False
        # 引用可能来自同包，也可能来自脚本与测试；两处都要看，
        # 否则会把实际在用的模块误判成孤立文件。
        search_roots = (SCAM, REPO / "scripts", REPO / "tests",
                        REPO / "packaging")
        for root in search_roots:
            if not root.is_dir():
                continue
            for other in root.rglob("*.py"):
                if other.resolve() == path.resolve():
                    continue
                other_text = other.read_text(encoding="utf-8",
                                             errors="ignore")
                if name in other_text:
                    referenced = True
                    break
            if referenced:
                break
        if not referenced:
            orphans.append(name)
    assert orphans == [], "存在既无引用也无 CLI 入口的孤立模块：%s" % (orphans,)
