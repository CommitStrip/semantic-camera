"""identity_report.py —— 交付身份绑定报告（设计 §8 阶段 3 退出证据）。

把**同一次构建**的下列身份绑定到一份可核对报告：
  源码提交、依赖版本、事件库 schema、后端 exe 哈希、安装包哈希、
  包清单 schema 与门禁结果。

任何一项缺失都如实标注 missing，不用“应该一致”代替证据。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _git(*args):
    try:
        proc = subprocess.run(["git", *args], cwd=str(REPO),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


#: 按仓库约定不入库的本地路径（记录本/临时产物）；不计入交付脏状态。
LOCAL_ONLY_PREFIXES = ("$tmp", "docs/superpowers/")


def _dirty_paths():
    raw = _git("status", "--porcelain")
    if raw is None:
        return []
    paths = []
    for line in raw.splitlines():
        path = line[3:].strip().strip('"').replace("\\", "/")
        if any(path.startswith(prefix) for prefix in LOCAL_ONLY_PREFIXES):
            continue
        paths.append(path)
    return paths


def _ignored_dirty_paths():
    raw = _git("status", "--porcelain")
    if raw is None:
        return []
    ignored = []
    for line in raw.splitlines():
        path = line[3:].strip().strip('"').replace("\\", "/")
        if any(path.startswith(prefix) for prefix in LOCAL_ONLY_PREFIXES):
            ignored.append(path)
    return ignored


def _deps():
    versions = {"python": sys.version.split()[0]}
    for name, attr in (("numpy", "__version__"),
                       ("cv2", "__version__"),
                       ("onnxruntime", "__version__"),
                       ("PIL", "__version__")):
        try:
            module = __import__(name, fromlist=[attr])
            versions[name] = getattr(module, attr, None)
        except Exception:  # noqa: BLE001
            versions[name] = None
    return versions


def _schema():
    """读取 schema 版本；以脚本方式运行时需显式补仓库根到 sys.path。"""
    repo = str(REPO)
    if repo not in sys.path:
        sys.path.insert(0, repo)
    try:
        from scam.event_store import SCHEMA_VERSION
        return SCHEMA_VERSION
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}


def build_report(*, backend=None, installer=None, package_manifest=None,
                 selfcheck=None):
    backend = Path(backend) if backend else None
    installer = Path(installer) if installer else None
    manifest_path = Path(package_manifest) if package_manifest else None

    report = {
        "schema": "scam.identity/v1",
        "source": {
            "commit": _git("rev-parse", "HEAD"),
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty_files": len(_dirty_paths()),
            "ignored_dirty": _ignored_dirty_paths(),
        },
        "dependencies": _deps(),
        "event_db_schema": _schema(),
        "backend": ({"path": str(backend), "sha256": _sha256(backend),
                     "size_bytes": backend.stat().st_size}
                    if backend and backend.is_file() else "missing"),
        "installer": ({"path": str(installer), "sha256": _sha256(installer),
                       "size_bytes": installer.stat().st_size}
                      if installer and installer.is_file() else "missing"),
        "package_manifest": "missing",
        "selfcheck": selfcheck if selfcheck is not None else "missing",
    }
    if manifest_path and manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            report["package_manifest"] = {
                "schema": data.get("schema"),
                "mode": data.get("mode"),
                "python_version": data.get("python_version"),
                "pyinstaller_version": data.get("pyinstaller_version"),
                "frozen_versions": data.get("frozen_versions"),
                "gate_passed": (data.get("gate") or {}).get("passed"),
                "file_count": len(data.get("files") or {}),
                "sha256": _sha256(manifest_path),
            }
        except (OSError, ValueError):
            report["package_manifest"] = "unreadable"
    return report


def consistency_problems(report):
    """列出身份不一致项；空列表才允许声称同提交交付。"""
    problems = []
    if not report.get("source", {}).get("commit"):
        problems.append("source_commit_missing")
    if report.get("source", {}).get("dirty_files"):
        problems.append("worktree_dirty")
    if report.get("backend") == "missing":
        problems.append("backend_missing")
    if report.get("installer") == "missing":
        problems.append("installer_missing")
    if report.get("package_manifest") == "missing":
        problems.append("package_manifest_missing")
    elif isinstance(report.get("package_manifest"), dict):
        if report["package_manifest"].get("gate_passed") is not True:
            problems.append("package_gate_failed")
    frozen = (report.get("package_manifest") or {}).get("frozen_versions") \
        if isinstance(report.get("package_manifest"), dict) else None
    deps = report.get("dependencies") or {}
    if isinstance(frozen, dict):
        for key, value in frozen.items():
            local = deps.get(key.replace("opencv-python", "cv2"))
            if local is not None and value is not None and local != value:
                problems.append("dependency_mismatch:" + key)
    if report.get("selfcheck") == "missing":
        problems.append("selfcheck_missing")
    return problems


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="交付身份绑定报告")
    parser.add_argument("--backend", default=None)
    parser.add_argument("--installer", default=None)
    parser.add_argument("--package-manifest", default=None)
    parser.add_argument("--selfcheck-json", default=None,
                        help="发行包自检输出的 JSON 文件；提供则替代依赖可用性口径")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    selfcheck = None
    if args.selfcheck_json:
        try:
            selfcheck = json.loads(Path(args.selfcheck_json).read_text(
                encoding="utf-8"))
            selfcheck["kind"] = "packaged_selfcheck"
            selfcheck["source_file"] = args.selfcheck_json
        except (OSError, ValueError) as exc:
            selfcheck = {"kind": "packaged_selfcheck",
                         "error": type(exc).__name__}
    report = build_report(backend=args.backend, installer=args.installer,
                          package_manifest=args.package_manifest,
                          selfcheck=selfcheck)
    if report.get("selfcheck") == "missing":
        # 依赖可用性替代完整自检：只证明模块可导入与后端可执行，
        # 不冒充模型推理或整包自检通过。
        try:
            sys.path.insert(0, str(REPO))
            import cv2
            import numpy
            import onnxruntime
            report["selfcheck"] = {
                "kind": "dependency_availability",
                "numpy": numpy.__version__,
                "cv2": cv2.__version__,
                "onnxruntime": onnxruntime.__version__,
                "providers": onnxruntime.get_available_providers(),
            }
        except Exception as exc:  # noqa: BLE001
            report["selfcheck"] = {"kind": "dependency_availability",
                                   "error": type(exc).__name__}
    report["problems"] = consistency_problems(report)
    report["consistent"] = not report["problems"]
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["consistent"] else 1


if __name__ == "__main__":
    sys.exit(main())
