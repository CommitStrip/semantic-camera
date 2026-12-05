"""慢系统落库：一条描述（理解）+ 一条最终记录（L4），失败不影响事件。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_pipeline import EnhancementPipeline, L4Result
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "画面中有一名人员"}


class BoomProvider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise RuntimeError("vlm_down")


def _event(db, with_objects=True):
    """建事件；with_objects 时带上两个对象观察（L2 才有材料可推理）。"""
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if with_objects:
            for oid, ref, box in (
                    ("o-p1", "p1", [0.10, 0.10, 0.20, 0.30]),
                    ("o-c1", "c1", [0.45, 0.45, 0.20, 0.20])):
                store.conn.execute(
                    "insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind,"
                    " object_ref, sub, payload, evidence_refs, received_at)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, "cam1", "r1", "f1", 1000.0, "host_receive",
                     "object", ref, 0,
                     json.dumps({"bbox": box, "cls": "person"}), "[]",
                     1000.0))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", 1000.0))
            store.conn.commit()
        return event


def _frame():
    return np.zeros((360, 640, 3), np.uint8)


def _run(db, worker, event, frame=None):
    worker.start()
    try:
        # 第 52 轮：提交必须带源帧身份与真实采样时刻。
        # 删掉"猜框"路径后，没有源帧身份就拿不到框，L2 会被 skip。
        # 时刻取自事件自己的 t_start，不另造时间。
        stamp = None
        try:
            with EventStore(str(db)) as store:
                row = store.get_event(event)
                if row is not None:
                    stamp = row["t_start"]
        except Exception:  # noqa: BLE001
            stamp = None
        worker.submit(event, frame if frame is not None else _frame(),
                      observed_at=stamp,
                      source_frames=([{"source_id": "frame:cam1:run1:%.3f" % stamp,
                                       "observed_at": stamp,
                                       "camera_id": "cam1",
                                       "run_id": "run1",
                                       "facts": ()}] if stamp is not None
                                      else None))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.01)
        time.sleep(0.2)
    finally:
        worker.close()


def test_l4_final_record_is_appended_after_the_description(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    order = []
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda context: (order.append("l2")
                                   or [("p", "hold", "cup")]),
        l4_fuser=lambda context, relations: (
            order.append("l4") or L4Result(text="人员手持杯子（整理）")))
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    assert len(versions) == 2, versions
    assert versions[0]["text"] == "画面中有一名人员"
    assert versions[0]["model_ref"] == "m"
    final = versions[1]
    assert final["text"] == "人员手持杯子（整理）"
    payload = json.loads(final["payload"])
    assert payload["stage"] == "final"
    assert payload["layer"] == "l4"
    assert order == ["l2", "l4"]


def test_l2_failure_keeps_the_model_description(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")

    def boom(_context):
        raise RuntimeError("l2_down")

    worker.enhancement = EnhancementPipeline(l2_runner=boom)
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = store.description_versions(event)
    assert len(versions) == 1
    assert versions[0]["text"] == "画面中有一名人员"


def test_enhancement_never_blocks_the_description(tmp_path):
    """增强抛异常时描述必须已经存在，且事件状态不受影响。"""
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda c: (_ for _ in ()).throw(ValueError("x")),
        l4_fuser=lambda c, r: (_ for _ in ()).throw(ValueError("y")))
    _run(db, worker, event)
    with EventStore(db) as store:
        assert store.description_versions(event)
        assert store.get_event(event) is not None


def test_model_failure_means_no_description_and_no_final_record(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), BoomProvider(), model_ref="m")
    called = []
    worker.enhancement = EnhancementPipeline(
        l4_fuser=lambda c, r: called.append(1) or L4Result(text="不应到达"))
    _run(db, worker, event)
    with EventStore(db) as store:
        assert store.description_versions(event) == []
    assert called == [], "理解失败时不得产出最终记录"


def test_final_record_is_labeled_as_local_fusion(tmp_path):
    """最终记录由本地 L2/L4 整理产出，不得标成云端理解模型。

    标错会让成本核算以为又调了一次云端，也会让质量评估把本地整理
    的结果算进云端模型的表现。
    """
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(),
                                 model_ref="cloud:deepseek-flash")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda context: [("p", "hold", "cup")],
        l4_fuser=lambda context, relations: L4Result(
            text="人员手持杯子（整理）"))
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    assert len(versions) == 2
    final = versions[-1]
    assert final["model_ref"] == "local-fusion"
    payload = json.loads(final["payload"])
    assert payload["layers"]["l2"]["status"] == "ok"


def test_description_keeps_actual_provider_label(tmp_path):
    """描述必须记真实产出它的模型。"""
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(),
                                 model_ref="cloud:deepseek-flash")
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    assert versions[0]["model_ref"] == "cloud:deepseek-flash"
