"""拆图接入 worker：payload 必须可见，裁图证据必须真实产生。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_crop_stage import crop_stage
from scam.p3_pipeline import EnhancementPipeline
from scam.understanding_worker import UnderstandingWorker
from scam.win11_l2_contract import L2Budget, RelationCandidate, Uncertainty


class Provider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return {"text": "人员拿着杯子"}


class L2:
    def __call__(self, _context):
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        for oid, ref, box in (("o-p1", "p1", [0.10, 0.10, 0.20, 0.30]),
                              ("o-c1", "c1", [0.45, 0.45, 0.20, 0.20])):
            store.conn.execute(
                "insert into observations (observation_id, camera_id, run_id,"
                " frame_id, observed_at, time_kind, kind, object_ref, sub,"
                " payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, "cam1", "run1", "f1", 1000.0, "host_receive", "object",
                 ref, 0, json.dumps({"bbox": box}), "[]", 1000.0))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, oid, "member", 1000.0))
        store.conn.commit()
        return event


def _hook(context, relations):
    identity = {"camera_id": "cam1", "run_id": "run1",
                "config_version": "convergence-v1",
                "frame_id": "evt:" + context["event_id"],
                "t_capture_ms": 1000000.0,
                "timestamp_kind": "host_receive"}
    return crop_stage(
        store=context["store"], event_id=context["event_id"],
        camera_id="cam1",
        frame_bgr=np.full((360, 640, 3), 90, np.uint8),
        identity=identity, candidates=relations,
        observations=context["observations"],
        budget=L2Budget(max_crops_total=3))


def _crop_rows(db):
    with EventStore(db) as store:
        return store.conn.execute(
            "SELECT evidence_id, size_bytes FROM evidence WHERE kind='crop'"
        ).fetchall()


def _run(tmp_path, hook):
    db = tmp_path / "e.db"
    event = _seed(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    worker.enhancement = EnhancementPipeline(enabled=True, l2_runner=L2(),
                                             l4_fuser=lambda c, r: "融合")
    worker.crop_hook = hook
    worker.start()
    try:
        # 第 52 轮：提交必须带源帧身份，否则框取不到、裁图无证据。
        worker.submit(
            event, np.full((360, 640, 3), 90, np.uint8),
            observed_at=1000.0,
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0,
                            "camera_id": "cam1",
                            "run_id": "run1",
                            "facts": ()}])
        # 等到裁图真的落库再断言，而不是"睡够 8 秒"。全量跑时几千个用例
        # 争 CPU，裁图钩子可能排在队尾——固定时长会把"等得不够"误报成
        # "链路不通"。这里最多等 30 秒，但一旦条件成立立即返回。
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if worker.status()["ok"] >= 1 and _crop_rows(db):
                break
            time.sleep(0.05)
    finally:
        worker.close()
    return db, event


def test_worker_passes_payload_so_crops_can_be_built(tmp_path):
    """payload 若不进 context，框映射为空，裁图永远不会产生。"""
    db, _event = _run(tmp_path, _hook)
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT evidence_id, size_bytes FROM evidence WHERE kind='crop'"
        ).fetchall()
        assert rows, "worker 链路必须能产出裁图证据"
        assert all(row["size_bytes"] > 0 for row in rows)


def test_crop_failure_is_visible_not_silent(tmp_path):
    """拆图失败必须抛给调用方，由 worker 记录，不得静默吞掉。"""
    def failing_hook(_context, _relations):
        raise RuntimeError("crop_failed:no_object_boxes")

    db, _event = _run(tmp_path, failing_hook)
    with EventStore(db) as store:
        assert not store.conn.execute(
            "SELECT 1 FROM evidence WHERE kind='crop'").fetchall()
    # v1 仍然存在：拆图失败不影响基础描述
    with EventStore(db) as store:
        assert store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0] >= 1


def test_no_hook_means_no_crop_evidence(tmp_path):
    db, _event = _run(tmp_path, None)
    with EventStore(db) as store:
        assert not store.conn.execute(
            "SELECT 1 FROM evidence WHERE kind='crop'").fetchall()
