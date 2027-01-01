"""build_macos.py —— macOS 原生 .app（Swift WKWebView 壳 + PyInstaller 后端）构建脚本。

用法（在 macOS 上）：
    python packaging/build_macos.py --shell-only    仅编译 Swift 原生壳生成 .app（开发联调）
    python packaging/build_macos.py                 编译原生壳 + PyInstaller 后端生成完整 .app
    python packaging/build_macos.py --dmg           同时使用 hdiutil 生成 .dmg 安装镜像
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DESKTOP_SRC = REPO / "desktop" / "macos" / "Sources"
INFO_PLIST_TEMPLATE = REPO / "desktop" / "macos" / "Info.plist"
BACKEND_ENTRY = REPO / "packaging" / "macos_app_entry.py"
DIST_ROOT = REPO / "dist" / "macos"
WORK_ROOT = REPO / "build" / "macos"
APP_BUNDLE_NAME = "SemanticCamera.app"
EXECUTABLE_NAME = "SemanticCamera"
BACKEND_NAME = "semantic-camera-backend"
ICON_SOURCE = REPO / "docs" / "logo-512.png"
ICON_NAME = "SemanticCamera.icns"
MIN_MACOS = "13.0"


def read_project_version() -> str:
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else "0.0.0"


def build_swift_shell(output_binary: Path) -> None:
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise RuntimeError("未找到 swiftc，请安装 Xcode Command Line Tools（xcode-select --install）")
    sources = sorted(str(p) for p in DESKTOP_SRC.glob("*.swift"))
    if not sources:
        raise RuntimeError(f"未找到 Swift 源码: {DESKTOP_SRC}")
    output_binary.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        swiftc,
        "-O",
        "-target", f"{platform.machine()}-apple-macos{MIN_MACOS}",
        "-framework", "Cocoa",
        "-framework", "WebKit",
        "-o", str(output_binary),
        *sources,
    ]
    subprocess.run(cmd, check=True)


def build_app_icon(output_icns: Path) -> None:
    iconset = WORK_ROOT / "SemanticCamera.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)
    for points in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            pixels = points * scale
            if pixels > 512:
                continue
            suffix = "@2x" if scale == 2 else ""
            subprocess.run(
                ["sips", "-z", str(pixels), str(pixels), str(ICON_SOURCE),
                 "--out", str(iconset / f"icon_{points}x{points}{suffix}.png")],
                check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["iconutil", "-c", "icns", "-o", str(output_icns), str(iconset)],
                   check=True)


def highest_min_macos(otool_output: str, floor: str = MIN_MACOS) -> str:
    """从 otool -l 输出取最高的最低系统版本，不低于 floor。"""
    versions = [floor]
    versions += re.findall(r"^\s*minos (\d+(?:\.\d+)*)", otool_output, re.MULTILINE)
    versions += re.findall(
        r"cmd LC_VERSION_MIN_MACOSX\n\s*cmdsize \d+\n\s*version (\d+(?:\.\d+)*)",
        otool_output)
    return max(versions, key=lambda v: tuple(int(part) for part in v.split(".")))


def bundle_min_macos(contents: Path) -> str:
    """随包 Python/ffmpeg 可能要求比外壳更高的系统；Info.plist 必须如实声明。"""
    magics = {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe"}
    binaries = []
    for path in contents.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as handle:
                if handle.read(4) in magics:
                    binaries.append(str(path))
    result = MIN_MACOS
    for start in range(0, len(binaries), 50):
        output = subprocess.run(
            ["otool", "-l", *binaries[start:start + 50]], check=True,
            capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
        result = highest_min_macos(output, result)
    return result


def build_pyinstaller_backend(backend_dest: Path) -> None:
    model = REPO / "models" / "rtmdet-n-person.onnx"
    if not model.is_file():
        raise RuntimeError(
            f"缺少随包检测模型 {model}；先运行 "
            "python scripts/fetch_models.py --model rtmdet-n-person")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name", BACKEND_NAME,
        "--distpath", str(WORK_ROOT / "pyinstaller-dist"),
        "--workpath", str(WORK_ROOT / "pyinstaller-work"),
        "--specpath", str(WORK_ROOT),
        "--exclude-module", "tests",
        "--exclude-module", "pytest",
        "--exclude-module", "vus",
        "--paths", str(REPO),
        "--hidden-import", "psutil",
        "--add-data", f"{REPO / 'scam' / 'ui'}:scam/ui",
        # 检测模型必须进包：向导靠 bundled_model_path() 找 <_MEIPASS>/models。
        "--add-data", f"{REPO / 'models'}:models",
    ]
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("构建需要 ffmpeg（brew install ffmpeg），将随包放入 _internal/bin")
    cmd += ["--add-binary", f"{ffmpeg}:bin", str(BACKEND_ENTRY)]
    subprocess.run(cmd, check=True, cwd=str(REPO))
    built_dir = WORK_ROOT / "pyinstaller-dist" / BACKEND_NAME
    if not built_dir.is_dir():
        raise RuntimeError(f"PyInstaller 产物缺失: {built_dir}")
    if backend_dest.exists():
        shutil.rmtree(backend_dest)
    shutil.copytree(built_dir, backend_dest)
    if os.environ.get("SCAM_BUILD_SKIP_VUS_VENDOR") != "1":
        sys.path.insert(0, str(REPO))
        from scripts.vendor_vus import vendor as vendor_vus
        vendored = vendor_vus(
            backend_dest,
            source_root=os.environ.get("SCAM_VUS_SOURCE_ROOT"),
        )
        print(f"[build_macos] VUS 精简运行时已内置：{vendored['files']} 个文件")


def assemble_app_bundle(*, shell_only: bool = False) -> Path:
    version = read_project_version()
    app_path = DIST_ROOT / APP_BUNDLE_NAME
    contents = app_path / "Contents"
    macos_dir = contents / "MacOS"
    resources_dir = contents / "Resources"

    if app_path.exists():
        shutil.rmtree(app_path)
    macos_dir.mkdir(parents=True, exist_ok=True)
    resources_dir.mkdir(parents=True, exist_ok=True)

    build_swift_shell(macos_dir / EXECUTABLE_NAME)

    build_app_icon(resources_dir / ICON_NAME)

    if not shell_only:
        build_pyinstaller_backend(resources_dir / "backend")

    plist_text = INFO_PLIST_TEMPLATE.read_text(encoding="utf-8").replace(
        "__VERSION__", version
    ).replace("__MIN_MACOS__", bundle_min_macos(contents))
    (contents / "Info.plist").write_text(plist_text, encoding="utf-8")

    # 未签名的包 codesign --verify 不通过、Gatekeeper 直接拒绝；先做 ad-hoc 签名。
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app_path)],
                   check=True)
    return app_path


def create_dmg(app_path: Path) -> Path:
    version = read_project_version()
    arch = platform.machine() or "arm64"
    dmg_path = DIST_ROOT / f"SemanticCamera-{version}-macos-{arch}.dmg"
    if dmg_path.exists():
        dmg_path.unlink()
    staging = WORK_ROOT / "dmg-staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    shutil.copytree(app_path, staging / app_path.name)
    os.symlink("/Applications", staging / "Applications")
    subprocess.run(
        [
            "hdiutil", "create",
            "-volname", "SemanticCamera",
            "-srcfolder", str(staging),
            "-ov",
            "-format", "UDZO",
            str(dmg_path),
        ],
        check=True,
    )
    return dmg_path


def main(argv=None) -> int:
    if sys.platform != "darwin":
        print("[build_macos] 仅支持在 macOS 上构建 .app / .dmg", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="构建 macOS SemanticCamera.app")
    parser.add_argument("--shell-only", action="store_true",
                        help="仅编译原生 Swift WKWebView 外壳（不运行 PyInstaller）")
    parser.add_argument("--dmg", action="store_true",
                        help="构建完成后额外打包 .dmg 镜像")
    args = parser.parse_args(argv)

    app_path = assemble_app_bundle(shell_only=args.shell_only)
    print(f"[build_macos] 已生成应用包: {app_path}")
    if args.dmg:
        dmg_path = create_dmg(app_path)
        print(f"[build_macos] 已生成镜像: {dmg_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
