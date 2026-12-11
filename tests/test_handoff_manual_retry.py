"""P2 第 39 轮：向导超时后的手动「立即进入」链路。

两个时序问题的回归：
1. 页面等待期限必须独立于单次请求（请求挂起时也要按时进入手动状态）；
   手动查询必须有限超时；迟到结果不得再自动跳转。
2. 就绪后的可查窗口必须有界延长（不是固定 3 秒），过期后页面能明确知道。
"""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _js():
    return open(os.path.join(ROOT, "scam", "ui", "js", "pages",
                             "setup.js"), encoding="utf-8").read()


def _api():
    return open(os.path.join(ROOT, "scam", "ui", "js", "api.js"),
                encoding="utf-8").read()


def _py():
    return open(os.path.join(ROOT, "scam", "setup_wizard.py"),
                encoding="utf-8").read()


def test_deadline_is_independent_of_request():
    """期限用独立计时器，不依赖某次请求何时返回。"""
    src = _js()
    i = src.index("function startHandoff()")
    body = src[i:i + 1400]
    assert "handoffDeadline = setTimeout(" in body, \
        "期限必须是独立 setTimeout，不能只在 await 之后比较"
    assert "handoffSeq += 1" in body
    assert "mySeq !== handoffSeq" in body, "迟到结果必须据代号丢弃"


def test_auto_query_has_timeout():
    src = _js()
    i = src.index("function startHandoff()")
    body = src[i:i + 1400]
    assert "api.setupHandoff(AUTO_QUERY_TIMEOUT_MS)" in body


def test_manual_query_has_timeout_and_allows_retry():
    src = _js()
    i = src.index("async function enterMainNow()")
    body = src[i:i + 1200]
    assert "api.setupHandoff(MANUAL_QUERY_TIMEOUT_MS)" in body
    assert "handoffManualBusy" in body
    assert "finally" in body, "失败后必须放开重试"
    assert "handoffQueryTimeout" in body
    assert "handoffExpired" in body


def test_late_results_ignored_after_timeout():
    src = _js()
    i = src.index("function startHandoff()")
    body = src[i:i + 1400]
    # await 之后必须再判一次（迟到结果不得自动跳转）
    after_await = body.split("await api.setupHandoff")[1]
    assert "handoffTimedOut" in after_await


def test_request_supports_timeout_abort():
    src = _api()
    assert "timeoutMs" in src
    assert "AbortController" in src
    assert "error.name === 'AbortError'" in src
    assert "timeout = true" in src


def test_handoff_endpoint_exposes_expired():
    src = _py()
    i = src.index("def _handoff_state(self):")
    body = src[i:i + 600]
    assert "expired" in body
    assert "handoff_expired.is_set()" in body


def test_watcher_holds_bounded_window():
    src = _py()
    i = src.index("def _handoff_watcher(state):")
    body = src[i:i + 1600]
    assert "handoff_hold_s" in body, "就绪后必须有界保持可查"
    assert "time.sleep(3.0)" not in body, "不得再用固定 3 秒"
    assert "handoff_ready_at" in body


def test_hold_is_after_ready_not_before():
    """expired 只能在 hold 之后置位，不能在就绪瞬间就标过期。"""
    src = _py()
    i = src.index("def _handoff_watcher(state):")
    body = src[i:i + 1600]
    ready_pos = body.index("handoff_ready.set()")
    hold_pos = body.index("handoff_hold_s")
    expired_pos = body.index("handoff_expired.set()")
    assert ready_pos < hold_pos < expired_pos, (ready_pos, hold_pos, expired_pos)


def test_timeout_is_configurable_for_acceptance():
    """验收要用可控时限：HANDOFF_TIMEOUT_MS 支持 localStorage 覆盖。"""
    src = _js()
    assert "setup.handoffTimeoutMs" in src