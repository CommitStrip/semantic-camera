"""字段落库审计：每个写入 API 的关键字段必须能原样读回。

背景：曾发现 save_crop_image 的 payload 参数接收后从未落库，
表现为「代码在记录、测试也过，但数据库里根本没有」。本文件把
这类静默丢弃变成可失败的断言。
"""

from __future__ import annotations

import json

import numpy as np

from scam.convergence_evidence import save_crop_image, save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_event_payload_roundtrip(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        row = store.get_event(event)
        # 事件创建时 payload 允许为空；若存在则必须是合法 JSON。
        if row["payload"] is not None:
            json.loads(row["payload"])


def test_description_payload_roundtrip(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        store.add_description("d1", event, 1, "vlm", "描述", "low",
                              model_ref="m", t_created=1001.0,
                              payload={"kind": "observation", "extra": "x"})
        row = dict(store.description_versions(event)[0])
    payload = json.loads(row["payload"])
    assert payload["extra"] == "x"


def test_notification_payload_roundtrip(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    with EventStore(db) as store:
        store.conn.execute(
            "insert into notifications (notification_id, event_id, kind,"
            " dedupe_key, channel, t_event, created_at, state, text, payload)"
            " values (?,?,?,?,?,?,?,?,?,?)",
            ("n1", event, "initial_fact", "", "workbench", 1000.0, 1001.0,
             "available", "提醒", json.dumps({"k": 1})))
        store.conn.commit()
        row = dict(store.conn.execute(
            "SELECT payload FROM notifications WHERE notification_id='n1'"
        ).fetchone())
    assert json.loads(row["payload"])["k"] == 1


def test_frame_evidence_fields_roundtrip(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    evidence_id, error = save_event_frame(
        str(db), "cam1", event, np.full((360, 640, 3), 90, np.uint8),
        observed_at=1000.0)
    assert error is None
    with EventStore(db) as store:
        row = dict(store.conn.execute(
            "SELECT camera_id, kind, path, sha256, size_bytes, state"
            " FROM evidence WHERE evidence_id=?", (evidence_id,)).fetchone())
    assert row["kind"] == "frame"
    assert row["camera_id"] == "cam1"
    assert len(row["sha256"]) == 64
    assert row["size_bytes"] > 0
    assert row["state"] == "available"


def test_crop_payload_really_persisted(tmp_path):
    """曾在此处静默丢弃 payload；现在必须能从旁挂表读回。"""
    db = tmp_path / "e.db"
    event = _event(db)
    payload = {"upscale_decision": {"should_upscale": False,
                                    "reason": "already_sharp"},
               "note": "审计"}
    evidence_id, error = save_crop_image(
        str(db), "cam1", event, np.full((60, 80, 3), 128, np.uint8),
        crop_id="c0", payload=payload, observed_at=1000.0)
    assert error is None
    with EventStore(db) as store:
        row = store.conn.execute(
            "SELECT meta FROM evidence_meta WHERE evidence_id=?",
            (evidence_id,)).fetchone()
    assert row is not None, "payload 必须真的落库"
    meta = json.loads(row["meta"])
    assert meta["upscale_decision"]["reason"] == "already_sharp"
    assert meta["note"] == "审计"


def test_crop_without_payload_does_not_create_meta(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    evidence_id, error = save_crop_image(
        str(db), "cam1", event, np.full((60, 80, 3), 128, np.uint8),
        crop_id="c1", observed_at=1000.0)
    assert error is None
    with EventStore(db) as store:
        # evidence_meta 是懒创建表：没有 payload 时表可能根本不存在。
        exists = store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='evidence_meta'").fetchone()
        row = None
        if exists:
            row = store.conn.execute(
                "SELECT 1 FROM evidence_meta WHERE evidence_id=?",
                (evidence_id,)).fetchone()
    assert row is None
