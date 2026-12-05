"""停机丢弃的理解任务必须可解释，不能静默消失。"""

from __future__ import annotations

import queue
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class _Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        time.sleep(0.4)
        return {"text": "画面中有一名人员"}


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_close_returns_abandoned_items(tmp_path):
    """停机时未处理的任务要**返回**给调用方，而不是静默丢弃。

    同一事件同一阶段的重复提交会被合并（单飞），因此这里用
    **不同事件**验证"每个未处理任务都被返回"。
    """
    db = tmp_path / "e.db"
    events = []
    with EventStore(db) as store:
        projector = EventProjector(store)
        for index in range(3):
            decisions = projector.observe(Observation.build(
                camera_id="cam1", run_id="r1", kind="motion",
                observed_at=1000.0 + index * 10, frame_id="f%d" % index))
            opened = [d.event_id for d in decisions if d.action == "opened"]
            if opened:
                events.append(opened[-1])
    worker = UnderstandingWorker(str(db), _Provider(), model_ref="m")
    frame = np.full((360, 640, 3), 90, np.uint8)
    for event in events:
        worker.submit(event, frame, frames=[frame])
    abandoned = worker.close(drain_timeout_s=0.0)
    assert isinstance(abandoned, list)
    assert len(abandoned) == len(events), (len(abandoned), len(events))
    assert all(item.get("event_id") in events for item in abandoned)


def test_abandoned_tasks_recorded_as_dropped(tmp_path):
    """被丢弃的任务必须落成可解释状态（复用既有 dropped 结局）。

    记录由运行时在关库前统一写一次；worker 自己只返回条目，
    不直接写库——否则同一事件会出现两条重复记录。
    """
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), _Provider(), model_ref="m")
    frame = np.full((360, 640, 3), 90, np.uint8)
    worker.submit(event, frame, frames=[frame])
    abandoned = worker.close(drain_timeout_s=0.0)
    assert abandoned, "停机应返回未处理任务"
    # 模拟运行时的统一补写
    with EventStore(db) as store:
        for item in abandoned:
            store.record_understanding_attempt(
                "att:%s:abandoned" % item["event_id"], item["event_id"],
                "dropped",
                detail="停机时仍未处理（算力不足或排队过长），"
                       "本事件没有产出描述")
        rows = store.understanding_attempts_of(event)
    outcomes = [row["outcome"] for row in rows]
    assert "dropped" in outcomes, outcomes
    assert outcomes.count("dropped") == 1, "不得重复记录"
    details = " ".join(str(row["detail"] or "") for row in rows)
    assert "停机" in details and "没有产出描述" in details


def test_stats_report_abandoned_count(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), _Provider(), model_ref="m")
    frame = np.full((360, 640, 3), 90, np.uint8)
    worker.submit(event, frame, frames=[frame])
    worker.close(drain_timeout_s=0.0)
    status = worker.status()
    assert status.get("abandoned") == 1
    assert status.get("last_error") == "abandoned_on_stop"
