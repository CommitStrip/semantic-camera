"""UTF-8 子进程与文本 IO 契约（中文 Windows 不得按 GBK 解码）。

背景：中文 Windows 的默认代码页是 GBK（cp936）。子进程若只给
``text=True`` 而不指定编码，``subprocess`` 会按本地代码页解码子进程输出；
子进程一旦打印中文（例如 argparse 的中文错误提示），调用方就会抛
``UnicodeDecodeError: 'gbk' codec can't decode ...``。

本文件用三类测试守住这条约定：

1. 触发点回归：真实跑一次 ``scripts/migrate_evidence_blobs.py`` 的拒绝
   删除路径（它打印中文），断言输出可按 UTF-8 解码且语义正确；
2. 静态契约：用 ``ast`` 扫描 ``subprocess.*`` 调用——文本模式必须显式写
   ``encoding="utf-8"`` 与 ``errors="replace"``；Python 子进程的 ``env``
   必须带 ``PYTHONUTF8``（二进制模式不在此列）；
3. 自检：本文件自己的子进程调用同样显式使用 ``encoding="utf-8"``。
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: 静态扫描的根目录（仓库内所有会被用户/CI 执行的 Python 代码）。
SCAN_ROOTS = ("scam", "scripts", "packaging", "tests")

#: 显式白名单，且必须给出原因。当前为空：``scam/server.py`` 也没有任何
#: ``subprocess`` 调用（由下方测试直接核对），因此无需豁免。
SCAN_WHITELIST: dict[str, str] = {}

SUBPROCESS_FUNCS = {"run", "Popen", "check_output", "check_call", "call"}


# ---------------------------------------------------------------------------
# 触发点回归
# ---------------------------------------------------------------------------

def _utf8_env() -> dict[str, str]:
    """子进程环境：保留原环境（PATH/SYSTEMROOT 等），叠加 UTF-8 模式。"""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _refuse_argv(storage: Path) -> list[str]:
    """拒绝删除路径：``--delete-originals`` 未配 ``--apply``，argparse 报中文错。"""
    script = REPO / "scripts" / "migrate_evidence_blobs.py"
    return [sys.executable, str(script), "--storage", str(storage),
            "--delete-originals"]


def test_migrate_script_refusal_output_is_utf8_decodable(tmp_path):
    """触发点回归：子进程中文报错必须能按 UTF-8 解码（不抛 UnicodeDecodeError）。"""
    storage = tmp_path / "storage"
    storage.mkdir()
    completed = subprocess.run(
        _refuse_argv(storage),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_utf8_env(),
        timeout=120,
    )
    assert completed.returncode != 0, "该路径必须拒绝执行"
    # 文本模式已解码：能走到这里就说明没有 gbk 解码异常。
    assert "--delete-originals" in completed.stderr
    assert "必须与" in completed.stderr, completed.stderr
    # 解码结果可再编码回 UTF-8，且不含替换字符（说明不是"勉强解开"的乱码）。
    for stream in (completed.stdout, completed.stderr):
        assert "\ufffd" not in stream, "输出出现替换字符，编码仍不一致"
        stream.encode("utf-8")


def test_migrate_script_raw_bytes_are_really_utf8(tmp_path):
    """同一路径的原始字节必须就是 UTF-8：排除"碰巧能解码"的假绿。"""
    storage = tmp_path / "storage"
    storage.mkdir()
    completed = subprocess.run(
        _refuse_argv(storage),
        capture_output=True,
        env=_utf8_env(),
        timeout=120,
    )
    assert completed.returncode != 0
    stderr = completed.stderr.decode("utf-8")
    assert "必须与" in stderr, stderr


def test_migrate_script_help_is_utf8(tmp_path):
    """``--help`` 输出中文说明，同样必须能按 UTF-8 解码。"""
    script = REPO / "scripts" / "migrate_evidence_blobs.py"
    completed = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_utf8_env(),
        timeout=120,
    )
    assert completed.returncode == 0
    assert "证据去重迁移" in completed.stdout, completed.stdout


# ---------------------------------------------------------------------------
# 静态契约
# ---------------------------------------------------------------------------

def _iter_target_files():
    for root in SCAN_ROOTS:
        base = REPO / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if rel in SCAN_WHITELIST:
                continue
            yield rel, path


def _keyword(call: ast.Call, name: str):
    for item in call.keywords:
        if item.arg == name:
            return item.value
    return None


def _const(node) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    return None


def _is_text_mode(call: ast.Call) -> bool:
    """是否会把子进程输出解码成文本（二进制模式返回 False）。"""
    if _keyword(call, "encoding") is not None or \
            _keyword(call, "errors") is not None:
        return True
    for key in ("text", "universal_newlines"):
        value = _keyword(call, key)
        if isinstance(value, ast.Constant) and value.value:
            return True
    return False


def _is_python_child(argv) -> bool:
    """命令是否在跑 Python（sys.executable / *.py / python*）。"""
    if not isinstance(argv, (ast.List, ast.Tuple)) or not argv.elts:
        return False
    joined = " ".join(ast.unparse(item) for item in argv.elts)
    if "sys.executable" in joined:
        return True
    for item in argv.elts:
        text = _const(item)
        if isinstance(text, str):
            name = os.path.basename(text).lower()
            if name.endswith(".py") or name.startswith("python"):
                return True
    return False


def _env_carries_pythonutf8(env, module: ast.AST) -> bool:
    """env 表达式（或同名变量/辅助函数）是否把 ``PYTHONUTF8`` 放进子进程环境。"""
    if env is None:
        return False
    if "PYTHONUTF8" in ast.unparse(env):
        return True
    if isinstance(env, ast.Call):
        # env=_utf8_env()：追到该辅助函数的定义体，确认它设置 PYTHONUTF8。
        name = ast.unparse(env.func)
        for node in ast.walk(module):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and \
                    node.name == name:
                return "PYTHONUTF8" in ast.unparse(node)
        return False
    if not isinstance(env, ast.Name):
        return False
    name = env.id
    for node in ast.walk(module):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
            keys = [key.value for key in node.value.keys
                    if isinstance(key, ast.Constant)]
            if "PYTHONUTF8" in keys and any(
                    isinstance(target, ast.Name) and target.id == name
                    for target in node.targets):
                return True
        if isinstance(node, ast.Subscript) and \
                isinstance(node.ctx, ast.Store) and \
                isinstance(node.value, ast.Name) and node.value.id == name and \
                isinstance(node.slice, ast.Constant) and \
                node.slice.value == "PYTHONUTF8":
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr in ("update", "setdefault") \
                and isinstance(node.func.value, ast.Name) \
                and node.func.value.id == name \
                and "PYTHONUTF8" in ast.unparse(node):
            return True
    return False


def _subprocess_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in SUBPROCESS_FUNCS:
            continue
        if not (isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"):
            continue
        yield node


def _scan_contract_violations():
    """返回 (文本模式缺编码, Python 子进程缺 PYTHONUTF8) 两组违规描述。"""
    text_problems: list[str] = []
    env_problems: list[str] = []
    for rel, path in _iter_target_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for call in _subprocess_calls(tree):
            label = "%s:%d subprocess.%s" % (rel, call.lineno,
                                             call.func.attr)
            if _is_text_mode(call):
                if _const(_keyword(call, "encoding")) != "utf-8":
                    text_problems.append(
                        label + ' 文本模式缺少 encoding="utf-8"')
                if _const(_keyword(call, "errors")) != "replace":
                    text_problems.append(
                        label + ' 文本模式缺少 errors="replace"')
            argv = call.args[0] if call.args else _keyword(call, "args")
            if not _is_python_child(argv):
                continue
            if not _env_carries_pythonutf8(_keyword(call, "env"), tree):
                env_problems.append(
                    label + ' Python 子进程的 env 未设置 PYTHONUTF8')
    return text_problems, env_problems


def test_text_mode_subprocesses_declare_utf8():
    """所有文本模式 subprocess 调用都显式声明 UTF-8 与替换策略。"""
    text_problems, _ = _scan_contract_violations()
    assert text_problems == [], "子进程文本解码契约被破坏：\n" + \
        "\n".join(text_problems)


def test_python_subprocesses_force_utf8_env():
    """所有 Python 子进程都在 env 里带 PYTHONUTF8（避免子进程按 GBK 输出）。"""
    _, env_problems = _scan_contract_violations()
    assert env_problems == [], "Python 子进程 UTF-8 环境契约被破坏：\n" + \
        "\n".join(env_problems)


def test_whitelist_is_minimal_and_reasoned():
    """白名单必须短且有原因；当前应为空。"""
    for rel, reason in SCAN_WHITELIST.items():
        assert reason.strip(), rel + " 的白名单原因不能为空"
    assert SCAN_WHITELIST == {}, "新增豁免需写明原因并保持最小"
    server = REPO / "scam" / "server.py"
    assert "subprocess." not in server.read_text(encoding="utf-8"), \
        "scam/server.py 出现 subprocess 调用，需重新评估白名单"


# ---------------------------------------------------------------------------
# 自检：本文件自己起子进程时同样显式指定 UTF-8
# ---------------------------------------------------------------------------

def test_this_file_starts_subprocesses_with_explicit_utf8():
    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = list(_subprocess_calls(tree))
    assert calls, "本文件应至少有一次真实子进程调用（触发点回归）"
    text_calls = [call for call in calls if _is_text_mode(call)]
    assert text_calls, "触发点回归必须走文本模式"
    for call in text_calls:
        assert _const(_keyword(call, "encoding")) == "utf-8", \
            "第 %d 行缺少 encoding=\"utf-8\"" % call.lineno
        assert _const(_keyword(call, "errors")) == "replace", \
            "第 %d 行缺少 errors=\"replace\"" % call.lineno
    # 唯一的二进制调用用来核对"原始字节就是 UTF-8"，它不解码，故不需要 encoding。
    binary_calls = [call for call in calls if not _is_text_mode(call)]
    for call in binary_calls:
        assert _keyword(call, "encoding") is None, \
            "二进制调用不应指定 encoding（第 %d 行）" % call.lineno
