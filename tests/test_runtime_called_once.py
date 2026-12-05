"""P2：运行时只调用一次，不靠捕获 TypeError 重试。

原缺陷：入口捕获整次 run_runtime() 抛出的 TypeError 后去掉 edition 再调一次。
若 TypeError 是启动中途抛的，已执行的启动步骤会被重复执行，
且原始故障被误当成"签名不兼容"。

修复：调用前用 _accepts_edition() 判定签名，每次启动只调用一次。
"""

from __future__ import annotations

import pytest


def test_accepts_edition_detects_keyword():
    from scam.win11 import _accepts_edition

    def modern(argv=None, *, edition=None):
        return 0

    def legacy(argv=None):
        return 0

    def var_kw(argv=None, **kwargs):
        return 0

    assert _accepts_edition(modern) is True
    assert _accepts_edition(legacy) is False
    assert _accepts_edition(var_kw) is True


def test_runtime_called_exactly_once_on_internal_typeerror():
    """接受 edition 的运行面内部抛 TypeError：只调用一次，原始异常可见。"""
    from scam import win11

    calls = []

    def runtime(argv=None, *, edition=None):
        calls.append(edition)
        raise TypeError("启动中途的真实故障")

    with pytest.raises(TypeError) as excinfo:
        win11._run_runtime_once(runtime, [], edition="win11")
    assert len(calls) == 1, "运行时被调用了 %d 次" % len(calls)
    assert "启动中途的真实故障" in str(excinfo.value)


def test_legacy_signature_still_works():
    """只接受 argv 的旧签名仍可运行，且只调用一次。"""
    from scam import win11

    calls = []

    def legacy(argv=None):
        calls.append(argv)
        return 7

    assert win11._run_runtime_once(legacy, ["x"], edition="win11") == 7
    assert len(calls) == 1


def test_success_path_called_once():
    from scam import win11

    calls = []

    def runtime(argv=None, *, edition=None):
        calls.append(edition)
        return 0

    assert win11._run_runtime_once(runtime, [], edition="win11") == 0
    assert calls == ["win11"]