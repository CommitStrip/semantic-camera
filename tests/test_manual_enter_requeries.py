"""P2-3：两个手动「立即进入」入口必须点击时重查，只在本次实例就绪时导航。

第 38 轮：旧实现直接用启动时缓存的 info.next_url，候选端口被其他进程占用时
用户点按钮会进入占用方。现在两个入口共用 enterMainNow()，点击时调
/api/setup/handoff，仅当 ready=true 且带 url 才 window.location.replace。
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _js():
    return open(os.path.join(ROOT, "scam", "ui", "js", "pages",
                             "setup.js"), encoding="utf-8").read()


def test_both_manual_entries_use_shared_handler():
    """保存页与页脚两个入口都必须调用 enterMainNow，不得直接用缓存 url。"""
    src = _js()
    assert src.count("onclick: () => enterMainNow()") == 2, \
        "两个手动入口应共用 enterMainNow"
    # 不允许再出现直接 replace 缓存 url 的入口
    assert "window.location.replace(info.next_url)" not in src
    assert "window.location.replace(url)" not in src


def test_enter_main_now_requires_ready_and_url():
    """只有 ready === true 且 url 存在时才导航。"""
    src = _js()
    i = src.index("async function enterMainNow()")
    body = src[i:i + 600]
    assert "api.setupHandoff(MANUAL_QUERY_TIMEOUT_MS)" in body
    assert "state.ready === true" in body
    assert "state.url" in body
    assert "window.location.replace(state.url)" in body


def test_enter_main_now_stays_on_failure():
    """未就绪/连接失败时不得导航，且要给出提示。"""
    src = _js()
    i = src.index("async function enterMainNow()")
    body = src[i:i + 800]
    assert "handoffManualError" in body
    assert "setup.notReadyYet" in body
    assert "setup.handoffQueryFailed" in body


def test_manual_error_copy_exists():
    copy = open(os.path.join(ROOT, "scam", "ui", "js", "copy.js"),
                encoding="utf-8").read()
    assert "notReadyYet:" in copy
    assert "handoffQueryFailed:" in copy


def test_handoff_state_exposes_ready_and_url():
    """后端 /api/setup/handoff 必须同时给出 ready 与 url。"""
    py_src = open(os.path.join(ROOT, "scam", "setup_wizard.py"),
                  encoding="utf-8").read()
    i = py_src.index("def _handoff_state(self):")
    body = py_src[i:i + 400]
    assert '"ready"' in body
    assert '"url"' in body