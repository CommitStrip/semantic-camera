"""第三方许可完整性：声明、许可证全文、随包依赖三者必须一致。

为什么要有这组守卫：对外分发时「只写一句见官网」不满足再分发要求。
曾经的状态是——声明里只有 4 项，包里实际带着 9 个第三方组件，
而且一份许可证全文都没附。这种缺口靠人记不住，只能靠断言挡住。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
NOTICES = REPO / "packaging" / "THIRD-PARTY-NOTICES.txt"
LICENSES = REPO / "packaging" / "licenses"


def _notices_text():
    return NOTICES.read_text(encoding="utf-8")


def test_notices_exist_and_are_not_a_stub():
    text = _notices_text()
    assert len(text) > 1500, "声明文件太短，八成又退化成一句'见官网'"
    assert "licenses/" in text, "声明必须指向随包的许可证全文"


def test_every_referenced_license_file_exists():
    text = _notices_text()
    referenced = set(re.findall(r"licenses/([A-Za-z0-9._-]+\.txt)", text))
    assert referenced, "声明里没有引用任何许可证全文"
    missing = sorted(name for name in referenced
                     if not (LICENSES / name).is_file())
    assert missing == [], "声明引用了不存在的许可证文件：%r" % (missing,)


def test_no_orphan_license_files():
    """许可证目录里不能有声明没提到的文件（否则没人知道它为什么在）。"""
    text = _notices_text()
    referenced = set(re.findall(r"licenses/([A-Za-z0-9._-]+\.txt)", text))
    on_disk = {path.name for path in LICENSES.glob("*.txt")}
    assert on_disk - referenced == set(), (
        "这些许可证文件没在声明里出现：%r" % (sorted(on_disk - referenced),))


def test_license_files_have_real_text():
    """每份许可证必须是真实条款，不能是空文件或占位符。"""
    for path in sorted(LICENSES.glob("*.txt")):
        text = path.read_text(encoding="utf-8", errors="replace")
        assert len(text.strip()) > 500, "%s 太短，疑似占位符" % (path.name,)
        lowered = text.lower()
        assert ("license" in lowered or "copyright" in lowered), (
            "%s 看起来不是许可证文本" % (path.name,))


def test_known_bundled_runtime_dependencies_are_declared():
    """打包实际会带上的运行时依赖，每一项都必须在声明里点名。

    清单来自 packaging/build_win11.py 的依赖集合与 PyInstaller 实际收集结果；
    新增依赖时这里会红，逼着一起补声明。
    """
    text = _notices_text().lower()
    required = (
        ("numpy", "numpy"),
        ("opencv", "opencv"),
        ("onnxruntime", "onnx runtime"),
        ("pillow", "pillow"),
        ("psutil", "psutil"),
        ("pyyaml", "pyyaml"),
        ("charset-normalizer", "charset-normalizer"),
        ("pywin32", "pywin32"),
        ("pyreadline3", "pyreadline3"),
    )
    missing = [label for label, needle in required if needle not in text]
    assert missing == [], "这些随包依赖没有出现在声明里：%r" % (missing,)


def test_lgpl_component_is_flagged_not_hidden():
    """pywin32 是 LGPL-2.1：必须如实标注，不能含糊成"宽松许可"。"""
    text = _notices_text()
    assert "pywin32" in text
    assert "LGPL" in text.upper(), "LGPL 组件必须写明其许可"


def test_detector_model_is_not_distributed_and_says_so():
    """检测权重不随包：声明必须写清获取方式与哈希，且不得声称已分发。"""
    text = _notices_text()
    assert "RTMDet" in text
    assert "02c067786c150044fea7ede0e802dd18a1114ee7d776a3125d2d2989b846eb26" \
        in text.lower(), "必须给出冻结哈希"
    assert "不分发" in text


def test_notices_do_not_mention_removed_detector():
    """已移除的检测器不得继续出现在声明里（会误导用户去下载废弃权重）。"""
    text = _notices_text().lower()
    assert "nanodet" not in text
    assert "59d2f166" not in text, "旧检测模型的哈希也必须一并删除"


def test_build_copies_licenses_into_package():
    """构建脚本必须把 licenses/ 复制进发行包，否则声明指向空目录。"""
    source = (REPO / "packaging" / "build_win11.py").read_text(
        encoding="utf-8")
    assert "licenses" in source
    assert "copytree" in source or "copy2" in source


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
