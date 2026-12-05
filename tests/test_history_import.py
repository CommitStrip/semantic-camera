"""历史导入测试：合成旧 schema + 脱敏副本，不碰本机真实数据库。

覆盖：只读旧库、目标已存在拒绝、完整映射（事件/观察/描述/提醒/规则/证据）、
失败回滚不留目标、重复导入拒绝、旧库字节不变。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from scam.event_store import EventStore
from scam.history_import import HistoryImportError, import_history

LEGACY_DDL = """
CREATE TABLE events (event_id TEXT PRIMARY KEY, camera TEXT, kind TEXT,
  t_processed TEXT, t_source REAL, cls TEXT, conf REAL, zone_id TEXT,
  template TEXT, short_name TEXT, detail TEXT, rationale TEXT, payload TEXT);
CREATE TABLE tracked_objects (object_id TEXT PRIMARY KEY, camera TEXT NOT NULL,
  t_start REAL NOT NULL, t_last REAL NOT NULL, t_end REAL, end_reason TEXT,
  cls TEXT NOT NULL, max_conf REAL, zones TEXT NOT NULL DEFAULT '[]',
  review_id TEXT, best_frame_path TEXT, best_frame_t REAL, payload TEXT);
CREATE TABLE review_segments (review_id TEXT PRIMARY KEY, camera TEXT NOT NULL,
  t_start REAL NOT NULL, t_last REAL NOT NULL, t_end REAL, end_reason TEXT,
  severity TEXT NOT NULL DEFAULT 'detection',
  reviewed INTEGER NOT NULL DEFAULT 0, object_ids TEXT NOT NULL DEFAULT '[]',
  semantic_event_ids TEXT NOT NULL DEFAULT '[]', payload TEXT);
CREATE TABLE semantic_events (semantic_event_id TEXT PRIMARY KEY,
  camera TEXT NOT NULL, review_id TEXT, object_id TEXT, t_start REAL NOT NULL,
  t_last REAL NOT NULL, t_end REAL, end_reason TEXT,
  state TEXT NOT NULL DEFAULT 'open', zone_id TEXT, template TEXT NOT NULL,
  severity TEXT NOT NULL DEFAULT 'medium', cls TEXT, conf REAL,
  short_name TEXT, detail TEXT, rationale TEXT,
  evidence_state TEXT NOT NULL DEFAULT 'metadata_only',
  best_frame_path TEXT, payload TEXT);
CREATE TABLE evidence_assets (asset_id TEXT PRIMARY KEY, owner_type TEXT NOT NULL,
  owner_id TEXT NOT NULL, camera TEXT NOT NULL, kind TEXT NOT NULL,
  path TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'available',
  mime TEXT NOT NULL, t_start REAL, t_end REAL, score REAL,
  size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, created_at REAL NOT NULL,
  updated_at REAL NOT NULL, metadata TEXT);
CREATE TABLE event_facts (event_id TEXT PRIMARY KEY, camera TEXT NOT NULL,
  object_id TEXT NOT NULL, review_id TEXT, t_start REAL NOT NULL,
  t_last REAL NOT NULL, t_end REAL, end_reason TEXT,
  state TEXT NOT NULL DEFAULT 'open', cls TEXT NOT NULL, max_conf REAL,
  bbox_first TEXT, bbox_last TEXT,
  evidence_state TEXT NOT NULL DEFAULT 'metadata_only',
  best_frame_path TEXT, payload TEXT);
CREATE TABLE event_descriptions (description_id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL, version INTEGER NOT NULL, source TEXT NOT NULL,
  text TEXT NOT NULL, uncertainty TEXT NOT NULL DEFAULT 'confirmed',
  evidence_refs TEXT NOT NULL DEFAULT '[]', t_created REAL NOT NULL,
  payload TEXT);
CREATE TABLE event_notifications (notification_id TEXT PRIMARY KEY,
  event_id TEXT NOT NULL, kind TEXT NOT NULL,
  dedupe_key TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT 'workbench',
  t_event REAL, created_at REAL NOT NULL, acknowledged_at REAL,
  user_confirmed_at REAL, state TEXT NOT NULL DEFAULT 'generated',
  text TEXT NOT NULL, payload TEXT);
CREATE TABLE event_escalations (event_id TEXT NOT NULL,
  semantic_event_id TEXT NOT NULL, t_linked REAL NOT NULL, payload TEXT,
  PRIMARY KEY (event_id, semantic_event_id));
"""


def _seed(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(LEGACY_DDL)
    conn.execute(
        "INSERT INTO tracked_objects (object_id,camera,t_start,t_last,cls,"
        " max_conf,zones,review_id,best_frame_path) VALUES"
        " ('obj-1','cam1',100.0,120.0,'person',0.9,'[\"z1\"]','rev-1',"
        " 'storage/evidence/f1.jpg')")
    conn.execute(
        "INSERT INTO review_segments (review_id,camera,t_start,t_last,t_end,"
        " end_reason,severity,reviewed,object_ids,semantic_event_ids)"
        " VALUES ('rev-1','cam1',100.0,120.0,125.0,'track-lost','alert',1,"
        " '[\"obj-1\"]','[\"sem-1\"]')")
    conn.execute(
        "INSERT INTO semantic_events (semantic_event_id,camera,review_id,"
        " object_id,t_start,t_last,t_end,end_reason,state,zone_id,template,"
        " severity,cls,conf,short_name,detail,evidence_state,payload)"
        " VALUES ('sem-1','cam1','rev-1','obj-1',100.0,120.0,125.0,"
        " 'track-lost','closed','z1','enter-dwell','high','person',0.9,"
        " '人员进入','检测到人员进入','image_only','{\"k\":1}')")
    conn.execute(
        "INSERT INTO event_facts (event_id,camera,object_id,review_id,t_start,"
        " t_last,t_end,end_reason,state,cls,max_conf,bbox_first,bbox_last,"
        " evidence_state,best_frame_path,payload) VALUES"
        " ('fact-1','cam1','obj-1','rev-1',100.0,120.0,125.0,'track-lost',"
        " 'closed','person',0.9,'[0.1,0.1,0.2,0.2]','[0.1,0.1,0.2,0.2]',"
        " 'image_only','storage/evidence/f1.jpg','{\"x\":1}')")
    conn.execute(
        "INSERT INTO event_descriptions (description_id,event_id,version,source,"
        " text,uncertainty,evidence_refs,t_created,payload) VALUES"
        " ('desc-1','fact-1',1,'initial_observation','画面中出现 person',"
        " 'confirmed','[\"asset-1\"]',101.0,NULL),"
        " ('desc-2','fact-1',2,'vlm','模型补充描述','low','[]',110.0,NULL)")
    conn.execute(
        "INSERT INTO event_notifications (notification_id,event_id,kind,"
        " dedupe_key,channel,t_event,created_at,acknowledged_at,state,text)"
        " VALUES ('notif-1','fact-1','initial_fact','','workbench',100.0,"
        " 100.5,101.0,'available','画面中出现 person')")
    conn.execute(
        "INSERT INTO evidence_assets (asset_id,owner_type,owner_id,camera,kind,"
        " path,state,mime,t_start,size_bytes,sha256,created_at,updated_at)"
        " VALUES ('asset-1','tracked_object','obj-1','cam1','clean_best_frame',"
        " 'storage/evidence/f1.jpg','available','image/jpeg',100.0,2048,"
        " 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',"
        " 100.5,100.5)")
    conn.commit()
    conn.close()


@pytest.fixture()
def legacy_db(tmp_path):
    path = tmp_path / "legacy.db"
    _seed(path)
    return path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_full_import_maps_all_layers(legacy_db, tmp_path):
    before = _digest(legacy_db)
    target = tmp_path / "events.db"
    report = import_history(legacy_db, target)

    assert report["imported"] is True
    assert report["counts"] == {
        "events": 1, "observations": 1, "evidence": 1,
        "descriptions": 2, "notifications": 1, "rule_decisions": 1}
    # track-lost 不是新库白名单原因：必须显式记录映射，不能静默丢失。
    assert report["conflicts"] == [{
        "kind": "end_reason_mapped", "event_id": "fact-1",
        "legacy": "track-lost", "mapped": "manual_close"}]
    assert report["unmapped"] == []
    assert _digest(legacy_db) == before        # 旧库字节不变

    with EventStore(target) as store:
        event = store.get_event("fact-1")
        assert event["state"] == "closed"
        assert event["end_reason"] == "manual_close"   # 未知旧原因显式映射
        assert json.loads(event["object_refs"]) == ["obj-1"]
        assert len(store.description_versions("fact-1")) == 2
        assert [row["version"] for row in
                store.description_versions("fact-1")] == [1, 2]
        assert len(store.notifications_of("fact-1")) == 1
        decisions = store.rule_decisions_of("fact-1")
        assert len(decisions) == 1
        assert decisions[0]["rule_ref"] == "enter-dwell"
        evidence = store.conn.execute(
            "SELECT * FROM evidence WHERE evidence_id=?",
            ("legacy-evidence:asset-1",)).fetchone()
        assert evidence is not None and evidence["kind"] == "frame"


def test_unknown_end_reason_is_recorded_as_conflict(legacy_db, tmp_path):
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("UPDATE event_facts SET end_reason='legacy-unknown'")
    conn.commit()
    conn.close()
    report = import_history(legacy_db, tmp_path / "events.db")
    assert report["conflicts"] == [{
        "kind": "end_reason_mapped", "event_id": "fact-1",
        "legacy": "legacy-unknown", "mapped": "manual_close"}]


def test_target_must_not_exist(legacy_db, tmp_path):
    target = tmp_path / "events.db"
    target.write_bytes(b"existing")
    with pytest.raises(HistoryImportError, match="拒绝覆盖"):
        import_history(legacy_db, target)
    assert target.read_bytes() == b"existing"


def test_missing_legacy_table_rejected_without_target(tmp_path):
    legacy = tmp_path / "broken.db"
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE event_facts (event_id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    target = tmp_path / "events.db"
    with pytest.raises(HistoryImportError, match="缺少必需表"):
        import_history(legacy, target)
    assert not target.exists()


def test_failure_rolls_back_and_removes_new_target(legacy_db, tmp_path,
                                                  monkeypatch):
    import scam.history_import as history_import

    def boom(*args, **kwargs):
        raise RuntimeError("simulated import failure")

    monkeypatch.setattr(history_import, "_import_rows", boom)
    target = tmp_path / "events.db"
    with pytest.raises(RuntimeError, match="simulated import failure"):
        import_history(legacy_db, target)
    assert not target.exists()


def test_second_import_to_same_target_rejected(legacy_db, tmp_path):
    target = tmp_path / "events.db"
    import_history(legacy_db, target)
    with pytest.raises(HistoryImportError, match="拒绝覆盖"):
        import_history(legacy_db, target)


def test_orphan_semantic_event_reported(legacy_db, tmp_path):
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("UPDATE semantic_events SET review_id='missing-review'")
    conn.commit()
    conn.close()
    report = import_history(legacy_db, tmp_path / "events.db")
    assert {"kind": "semantic_event_without_event",
            "semantic_event_id": "sem-1"} in report["unmapped"]
