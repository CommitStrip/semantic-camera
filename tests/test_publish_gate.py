# -*- coding: utf-8 -*-
"""发布门禁边界：所有正式通知出口都受 publish_gated 约束。"""

from __future__ import annotations


def _worker(gated):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker.__new__(UnderstandingWorker)
    worker.enhancement = type("P", (), {"publish_gated": gated})()
    return worker


def test_publish_gated_false_when_pipeline_absent():
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker.__new__(UnderstandingWorker)
    worker.enhancement = None
    assert worker._publish_gated() is False


def test_publish_gated_true_when_pipeline_gated():
    assert _worker(True)._publish_gated() is True


def test_all_formal_outlets_consult_gate():
    """集中判定：两个正式通知出口都必须调用 _publish_gated。"""
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw)
    calls = src.count("self._publish_gated()")
    assert calls >= 2, "formal outlets must all consult gate, got %d" % (calls,)


def test_gate_marks_quiet_reason():
    """gated 时 quiet_reason 必须是 publish_gated，不能混同 rules_only。"""
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw)
    q = chr(34)
    marker = q + "quiet_reason" + q + ": " + q + "publish_gated" + q
    assert marker in src