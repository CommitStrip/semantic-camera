"""问题1：工作台读取后 MQTT/webhook 不得漏发；按渠道记账、失败可重试。

原缺陷：工作台把 notifications.state 从 generated 改成 available，
两个外推渠道又只扫 generated -> 工作台一读，外推就再也不发。
"""

from __future__ import annotations

import os
import time

import pytest


@pytest.fixture()
def store(tmp_path):
    from scam.event_store import EventStore
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    yield st, db
    st.close()


def _event_with_notification(store, *, quiet=False, nid="n1"):
    store.open_event("evt1", "cam1", "run1", "obs1", 1700000000.0)
    payload = {"attention": {"attend": True}}
    if quiet:
        payload = {"quiet": True}
    store.add_notification(nid, "evt1", "escalation", "正文",
                           dedupe_key="k-%s" % nid,
                           t_event=1700000000.0, created_at=time.time(),
                           payload=payload)


class FakeOutlet:
    """本地假出口：记录收到的 id，可配置前 N 次失败。"""

    def __init__(self, fail_first=0):
        self.fail_first = fail_first
        self.sent = []

    def publish(self, payload):
        if self.fail_first > 0:
            self.fail_first -= 1
            return False
        self.sent.append(payload.get("notification_id"))
        return True

    def stop(self):
        pass


def _notifier(db, mqtt, webhook):
    from scam.convergence_notify import ConvergenceNotifier
    n = ConvergenceNotifier(db, {"mqtt": {"host": "local"}},
                            stop_event=None)
    n.mqtt, n.webhook = mqtt, webhook
    return n


def test_workbench_first_then_push_still_delivers(store):
    """工作台先读（generated->available）后，外推仍要收到。"""
    st, db = store
    _event_with_notification(st)
    st.conn.execute("UPDATE notifications SET state='available'"
                    " WHERE notification_id='n1'")
    st.conn.commit()
    mq, wh = FakeOutlet(), FakeOutlet()
    _notifier(db, mq, wh).round()
    assert mq.sent == ["n1"]
    assert wh.sent == ["n1"]


def test_push_first_delivers(store):
    st, db = store
    _event_with_notification(st)
    mq, wh = FakeOutlet(), FakeOutlet()
    _notifier(db, mq, wh).round()
    assert mq.sent == ["n1"] and wh.sent == ["n1"]


def test_partial_failure_only_retries_failed_channel(store):
    """MQTT 成功、webhook 首次失败 -> 第二轮只补 webhook。"""
    st, db = store
    _event_with_notification(st)
    mq, wh = FakeOutlet(), FakeOutlet(fail_first=1)
    n = _notifier(db, mq, wh)
    n.round()
    assert mq.sent == ["n1"]
    assert wh.sent == []
    n.round()
    assert mq.sent == ["n1"], "已成功渠道不得重发"
    assert wh.sent == ["n1"], "失败渠道应重试成功"


def test_restart_does_not_resend_successful_channel(store):
    st, db = store
    _event_with_notification(st)
    first = FakeOutlet()
    _notifier(db, first, FakeOutlet()).round()
    assert first.sent == ["n1"]
    # 进程重启：新实例，同一库
    after = FakeOutlet()
    _notifier(db, after, FakeOutlet()).round()
    assert after.sent == [], "重启后已成功渠道不得重发"


def test_quiet_notification_zero_for_both_channels(store):
    st, db = store
    _event_with_notification(st, quiet=True, nid="nq")
    mq, wh = FakeOutlet(), FakeOutlet()
    _notifier(db, mq, wh).round()
    assert mq.sent == [] and wh.sent == []


def test_delivery_ledger_has_one_row_per_outlet(store):
    st, db = store
    _event_with_notification(st)
    rows = st.conn.execute(
        "SELECT outlet, state FROM notification_deliveries"
        " WHERE notification_id='n1' ORDER BY outlet").fetchall()
    assert [r["outlet"] for r in rows] == ["mqtt", "webhook"]
    assert all(r["state"] == "pending" for r in rows)


def test_legacy_available_record_not_resent_after_upgrade(tmp_path):
    """升级引导：旧库 state=available 的通知不得被整批重发。"""
    from scam.event_store import EventStore, _seed_notification_deliveries
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    st.open_event("evt1", "cam1", "run1", "obs1", 1700000000.0)
    st.add_notification("n-old", "evt1", "escalation", "旧通知",
                        dedupe_key="ko", t_event=1700000000.0,
                        created_at=time.time(), payload={})
    # 模拟旧库状态：state=available 且账本清空
    st.conn.execute("DELETE FROM notification_deliveries")
    st.conn.execute("UPDATE notifications SET state='available'"
                    " WHERE notification_id='n-old'")
    st.conn.commit()
    _seed_notification_deliveries(st.conn)
    st.conn.commit()
    rows = st.conn.execute(
        "SELECT state FROM notification_deliveries"
        " WHERE notification_id='n-old'").fetchall()
    assert all(r["state"] == "sent" for r in rows), "历史通知不得重发"
    st.close()
