"""把 VUS 精简运行时随包内置，并生成逐文件哈希清单。

只内置事件链真正需要的模块：source / smart_pipeline / io_utils，以及一个
不导入 live/ASR 的 __init__。不复制 torch、ASR、CLIP、OCR 等重依赖。

用法：python scripts/vendor_vus.py --dest <one-dir 根>
产出：<dest>/_vendor/vus/*.py 与 <dest>/_vendor/vus-manifest.json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TESTED_COMMIT = "af36fa45655cc7f33f8fdb4b73ec8133e5aac418"
MODULES = ("source.py", "smart_pipeline.py", "io_utils.py")

INIT_TEXT = '''"""vus（发行包精简运行时）。

仅包含变化观察与帧源所需模块；不导入 live/ASR/CLIP/OCR 重型面。
完整上游与身份见 vus-manifest.json。
"""

__version__ = "1.1.0"
'''


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_source_root(source_root):
    root = Path(source_root).resolve()
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit("无法校验 VUS 源码身份：%s" % (root,)) from exc
    commit = result.stdout.strip()
    if commit != TESTED_COMMIT:
        raise SystemExit("VUS 提交不符：%r，要求 %s" % (commit, TESTED_COMMIT))
    return root


def resolve_source():
    """定位 VUS 检出并验证固定提交，不导入其可选重依赖。"""
    sys.path.insert(0, str(REPO))
    spec = importlib.util.find_spec("vus")
    if spec is None or spec.origin is None:
        raise SystemExit("缺少 VUS 源码检出，无法构建随包运行时")
    return _verify_source_root(Path(spec.origin).resolve().parent)


def vendor(dest, *, source_root=None):
    dest = Path(dest).resolve()
    vendor_root = dest / "_vendor"
    target = vendor_root / "vus"
    if target.exists():
        raise SystemExit("目标已存在，拒绝覆盖：%s" % (target,))
    source = _verify_source_root(source_root) if source_root else resolve_source()
    target.mkdir(parents=True)
    files = {}
    for name in MODULES:
        src = source / name
        if not src.is_file():
            raise SystemExit("缺少上游模块：%s" % (src,))
        shutil.copy2(src, target / name)
        files[name] = _sha256(target / name)
    init_path = target / "__init__.py"
    init_path.write_text(INIT_TEXT, encoding="utf-8")
    files["__init__.py"] = _sha256(init_path)
    manifest = {"commit": TESTED_COMMIT, "files": files,
                "source": "vus minimal runtime (source/smart_pipeline/io_utils)"}
    manifest_path = vendor_root / "vus-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return {"vendor": str(vendor_root), "files": len(files),
            "manifest": str(manifest_path)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="内置精简 VUS 运行时")
    parser.add_argument("--dest", required=True)
    parser.add_argument("--source-root", default=None)
    args = parser.parse_args(argv)
    try:
        result = vendor(args.dest, source_root=args.source_root)
    except SystemExit:
        raise
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
