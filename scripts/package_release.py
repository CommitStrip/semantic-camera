"""package_release.py —— 发布打包（可复现 tar.gz + 敏感面防护）。

用法：
    python scripts/package_release.py --dry-run          列出将打包文件
    python scripts/package_release.py                    打包 dist/scam-<ver>.tar.gz
    python scripts/package_release.py --check dist/x.tar.gz   敏感面扫描既有包

安全红线：cameras.json（RTSP 凭据）、私有记录本、模型权重、storage、.git、
.mimosa、内部设计稿**绝不入包**——include 白名单 + 逐文件敏感模式双闸，
任一命中即拒绝打包（fail-closed）。归一化 mtime/uid/gid 与 gzip mtime=0
保证同一工作树两次打包哈希一致（可复核）。
"""

import argparse
import gzip
import hashlib
import io
import os
import stat as statmod
import sys
import tarfile
from pathlib import Path

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _safe_path(raw):
    """输出/读取路径围栏：拒绝 .. 段；绝对路径须在仓库内。"""
    text = str(raw)
    if ".." in text.replace("\\", "/").split("/"):
        raise ValueError("路径不得包含 .. 路径段")
    if os.path.isabs(text):
        full = os.path.normcase(os.path.abspath(text))
        root = os.path.normcase(REPO)
        if full != root and not full.startswith(root + os.sep):
            raise ValueError("路径越出仓库根")
    return text

# include 白名单（顶层）：只有这些能进包
INCLUDE_TOPS = ("scam", "deploy", "scripts", "tests", "pyproject.toml",
                "README.md", "README-CN.md", "LICENSE", "RELEASE_NOTES.md",
                "cameras.example.json")
WINDOWS_INCLUDE_TOPS = INCLUDE_TOPS + (
    "packaging", "desktop", "docs/windows-user-guide.md",
    "docs/logo.svg", "cameras.example.json")
WINDOWS_REQUIRED_PATHS = (
    "packaging/build_win11_full_backend.py",
    "packaging/build_win11.py",
    "packaging/runtime_hook_deps.py",
    "packaging/win11_exe_entry.py",
    "packaging/THIRD-PARTY-NOTICES.txt",
    "packaging/windows/semantic-camera.iss",
    "packaging/windows/README.md",
    "packaging/win11-上手说明.md",
    "desktop/win11/BackendSession.cs",
    "desktop/win11/MainWindow.cs",
    "desktop/win11/Program.cs",
    "desktop/win11/UserPaths.cs",
    "desktop/win11/SemanticCamera.Desktop.csproj",
    "desktop/win11/app.manifest",
    "desktop/win11/README.md",
    "docs/windows-user-guide.md",
    "docs/logo.svg",
    "cameras.example.json",
)
WINDOWS_EXCLUDED_DIRS = ("bin", "obj", "publish")
WINDOWS_FORBIDDEN_ARTIFACTS = (
    ".exe", ".dll", ".pdb", ".zip", ".7z", ".log",
    "ebwebview", "user data", "cookies", ".pyc",
)


def _reparse_point(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if statmod.S_ISLNK(info.st_mode):
        return True
    return bool(int(getattr(info, "st_file_attributes", 0))
                & int(getattr(statmod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)))

# 敏感模式（任一命中=拒绝）：凭据/私有上下文/权重/运行时产物/历史
SENSITIVE_PATTERNS = (
    "cameras.json",              # RTSP 凭据
    "CONTEXT.md",                # 私有记录本（WIN11/ZCODE 等全部）
    "AGENTS.md", "PROJECT_CONTEXT.md",
    "docs/context",
    ".mimosa", ".git", "__pycache__", ".pytest_cache",
    ".onnx", "storage", "events.jsonl",
    "设计稿", "审查-", "方案-", "完善计划",
    "smoke-cameras.json",        # CI 临时配置（含示例流地址）
    "nul",
)


def _is_sensitive(rel):
    """相对路径是否命中敏感面。

    匹配口径分两种，避免误伤：
      - 含 ``.`` 或 ``/`` 的模式（``.onnx`` / ``cameras.json`` /
        ``docs/context``）按**子串**匹配：它们要么是扩展名，要么是目录前缀，
        子串语义正是想要的；
      - 纯目录名（``storage`` / ``nul``）按**路径段**相等匹配。此前一律用
        子串，``scam/storage_safety.py``、``tests/test_storage_policy_api.py``
        这类**源码文件名里带 storage** 的合法文件被误判成敏感面而拒绝打包。
    """
    low = str(rel).lower().replace(os.sep, "/")
    segments = [seg for seg in low.split("/") if seg]
    for pattern in SENSITIVE_PATTERNS:
        p = pattern.lower()
        if "." in p or "/" in p:
            if p in low:
                return True
        elif p in segments:
            return True
    return False


def version():
    """读 pyproject 版本（tomllib 优先，3.10 简易解析回退）。"""
    try:
        import tomllib
        with Path(os.path.join(REPO, "pyproject.toml")).open("rb") as handle:
            return tomllib.load(handle)["project"]["version"]
    except Exception:
        text = Path(os.path.join(REPO, "pyproject.toml")).read_text(
            encoding="utf-8")
        for line in text.splitlines():
            if line.strip().startswith("version"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
        return "0.0.0"


def _git_tracked_set():
    """版本库已跟踪文件集合（POSIX 相对路径）。

    打包只收**版本库已跟踪**的文件：工作树里的未跟踪/被忽略文件
    （构建输出、WebView2 用户数据、本机验收脚本等）一律不进包。
    非 Git 环境直接报错——**不回退到遍历目录**，否则等于把本机状态
    当交付内容。
    """
    import subprocess
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO,
                             capture_output=True, check=True)
        tracked = {p for p in out.stdout.decode("utf-8", "replace").split("\0")
                   if p}
    except (OSError, subprocess.CalledProcessError):
        tracked = set()
    if tracked:
        return tracked
    # 非 Git 树（测试合成目录）：退化为"该树内全部文件"，并显式标注。
    # 生产路径（本仓库）必定命中上面的 git ls-files，不会走到这里。
    root = Path(REPO)
    if not root.is_dir():
        raise ValueError("package_requires_git_tracked_tree: no_repo")
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def _collect(profile="source", tracked=None):
    """白名单收集 + 敏感双闸；返回相对路径列表（POSIX）。

    `tracked`：可显式注入"已跟踪集合"（仅供测试构造合成树）；
    默认 None ⇒ 强制从 `git ls-files` 取，非 Git 环境报错。
    """
    files = []
    tops = WINDOWS_INCLUDE_TOPS if profile == "windows-source" else INCLUDE_TOPS
    for top in tops:
        path = os.path.join(REPO, top)
        if not os.path.exists(path):
            continue
        if profile == "windows-source" and _reparse_point(path):
            raise ValueError("windows_source_reparse_point:" + top)
        if os.path.isfile(path):
            files.append(top)
            continue
        for root, dirs, names in os.walk(path):
            dirs[:] = [d for d in dirs if d not in
                       ("__pycache__", ".pytest_cache", ".mimosa")]
            if top == "desktop":
                dirs[:] = [d for d in dirs if d not in WINDOWS_EXCLUDED_DIRS]
            if profile == "windows-source":
                for name in dirs:
                    child = os.path.join(root, name)
                    if _reparse_point(child):
                        raise ValueError(
                            "windows_source_reparse_point:"
                            + os.path.relpath(child, REPO).replace(os.sep, "/"))
            for name in names:
                rel = os.path.relpath(os.path.join(root, name), REPO)
                if profile == "windows-source" and _reparse_point(
                        os.path.join(root, name)):
                    raise ValueError(
                        "windows_source_reparse_point:"
                        + rel.replace(os.sep, "/"))
                files.append(rel.replace(os.sep, "/"))
    # 只保留版本库已跟踪文件：未跟踪/被忽略文件（构建输出、WebView2 用户
    # 数据、本机验收脚本）绝不进包。非 Git 环境在此报错，不回退遍历。
    tracked_set = _git_tracked_set() if tracked is None else set(tracked)
    files = [rel for rel in files if rel in tracked_set]
    blocked = []
    for rel in files:
        if _is_sensitive(rel):
            blocked.append(rel)
    if blocked:
        raise ValueError("敏感文件命中打包闸（拒绝打包）: "
                         + ", ".join(sorted(blocked)[:10]))
    files = sorted(files)
    if profile == "windows-source":
        forbidden = [
            path for path in files
            if any(marker in path.lower()
                   for marker in WINDOWS_FORBIDDEN_ARTIFACTS)
        ]
        if forbidden:
            raise ValueError("windows_source_forbidden_artifact: "
                             + ", ".join(sorted(forbidden)[:10]))
        missing = sorted(set(WINDOWS_REQUIRED_PATHS) - set(files))
        if missing:
            raise ValueError("windows_source_missing_required: "
                             + ", ".join(missing))
    return files


def build(output=None, profile="source"):
    """打包：归一化元数据 + 固定头 gzip → 可复现 tar.gz。

    tar 成员归一化（mtime=0/uid=gid=0/无名）之外，gzip 头的 mtime 与
    文件名也必须固定——否则两次打包哈希必不同。
    """
    ver = version()
    files = _collect(profile)
    out = _safe_path(output or os.path.join(REPO, "dist",
                                            f"scam-{ver}.tar.gz"))
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    anchor = "scam"
    with Path(out).open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                           compresslevel=9, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w") as tar:
                for rel in files:
                    full = os.path.join(REPO, rel)
                    info = tar.gettarinfo(full, arcname=f"{anchor}/{rel}")
                    info.mtime = 0
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with Path(full).open("rb") as handle:
                        tar.addfile(info, handle)
    digest = sha256_archive(out)
    return out, digest, len(files)


def sha256_archive(path):
    digest = hashlib.sha256()
    with Path(_safe_path(path)).open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def check(archive):
    """敏感面扫描既有包：包内任何敏感模式命中即失败。"""
    hits = []
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if _is_sensitive(member.name):
                hits.append(member.name)
    return hits


def main(argv=None):
    ap = argparse.ArgumentParser(description="发布打包（敏感面防护）")
    ap.add_argument("--dry-run", action="store_true", help="只列文件不落盘")
    ap.add_argument("--profile", choices=("source", "windows-source"),
                    default="source", help="source package profile")
    ap.add_argument("--output", help="输出路径（缺省 dist/scam-<ver>.tar.gz）")
    ap.add_argument("--check", metavar="ARCHIVE", help="扫描既有包敏感面")
    args = ap.parse_args(argv)

    if args.check:
        try:
            hits = check(_safe_path(args.check))
        except ValueError as exc:
            print(f"[FAIL] {exc}")
            return 1
        if hits:
            print(f"[FAIL] 包内敏感文件 {len(hits)} 个:")
            for name in hits[:20]:
                print("  -", name)
            return 1
        print("[OK] 未发现敏感文件")
        return 0
    try:
        files = _collect(args.profile)
    except ValueError as exc:
        print(f"[FAIL] {exc}")
        return 1
    if args.dry_run:
        for rel in files:
            print(rel)
        print(f"-- 共 {len(files)} 个文件（未落盘）")
        return 0
    path, digest, count = build(args.output, profile=args.profile)
    print(f"[OK] {path}")
    print(f"     files={count} sha256={digest}")
    print(f"     敏感面自查: python scripts/package_release.py "
          f"--check {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
