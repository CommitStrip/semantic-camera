"""收敛通知出口测试：只发新事件库、失败降级、不阻断事件。"""

from __future__ import annotations

import json
import time

from scam.convergence_notify import ConvergenceNotifier
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


class FakeOutlet:
    def __init__(self, ok=True):
        self.ok = ok
        self.published = []
        self.stopped = False

    def publish(self, payload):
        if not self.ok:
            return False
        self.published.append(payload)
        return True

    def stop(self):
        self.stopped = True

    def status(self):
        return {"configured": True, "ok": self.ok}


def _seed(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event_id = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0].event_id
        store.add_notification("n1", event_id, "initial_fact", "检测到变化",
                               dedupe_key="initial", t_event=1000.0,
                               created_at=1000.1)
    return db, event_id


def test_round_publishes_and_records_delivery(tmp_path):
    """第 29 轮契约：外推成功记在**渠道账本**上，不再改写工作台 state。

    为什么改：state 表达"工作台可读"，外推成功与它无关。
    以前外推成功就把 state 改成 available，于是工作台读没读过都分不清了。
    """
    db, event_id = _seed(tmp_path)
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet()
    notifier.round()
    assert len(notifier.webhook.published) == 1
    payload = notifier.webhook.published[0]
    assert payload["event_id"] == event_id
    assert payload["kind"] == "initial_fact"
    with EventStore(db) as store:
        nid = store.notifications_of(event_id)[0]["notification_id"]
        rows = store.conn.execute(
            "SELECT outlet, state FROM notification_deliveries"
            " WHERE notification_id=?", (nid,)).fetchall()
        states = {r["outlet"]: r["state"] for r in rows}
        assert states.get("webhook") == "sent"
        # 未配置的 mqtt 渠道保持 pending（没被声明就不算投递过）。
        assert states.get("mqtt") in (None, "pending")


def test_failed_delivery_keeps_generated_and_counts(tmp_path):
    db, event_id = _seed(tmp_path)
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet(ok=False)
    notifier.round()
    assert notifier.counters["webhook_failed"] == 1
    assert notifier.counters["dropped"] == 1
    with EventStore(db) as store:
        assert store.notifications_of(event_id)[0]["state"] == "generated"
        assert store.get_event(event_id)["state"] == "open"


def test_notifier_never_publishes_acknowledged(tmp_path):
    db, event_id = _seed(tmp_path)
    with EventStore(db) as store:
        store.acknowledge_notification("n1")
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet()
    notifier.round()
    assert notifier.webhook.published == []


def test_start_stop_lifecycle(tmp_path):
    db, _ = _seed(tmp_path)
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}},
                                   interval_s=0.5)
    notifier.webhook = FakeOutlet()
    assert notifier.start() is True
    time.sleep(0.8)
    assert notifier.stop() is True
    assert notifier.webhook.stopped is True


def test_delivered_notification_is_not_resent_every_round(tmp_path):
    """出口不去重：已送达的通知再选中就是每轮重复推送（打扰人）。"""
    db, _event_id = _seed(tmp_path)
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet()
    notifier.round()
    notifier.round()
    notifier.round()
    assert len(notifier.webhook.published) == 1


def test_quiet_notification_stays_in_workbench_only(tmp_path):
    db, event_id = _seed(tmp_path)
    with EventStore(db) as store:
        store.add_notification("n2", event_id, "escalation", "安静",
                               dedupe_key="q", created_at=1000.2,
                               payload={"quiet": True})
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet()
    notifier.round()
    assert [p["notification_id"] for p in notifier.webhook.published] == ["n1"]


def test_l4_notification_pushes_full_layer_content(tmp_path):
    """L4 的整理结果推送的是**完整内容**，不只是事实一句话。

    只推"发生了什么"等于把"依据是什么、哪几层参与了"留在库里；
    收到的人还得回查，推送本身就没完成它的职责。
    """
    db, event_id = _seed(tmp_path)
    with EventStore(db) as store:
        store.add_notification(
            "l4:%s" % (event_id,), event_id, "semantic_update", "整理后的记录",
            dedupe_key="l4", created_at=1000.5,
            payload={"source": "l4", "layer": "l4",
                     "summary": "L1 交接 2 帧；L2 1 条关系；L3 单次理解",
                     "fusion_status": "partial", "fusion_version_id": "v-1",
                     "evidence_refs": ["ev:1"], "recording_refs": ["rec:1"],
                     "layers": {"l1": {"frames": 2}},
                     "evaluation_only": False,
                     # 内部诊断字段不得外推
                     "quiet_reason": "internal_only"})
    notifier = ConvergenceNotifier(str(db), {"webhook": {"url": "http://x"}})
    notifier.webhook = FakeOutlet()
    notifier.round()
    published = [p for p in notifier.webhook.published
                 if p["notification_id"].startswith("l4:")]
    assert len(published) == 1
    payload = published[0]
    assert payload["layer"] == "l4"
    assert payload["summary"].startswith("L1 交接")
    assert payload["fusion_status"] == "partial"
    assert payload["evidence_refs"] == ["ev:1"]
    assert payload["recording_refs"] == ["rec:1"]
    assert payload["layers"] == {"l1": {"frames": 2}}
    assert payload["evaluation_only"] is False
    assert "quiet_reason" not in payload, "内部诊断字段不得外推"
