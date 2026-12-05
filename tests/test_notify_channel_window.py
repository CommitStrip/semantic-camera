"""P1：仅启用一个渠道时，第 51 条以后的通知不得被堵住。

原缺陷（本轮复现）：建立 55 条通知、只启用 MQTT，连续扫描三轮，
累计只收到 50/55。未启用的 webhook 留有待投记录，最早的 50 条
每轮都占满 MAX_PER_ROUND 窗口，第 51 条永远轮不到。

修复：
1. 扫描 SQL 只看**已启用渠道**的账本（未启用渠道不再占窗口）；
2. 排序优先 `attempts=0` 的任务，某个渠道持续失败时也不会饿死后续条目。
"""

from __future__ import annotations

import time

import pytest


class FakeOutlet:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def publish(self, payload):
        if self.ok:
            self.sent.append(payload.get("notification_id"))
            return True
        return False

    def stop(self):
        pass


def _seed(tmp_path, count=55):
    from scam.event_store import EventStore
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    st.open_event("evt1", "cam1", "run1", "obs1", 1700000000.0)
    for i in range(count):
        st.add_notification("n%03d" % i, "evt1", "escalation", "正文%d" % i,
                            dedupe_key="k%d" % i, t_event=1700000000.0,
                            created_at=1700000000.0 + i, payload={})
    st.close()
    return db


def _run(db, mqtt=None, webhook=None, rounds=3):
    from scam.convergence_notify import ConvergenceNotifier
    n = ConvergenceNotifier(db, {}, stop_event=None)
    n.mqtt, n.webhook = mqtt, webhook
    for _ in range(rounds):
        n.round()
    return n


def test_only_mqtt_delivers_all_55_exactly_once(tmp_path):
    db = _seed(tmp_path)
    mq = FakeOutlet()
    _run(db, mqtt=mq, webhook=None)
    assert len(mq.sent) == 55, "仅 MQTT 时应收到 55 条，实际 %d" % len(mq.sent)
    assert len(set(mq.sent)) == 55, "不得重复"
    assert set(mq.sent) == {"n%03d" % i for i in range(55)}


def test_only_webhook_delivers_all_55_exactly_once(tmp_path):
    db = _seed(tmp_path)
    wh = FakeOutlet()
    _run(db, mqtt=None, webhook=wh)
    assert len(wh.sent) == 55
    assert len(set(wh.sent)) == 55
    assert set(wh.sent) == {"n%03d" % i for i in range(55)}


def test_both_channels_deliver_all_55(tmp_path):
    db = _seed(tmp_path)
    mq, wh = FakeOutlet(), FakeOutlet()
    _run(db, mqtt=mq, webhook=wh)
    assert len(set(mq.sent)) == 55
    assert len(set(wh.sent)) == 55


def test_failing_channel_does_not_starve_healthy_one(tmp_path):
    """webhook 持续失败时，健康的 MQTT 仍要收到第 51 条及以后。"""
    db = _seed(tmp_path)
    mq = FakeOutlet()
    _run(db, mqtt=mq, webhook=FakeOutlet(ok=False), rounds=5)
    got = set(mq.sent)
    assert len(got) == 55, "健康渠道应收到全部 55 条，实际 %d" % len(got)
    for i in range(50, 55):
        assert "n%03d" % i in got, "第 %d 条被饿死" % (i + 1)


def test_no_outlet_configured_is_noop(tmp_path):
    db = _seed(tmp_path)
    n = _run(db, mqtt=None, webhook=None, rounds=2)
    assert n.counters.get("seen", 0) == 0
