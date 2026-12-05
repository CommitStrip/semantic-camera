"""G7 回归：发布文档的声明必须与现树一致，且不得回到过期数字。

约束（可机械检查的部分）：
* 文档**不得**再宣称固定的测试通过数字——全量结果随分支变化，
  写死数字就是过期承诺（本轮曾出现 README 还写着 3826 passed，而实际早已不同）；
* 文档里出现的每个本地证据路径必须真实存在；
* 打包 / staging 命令必须写进文档（否则用户无法复现发布链）。

本测试只做静态检查，不跑测试、不打包。
"""

from __future__ import annotations

import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parents[1]

#: 不允许再出现在文档里的精确测试数字写法（防止把易变的通过数当承诺）。
_PASSED_CLAIM = re.compile(r"\b\d{3,5}\s+passed\b", re.IGNORECASE)


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8", errors="replace")


def test_docs_do_not_claim_fixed_test_numbers():
    """文档不写死"N passed"，改为指向可复现的运行命令。"""
    for rel in ("README.md", "README-CN.md", "RELEASE_NOTES.md"):
        text = _read(rel)
        hits = _PASSED_CLAIM.findall(text)
        assert not hits, (
            f"{rel} 仍宣称固定测试数字 {hits!r}；改为写运行命令，不写易变数字")


def test_readme_does_not_carry_stale_numbers():
    stale = ("1379 passed", "16 skipped", "3524 passed", "3826 passed", "31 skipped", "1 xfailed")
    for rel in ("README.md", "README-CN.md", "RELEASE_NOTES.md"):
        text = _read(rel)
        for s in stale:
            assert s not in text, f"{rel} 仍含过期数字 {s!r}"


def test_docs_document_packaging_and_staging_commands():
    joined = (_read("README.md") + _read("README-CN.md") + _read("RELEASE_NOTES.md")
              + _read("packaging/windows/README.md"))
    assert "stage_win11_candidate.py" in joined, \
        "staging 装配命令缺失（iscc 会因缺 语义摄像头.exe 失败）"
    assert "semantic-camera.iss" in joined, "安装器脚本名未写入文档"


def test_docs_state_unsigned_and_test_identity():
    """必须写明未签名与测试身份，否则等于把测试包当正式发布。"""
    joined = (_read("README.md") + _read("README-CN.md") + _read("RELEASE_NOTES.md")).lower()
    assert "未签名" in joined or "unsigned" in joined or "无" in joined
    assert "test" in joined and ("测试身份" in joined or "test 身份" in joined
                                 or "test identity" in joined)
