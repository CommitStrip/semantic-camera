"""VUS 运行时定位与身份校验（开发态 git / 发行态随包清单）。

设计 §4.2：VUS 必须固定身份。开发机校验 git 提交；发行包不能假设 git，
因此随包附带源码与清单（逐文件 sha256 + 提交），启动时按清单复核后才导入。

安全边界：
- 只从显式根目录或包内 _vendor 目录加载，不接受任意路径；
- 清单缺失、哈希不符、提交不符一律拒绝；
- 不联网、不自动下载、不静默回退到另一个 VUS。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

VUS_TESTED_COMMIT = "af36fa45655cc7f33f8fdb4b73ec8133e5aac418"
MANIFEST_NAME = "vus-manifest.json"
VENDOR_DIRNAME = "_vendor"


class VusContractError(RuntimeError):
    """VUS 缺失、身份不符或接口不兼容。"""


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def bundled_root():
    """发行包内 VUS 根目录。

    PyInstaller onedir 的 sys._MEIPASS 指向 _internal；构建器把 VUS 放在
    包根 _vendor（与 exe 同级，便于人工审计）。因此同时检查：
    1) exe 同级 _vendor（构建器实际布局）；
    2) _MEIPASS/_vendor（若改为随数据文件收集）。
    只接受这两种受控位置。
    """
    candidates = []
    executable = getattr(sys, "executable", None)
    if executable:
        candidates.append(Path(executable).resolve().parent / VENDOR_DIRNAME
                          / "vus")
    base = getattr(sys, "_MEIPASS", None)
    if base:
        candidates.append(Path(base) / VENDOR_DIRNAME / "vus")
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return None


def verify_bundled(root, expected_commit=VUS_TESTED_COMMIT):
    """按随包清单校验 VUS 源码；返回清单信息，失败抛 VusContractError。"""
    root = Path(root)
    manifest_path = root.parent / MANIFEST_NAME
    if not manifest_path.is_file():
        raise VusContractError("发行包缺少 VUS 清单: %s" % (manifest_path,))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VusContractError("VUS 清单不可读: %s" % (type(exc).__name__,))
    if manifest.get("commit") != expected_commit:
        raise VusContractError(
            "VUS 清单提交不符: 实际 %r，要求 %s"
            % (manifest.get("commit"), expected_commit[:12]))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise VusContractError("VUS 清单缺少文件哈希表")
    for rel, digest in files.items():
        if not isinstance(rel, str) or not rel or "/" in rel or "\\" in rel:
            raise VusContractError("VUS 清单包含非法路径: %r" % (rel,))
        if not rel.endswith(".py"):
            raise VusContractError("VUS 清单包含非源码文件: %r" % (rel,))
        target = root / rel
        if not target.is_file():
            raise VusContractError("VUS 源码缺失: %s" % (rel,))
        if _sha256(target) != digest:
            raise VusContractError("VUS 源码哈希不符: %s" % (rel,))
    return manifest


def ensure_vus_importable(expected_commit=VUS_TESTED_COMMIT):
    """确保 vus 可导入且身份可信；返回 (module, source)。

    source ∈ {"git", "bundled", "installed"}：
    - git：开发机检出，按 HEAD 校验；
    - bundled：发行包随附，按清单校验；
    - installed：已安装的 wheel，无源码身份 → 拒绝（不可证明）。
    """
    root = bundled_root()
    if root is not None:
        manifest = verify_bundled(root, expected_commit)
        parent = str(root.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        import vus
        return vus, {"kind": "bundled", "commit": manifest["commit"],
                     "root": str(root)}
    try:
        import vus
    except ImportError as exc:
        raise VusContractError("VUS 未安装：%s" % (exc,)) from None
    from .vus_adapter import vus_source_commit
    commit = vus_source_commit(vus)
    if commit is None:
        raise VusContractError(
            "VUS 不是 git 检出且无随包清单，无法证明源码身份")
    if commit != expected_commit:
        raise VusContractError(
            "VUS 源码提交不符：实际 %s，要求 %s"
            % (commit[:12], expected_commit[:12]))
    return vus, {"kind": "git", "commit": commit}
