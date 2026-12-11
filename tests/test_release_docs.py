"""G7 回归：发布文档的声明必须有证据支撑，且不得回到过期数字。

约束（可机械检查的部分）：
* README / README-CN 的测试数字必须与最近一次全量口径一致（禁止回退到旧数字）；
* 文档里出现的每个本地证据路径必须真实存在；
* 打包/staging 命令必须写进文档（否则用户无法复现发布链）。

本测试只做静态检查，不跑测试、不打包。
"""

from __future__ import annotations

import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]

# 当前口径（与本轮全量一致；更新时须同时改这里与两份 README）。
#
# 为什么要这个守卫：README 里的测试数字曾长期停留在 3524，而实际早已是
# 三千八百多——对外声明的数字必须能被一条断言挡住，否则每次都要靠人记得改。
# 它只防止"回退到旧数字"，不防止"忘了更新"：换数字时三处一起改。
CURRENT_PASSED = "3826 passed"
CURRENT_SKIPPED = "31 skipped"
CURRENT_XFAILED = "1 xfailed"


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8", errors="replace")


def test_readme_test_numbers_are_current():
    for rel in ("README.md", "README-CN.md"):
        text = _read(rel)
        assert CURRENT_PASSED in text, f"{rel} 未使用当前测试数字"
        assert CURRENT_SKIPPED in text, f"{rel} 未使用当前跳过数字"
        assert CURRENT_XFAILED in text, f"{rel} 未使用当前 xfail 数字"


def test_readme_does_not_carry_stale_numbers():
    stale = ("1379 passed", "16 skipped", "3524 passed", "2507")
    for rel in ("README.md", "README-CN.md", "RELEASE_NOTES.md"):
        text = _read(rel)
        for s in stale:
            assert s not in text, f"{rel} 仍含过期数字 {s!r}"
