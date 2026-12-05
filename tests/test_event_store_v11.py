"""事件库 v11：迁移前备份、observations 重建、证据链接补齐（幂等）。

只用临时库；绝不触碰用户真实数据目录。
"""

from __future__ import annotations

import glob
import json
import sqlite3

import pytest

from scam.event_store import (SCHEMA_VERSION, EventStore,
                              backfill_evidence_links, init_schema)
from scam.observation import Observation

#: v10 的 observations 结构（time_kind 只允许两种、没有 media_offset_s）。
_V10_OBSERVATIONS = """
CREATE TABLE observations (
  observation_id TEXT PRIMARY KEY,
  camera_id      TEXT NOT NULL,
  run_id         TEXT NOT NULL,
  frame_id       TEXT,
  observed_at    REAL NOT NULL,
  time_kind      TEXT NOT NULL,
  kind           TEXT NOT NULL,
  object_ref     TEXT,
  sub            INTEGER NOT NULL DEFAULT 0,
  payload        TEXT NOT NULL,
  evidence_refs  TEXT NOT NULL DEFAULT '[]',
  received_at    REAL NOT NULL,
  CHECK (kind IN ('change', 'motion', 'object', 'manual')),
  CHECK (time_kind IN ('host_receive', 'source_capture')),
  CHECK (observed_at > 0),
  CHECK (sub >= 0)
);
"""

_EVENT = "a" * 32


def _make_v10(path):
    """造一个 v10 库：旧 observations 结构 + 旧式证据（payload/文件名关联）。"""
    store = EventStore(str(path))
    store.close()
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys=OFF")
    for table in ("event_evidence", "recording_refs", "runs",
                  "evidence_meta"):
        conn.execute("DROP TABLE %s" % table)
    conn.execute("DROP TABLE observations")
    conn.executescript(_V10_OBSERVATIONS)
    conn.execute(
        "INSERT INTO observations VALUES ('o1','cam','r1','f1',1000.0,"
        "'host_receive','motion',NULL,0,'{}','[]',1000.0)")
    conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " t_end, end_reason, state, opened_by_observation, observation_count,"
        " payload, created_at, updated_at) VALUES"
        " (?,'cam','r1',1000.0,1001.0,1001.0,'quiesce_timeout','closed','o1',"
        " 1, ?, 1000.0, 1000.0)",
        (_EVENT, json.dumps({"best_frame_evidence_id": "frame:f1"})))
    conn.execute("INSERT INTO event_observations VALUES (?, 'o1', 'member',"
                 " 1000.0)", (_EVENT,))
    for evidence_id, kind, path in (
            ("frame:f1", "frame", "evidence/events/cam/%s.jpg" % _EVENT),
            ("crop:c1", "crop", "evidence/events/cam/crops/%s_c1.jpg" % _EVENT),
            ("clip:k1", "clip", "evidence/events/cam/clips/%s.mp4" % _EVENT),
            ("crop:x", "crop", "evidence/events/cam/crops/nosuch_c9.jpg")):
        conn.execute(
            "INSERT INTO evidence (evidence_id, camera_id, kind, path, sha256,"
            " size_bytes, state, created_at) VALUES (?,?,?,?,?,1,"
            "'available',1.0)", (evidence_id, "cam", kind, path, "0" * 64))
    conn.execute("PRAGMA user_version=10")
    conn.commit()
    conn.close()


def test_v10_is_backed_up_then_migrated(tmp_path):
    path = tmp_path / "events-v3.db"
    _make_v10(path)
    store = EventStore(str(path))
    try:
        assert store.conn.execute(
            "PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 13
        backups = glob.glob(str(path) + ".bak-v10-*")
        assert len(backups) == 1, "迁移前必须留一份 v10 备份"
        old = sqlite3.connect(backups[0])
        try:
            assert old.execute("PRAGMA user_version").fetchone()[0] == 10
            assert old.execute(
                "SELECT COUNT(*) FROM observations").fetchone()[0] == 1
        finally:
            old.close()
        # 旧观察原样保留，新列为空。
        row = store.get_observation("o1")
        assert row["time_kind"] == "host_receive"
        assert row["media_offset_s"] is None
        # 新时间类型可以写入了。
        store.record_observation(Observation.build(
            camera_id="cam", run_id="r2", kind="motion", observed_at=5.0,
            frame_id="g1", time_kind="media_relative", media_offset_s=5.0))
        # 证据链接按 payload / 文件名补齐，无主证据不猜归属。
        links = {(r["evidence_id"], r["role"])
                 for r in store.evidence_of(_EVENT)}
        assert links == {("frame:f1", "best_frame"), ("crop:c1", "crop"),
                         ("clip:k1", "clip")}
        assert store.conn.execute(
            "SELECT COUNT(*) FROM event_evidence WHERE evidence_id='crop:x'"
        ).fetchone()[0] == 0
        # 外键仍然完整。
        assert store.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        store.close()


def test_backfill_is_idempotent(tmp_path):
    path = tmp_path / "events-v3.db"
    _make_v10(path)
    EventStore(str(path)).close()
    conn = sqlite3.connect(str(path))
    try:
        assert backfill_evidence_links(conn) == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM event_evidence").fetchone()[0] == 3
    finally:
        conn.close()


def test_reopen_current_version_makes_no_new_backup(tmp_path):
    path = tmp_path / "events-v3.db"
    EventStore(str(path)).close()
    EventStore(str(path)).close()
    assert glob.glob(str(path) + ".bak-*") == []


def test_failed_precheck_keeps_version_and_makes_no_backup(tmp_path):
    path = tmp_path / "broken.db"
    EventStore(str(path)).close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("DROP TABLE observations")
        conn.execute("CREATE TABLE observations (observation_id TEXT)")
        conn.execute("PRAGMA user_version=10")
        conn.commit()
        with pytest.raises(RuntimeError):
            init_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10
    finally:
        conn.close()
    assert glob.glob(str(path) + ".bak-*") == []


def test_payload_merge_keeps_other_keys(tmp_path):
    store = EventStore(str(tmp_path / "e.db"))
    try:
        store.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
            " state, opened_by_observation, payload, created_at, updated_at)"
            " VALUES ('e1','cam','r',1.0,1.0,'open','o', ?, 1.0, 1.0)",
            (json.dumps({"label": "快递"}),))
        store.conn.commit()
        store.merge_event_payload("e1", {"best_frame_evidence_id": "frame:x"})
        payload = json.loads(store.get_event("e1")["payload"])
        assert payload == {"label": "快递", "best_frame_evidence_id": "frame:x"}
        assert store.merge_event_payload("missing", {"a": 1}) is False
    finally:
        store.close()


def test_delete_events_cascades_and_reports_orphans(tmp_path):
    path = tmp_path / "events-v3.db"
    _make_v10(path)
    store = EventStore(str(path))
    try:
        store.add_description("d1", _EVENT, 1, "vlm", "有人经过", "low")
        store.add_notification("n1", _EVENT, "initial_fact", "变化")
        store.add_recording_ref("ref1", _EVENT, "cam", str(tmp_path / "s.mp4"),
                                900.0, 99.0, 103.0, 999.0, 1003.0)
        result = store.delete_events([_EVENT])
        assert result["events"] == 1
        assert sorted(result["orphan_evidence"]) == sorted([
            "evidence/events/cam/%s.jpg" % _EVENT,
            "evidence/events/cam/crops/%s_c1.jpg" % _EVENT,
            "evidence/events/cam/clips/%s.mp4" % _EVENT])
        for table in ("events", "description_versions", "notifications",
                      "recording_refs", "event_evidence",
                      "event_observations", "observations"):
            assert store.conn.execute(
                "SELECT COUNT(*) FROM %s" % table).fetchone()[0] == 0, table
        # 无主证据（不属于被删事件）保留。
        assert store.conn.execute(
            "SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    finally:
        store.close()


def test_shared_evidence_survives_partial_delete(tmp_path):
    """内容哈希证据被两个事件引用：只删一个事件时证据必须保留。"""
    store = EventStore(str(tmp_path / "e.db"))
    try:
        for event_id, camera in (("e1", "cam1"), ("e2", "cam2")):
            store.conn.execute(
                "INSERT INTO events (event_id, camera_id, run_id, t_start,"
                " t_last, state, opened_by_observation, created_at,"
                " updated_at) VALUES (?, ?,'r',1.0,1.0,'open','o',1,1)",
                (event_id, camera))
        store.record_evidence("frame:s", "cam", "frame",
                              "evidence/blobs/ab/ab.jpg", "ab" * 32, 3)
        store.link_evidence("e1", "frame:s", "best_frame")
        store.link_evidence("e2", "frame:s", "best_frame")
        result = store.delete_events(["e1"])
        assert result["orphan_evidence"] == []
        assert [r["evidence_id"] for r in store.evidence_of("e2")] == [
            "frame:s"]
    finally:
        store.close()


def test_runs_keep_time_base_on_resume(tmp_path):
    store = EventStore(str(tmp_path / "e.db"))
    try:
        store.begin_run("run1", "file-a", mode="analyze",
                        time_kind="media_relative", media_anchor=1000.0)
        store.update_run_progress("run1", watermark_offset_s=12.0, frames=10)
        store.update_run_progress("run1", watermark_offset_s=3.0)
        store.finish_run("run1", "interrupted")
        row = store.begin_run("run1", "file-a", mode="analyze",
                              time_kind="media_relative", media_anchor=5555.0)
        assert row["media_anchor"] == 1000.0      # 重跑沿用原锚点
        assert row["watermark_offset_s"] == 13.0  # 流水位只增不减
        assert row["state"] == "running"
    finally:
        store.close()


def test_live_watermark_ignores_media_runs(tmp_path):
    store = EventStore(str(tmp_path / "e.db"))
    try:
        store.record_observation(Observation.build(
            camera_id="cam", run_id="live", kind="motion",
            observed_at=1000.0, frame_id="a"))
        store.record_observation(Observation.build(
            camera_id="cam", run_id="file", kind="motion",
            observed_at=9000.0, frame_id="b", time_kind="media_attested",
            media_offset_s=1.0))
        assert store.latest_observed_at("cam") == 1000.0
        assert store.latest_observed_at("cam", run_id="file") == 9000.0
    finally:
        store.close()
