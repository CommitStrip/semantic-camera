"""Windows 桌面候选装配：publish 产物 + 后端 → 安装器可用的 staging 目录。

为什么需要这一步
----------------
`dotnet publish` 产出的是 **`SemanticCamera.Desktop.exe`**（程序集名），而安装器
合同（`packaging/windows/semantic-camera.iss`）要求 AppSource 内是
**`语义摄像头.exe`** 且后端位于 `backend\\semantic-camera-backend.exe`。
缺这一步时 `iscc` 会在编译期 `#error` 直接失败。

本脚本只做**确定性复制与改名**，不编译、不打包、不执行任何产物：
* 壳 publish 目录完整复制到 staging 根；apphost 复制为 `语义摄像头.exe`，
  **保留** `SemanticCamera.Desktop.dll` / `.deps.json` / `.runtimeconfig.json` 原名；
* 后端目录完整复制到 `staging/backend/`；
* 拒绝：staging 已存在、源目录缺失、源/目标互相嵌套、源含重解析点、
  大小写冲突、WebView2 用户数据残留（隐私闸）。

用法::

    python scripts/stage_win11_candidate.py \
        --publish desktop/win11/bin/Release/net8.0-windows/publish \
        --backend <后端目录> --out <staging 目录>
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import stat
import sys

SHELL_APPHOST = "SemanticCamera.Desktop.exe"
LAUNCH_NAME = "语义摄像头.exe"
SHELL_ASSEMBLY = "SemanticCamera.Desktop.dll"
BACKEND_SUBDIR = "backend"
BACKEND_EXE = "semantic-camera-backend.exe"

# 隐私闸：按**路径结构**判定（不能裸匹配关键词——`_deps/http/cookies.py`
# 是 Python 标准库、`cookies` 出现在模块名里属合法依赖）。
PRIVACY_DIR_TOKENS = ("ebwebview", "crashpad", "gpucache", "code cache",
                      "service worker", "local storage", "session storage",
                      "browsermetrics", "autofill")
PRIVACY_FILE_NAMES = {"cookies", "cookies-journal", "history", "login data",
                      "web data", "preferences", "network persistent state"}
PRIVACY_SUFFIXES = (".pma", ".log", ".db", ".db-wal", ".db-shm", ".ldb")
PRIVACY_DIRS = {"SemanticCamera.Desktop.exe.WebView2", "webview2", ".mimosa"}


class StageError(RuntimeError):
    pass


def _is_reparse(path: pathlib.Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True                      # fail-closed：lstat 失败视为重解析点
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _check_privacy(rel: str) -> None:
    """按路径结构判定敏感文件（不裸匹配关键词）。

    WebView2 用户数据（Cookies/Autofill/Local Storage/…）**只出现在**浏览器
    配置目录下，因此：
    - 目录段命中 `PRIVACY_DIR_TOKENS` ⇒ 拒绝；
    - 扩展名命中 `PRIVACY_SUFFIXES`（日志/数据库/LevelDB）⇒ 拒绝。
    **不做文件名裸匹配**：`_deps/http/cookies.py` 是 Python 标准库，
    文件名 `cookies` 与浏览器 `Cookies` 同名但语义完全不同（早期实现
    曾误伤它，属真实缺陷）。
    """
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if not parts:
        return
    for segment in parts[:-1]:
        if segment.lower() in PRIVACY_DIR_TOKENS:
            raise StageError("privacy_gate_hit:" + rel)
    name = parts[-1].lower()
    if name.endswith(PRIVACY_SUFFIXES):
        raise StageError("privacy_gate_hit:" + rel)


def _walk_files(root: pathlib.Path) -> list[pathlib.Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = pathlib.Path(dirpath)
        dirnames[:] = [d for d in dirnames if d not in PRIVACY_DIRS]
        for name in filenames:
            path = base / name
            if _is_reparse(path):
                raise StageError("reparse_point:" + str(path))
            out.append(path)
    return out


def stage(*, publish, backend, out) -> dict:
    pub = pathlib.Path(publish).resolve()
    back = pathlib.Path(backend).resolve()
    dest = pathlib.Path(out).resolve()

    if not pub.is_dir():
        raise StageError("publish_missing:" + str(pub))
    if not back.is_dir():
        raise StageError("backend_missing:" + str(back))
    if not (pub / SHELL_APPHOST).is_file():
        raise StageError("publish_apphost_missing:" + SHELL_APPHOST)
    if not (back / BACKEND_EXE).is_file():
        raise StageError("backend_exe_missing:" + BACKEND_EXE)
    if dest.exists():
        raise StageError("out_exists:" + str(dest))
    for child, parent in ((dest, pub), (dest, back), (pub, dest), (back, dest)):
        if child == parent or parent in child.parents:
            raise StageError("nested_paths:" + str(child))
    if _is_reparse(pub) or _is_reparse(back):
        raise StageError("source_reparse_point")

    # 阶段一：全量校验（零写入）
    plan: list[tuple[pathlib.Path, str]] = []
    seen: set[str] = set()
    for path in _walk_files(pub):
        rel = path.relative_to(pub).as_posix()
        _check_privacy(rel)
        target = LAUNCH_NAME if rel == SHELL_APPHOST else rel
        key = target.casefold()
        if key in seen:
            raise StageError("case_conflict:" + target)
        seen.add(key)
        plan.append((path, target))
    for path in _walk_files(back):
        rel = path.relative_to(back).as_posix()
        _check_privacy(rel)
        target = f"{BACKEND_SUBDIR}/{rel}"
        key = target.casefold()
        if key in seen:
            raise StageError("case_conflict:" + target)
        seen.add(key)
        plan.append((path, target))
    if not (dest / SHELL_ASSEMBLY).exists() and \
            f"{SHELL_ASSEMBLY}".casefold() not in seen:
        raise StageError("publish_assembly_missing:" + SHELL_ASSEMBLY)

    # 阶段二：复制（全部校验通过后才开始写）
    records = []
    dest.mkdir(parents=True, exist_ok=False)
    for src, target in sorted(plan, key=lambda p: p[1].casefold()):
        dst = dest / target
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        records.append({"path": target, "bytes": dst.stat().st_size})
    return {
        "out": str(dest),
        "files": len(records),
        "launch_exe": LAUNCH_NAME,
        "assembly": SHELL_ASSEMBLY,
        "backend": f"{BACKEND_SUBDIR}/{BACKEND_EXE}",
        "records": records,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="装配安装器 staging 目录")
    parser.add_argument("--publish", required=True)
    parser.add_argument("--backend", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    try:
        result = stage(publish=args.publish, backend=args.backend, out=args.out)
    except StageError as exc:
        payload = {"ok": False, "reason": str(exc)}
        if args.json_out:
            pathlib.Path(args.json_out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")
        print(json.dumps(payload, ensure_ascii=False))
        return 1
    payload = {"ok": True, **{k: v for k, v in result.items() if k != "records"}}
    if args.json_out:
        pathlib.Path(args.json_out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":                               # pragma: no cover
    sys.exit(main())
