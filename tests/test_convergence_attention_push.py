"""模型“建议关注”推送：人只在值得看的时候被叫。

- notice/urgent 才推送，quiet 不打扰；
- 确定性兜底只升不降（有人躺倒，模型说不关注也要推）；
- 同一事件同一等级只推一次，等级上升再推；
- 推送分级为 rules 时只进工作台；
- 默认启用安防角色做关注判断，可显式关闭。
"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker
from scam.win11_convergence import _build_policy_config


FRAME = np.full((480, 640, 3), 90, dtype=np.uint8)   # 低于 640×360 的帧不送模型


def _reply(attend, level, desc="一个人在门口徘徊", people="1人，站着",
           category="财产"):
    return ("描述：%s\n人：%s\n关系：无\n关注：%s\n等级：%s\n类别：%s\n"
            "依据：画面中可见\n不确定：无" % (desc, people, attend, level,
                                           category))


class Provider:
    def __init__(self, replies):
        self.replies = list(replies)

    def understand_frames(self, prompt, frames, meta):
        return {"text": self.replies.pop(0)}


def _event(db):
    with EventStore(db) as store:
        return EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0].event_id


def _run(tmp_path, replies, *, quiet_for=None):
    db = str(tmp_path / "events-v3.db")
    event_id = _event(db)
    worker = UnderstandingWorker(db, Provider(replies), model_ref="m",
                                 policy={"role": "guard"})
    if quiet_for is not None:
        worker.attention_quiet = quiet_for
    worker.start()
    for _ in replies:
        before = worker.status()["ok"]
        worker.submit(event_id, FRAME, observed_at=1000.0)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and worker.status()["ok"] <= before:
            time.sleep(0.01)
    worker.close()
    with EventStore(db) as store:
        rows = [dict(r) for r in store.notifications_of(event_id)
                if r["kind"] == "semantic_update"]
    return rows


def test_quiet_judgement_does_not_disturb(tmp_path):
    assert _run(tmp_path, [_reply("否", "提示", people="无人")]) == []


def test_notice_pushes_with_unverified_wording(tmp_path):
    rows = _run(tmp_path, [_reply("是", "注意")])
    assert len(rows) == 1
    assert "模型建议关注（提示·财产）" in rows[0]["text"]
    assert "未核实" in rows[0]["text"]


def test_lying_person_is_escalated_even_if_model_says_no(tmp_path):
    rows = _run(tmp_path, [_reply("否", "提示", desc="一个人倒在地上",
                                  people="1人，躺卧", category="其他")])
    assert len(rows) == 1


def test_same_level_once_then_escalation_pushes_again(tmp_path):
    rows = _run(tmp_path, [_reply("是", "注意"), _reply("是", "注意"),
                           _reply("是", "紧急", category="违法")])
    assert sorted(r["dedupe_key"] for r in rows) == [
        "attention:notice", "attention:urgent"]


def test_rules_only_policy_keeps_attention_in_workbench(tmp_path):
    rows = _run(tmp_path, [_reply("是", "紧急")],
                quiet_for=lambda camera_id: True)
    assert len(rows) == 1
    assert '"quiet": true' in rows[0]["payload"]


def test_guard_policy_is_default_and_can_be_disabled():
    assert _build_policy_config({})["role"] == "guard"
    assert _build_policy_config({"policy": {"role": "nanny"}})["role"] == \
        "nanny"
    assert _build_policy_config({"policy": {"enabled": False}}) is None
