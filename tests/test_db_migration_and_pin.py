# -*- coding: utf-8 -*-
"""测试第 10 项（events.pinned 列与免清理）与第 11 项（事务迁移、半迁移拦截、db.py 备份与只留最近 2 份）。"""

from __future__ import annotations

import glob
import os
import sqlite3
import time

import pytest

import scam.db as legacy_db
from scam import retention
from scam.event_projector import EventProjector
from scam.event_store import (
    SCHEMA_VERSION,
    EventStore,
    backup_before_migration,
    init_schema,
)
from scam.observation import Observation
from scam.recording_refs import record_event_refs
from scam.win11_convergence import ConvergenceRuntime


def _open_and_close_event(store: EventStore, camera_id: str, t_start: float, t_end: float) -> str:
    projector = EventProjector(store)
    decisions = projector.observe(
        Observation.build(
            camera_id=camera_id,
            run_id="r1",
            kind="motion",
            observed_at=t_start,
            frame_id=f"f-{t_start}",
        )
    )
    event_id = [d.event_id for d in decisions if d.action == "opened"][-1]
    store.close_event(event_id, t_end, "quiesce_timeout")
    return event_id


def test_events_pinned_column_migration_and_never_cleaned(tmp_path):
    db_path = tmp_path / "events-v3.db"
    # 先建库，模拟旧表无 pinned 列的情形
    store = EventStore(str(db_path))
    store.close()

    # A version number alone is not an old schema: remove the actual new fields.
    from tests.legacy_event_schema import downgrade_fixture
    with sqlite3.connect(str(db_path)) as old:
        downgrade_fixture(old)
        old.execute('PRAGMA user_version=10')
    EventStore(str(db_path)).close()

    conn = sqlite3.connect(str(db_path))
    try:
        cols = {
            row[0]
            for row in conn.execute("SELECT name FROM pragma_table_info('events')")
        }
        assert "pinned" in cols
    finally:
        conn.close()

    now = time.time()
    old_t = now - 40 * 86400
    with EventStore(str(db_path)) as store:
        pinned_id = _open_and_close_event(store, "cam1", old_t, old_t + 5)
        normal_id = _open_and_close_event(store, "cam1", old_t + 20, old_t + 25)
        assert store.get_event(pinned_id)["pinned"] == 0
        assert store.set_event_pinned(pinned_id, True) is True
        assert store.get_event(pinned_id)["pinned"] == 1

        # closed_events_before 不得返回 pinned 事件
        candidates = store.closed_events_before(now - 7 * 86400)
        assert pinned_id not in candidates
        assert normal_id in candidates

        # delete_events 即使显式传入 pinned_id 也不得删除
        res = store.delete_events([pinned_id])
        assert res["events"] == 0
        assert store.get_event(pinned_id) is not None

    # retention.preview / apply 也不得清理 pinned 事件
    venue = {"events": {"retention_days": 7}}
    plan = retention.plan(str(db_path), events_days=7, evidence_days=7, now=now)
    plan_ids = [e["event_id"] for e in plan["events"]]
    assert pinned_id not in plan_ids
    assert normal_id in plan_ids

    applied = retention.apply(plan, db_path=str(db_path))
    assert applied["events_deleted"] == 1
    with EventStore(str(db_path)) as store:
        assert store.get_event(pinned_id) is not None
        assert store.get_event(normal_id) is None


def test_pinned_event_survives_segment_expiry_in_maintenance(tmp_path):
    now = time.time()
    old_epoch = now - 30 * 86400
    day = time.strftime("%Y-%m-%d", time.localtime(old_epoch))
    seg_dir = tmp_path / "rec" / "cam1" / day
    seg_dir.mkdir(parents=True, exist_ok=True)
    seg_name = time.strftime("seg_%Y%m%d-%H%M%S.mp4", time.localtime(old_epoch))
    seg_path = seg_dir / seg_name
    seg_path.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 256)
    os.utime(seg_path, (old_epoch, old_epoch))

    db_path = tmp_path / "events-v3.db"
    with EventStore(str(db_path)) as store:
        pinned_id = _open_and_close_event(store, "cam1", old_epoch + 5, old_epoch + 15)
        unpinned_id = _open_and_close_event(store, "cam1", old_epoch + 30, old_epoch + 40)
        record_event_refs(store, store.get_event(pinned_id), str(tmp_path / "rec" / "cam1"))
        record_event_refs(store, store.get_event(unpinned_id), str(tmp_path / "rec" / "cam1"))
        store.set_event_pinned(pinned_id, True)

    class _DummyRecorder:
        camera_id = "cam1"
        storage_root = str(tmp_path / "rec" / "cam1")
        retention_days = 7
        cap_gb = None
        current_segment = None

        def maintain(self, now=None):
            return False

        def start(self):
            pass

        def stop(self):
            pass

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(db_path),
        adapter_factory=lambda camera: None,
        recorders=[_DummyRecorder()],
    )
    try:
        summary = runtime.run_maintenance(now=now)
        if summary.get('paused') == 'confirmation_required':
            assert runtime.confirm_cleanup(runtime.health_snapshot()['maintenance']['confirmation_token'])
            summary = runtime.run_maintenance(now=now)
        assert summary["segments_removed"] == 1
        assert summary["events_removed"] == 1
        assert runtime.store.get_event(pinned_id) is not None
        assert runtime.store.get_event(unpinned_id) is None
        assert not runtime.store.recording_refs_of(pinned_id)
        import json
        assert json.loads(runtime.store.get_event(pinned_id)['payload'])['recording_state'] == 'retention_expired'
    finally:
        runtime.store.close()


def test_event_store_init_schema_uses_begin_immediate_and_rejects_half_migrated(tmp_path):
    import scam.event_store as es_mod
    # 确认源码中 init_schema 不再使用 executescript
    import inspect
    src = inspect.getsource(es_mod.init_schema)
    assert "executescript" not in src

    # 构造半迁移状态 1：残留 observations_v11 临时表
    half_path = tmp_path / "half1.db"
    EventStore(str(half_path)).close()
    conn = sqlite3.connect(str(half_path))
    try:
        conn.execute("CREATE TABLE observations_v11 (observation_id TEXT)")
        conn.execute("PRAGMA user_version=10")
        conn.commit()
        with pytest.raises(RuntimeError) as excinfo:
            init_schema(conn)
        msg = str(excinfo.value)
        assert "半迁移" in msg and ".bak-v" in msg
    finally:
        conn.close()

    # 构造半迁移状态 2：user_version=10，但已经有 v11 专属表 recording_refs 且 observations 仍是旧表
    half_path2 = tmp_path / "half2.db"
    EventStore(str(half_path2)).close()
    conn2 = sqlite3.connect(str(half_path2))
    try:
        conn2.execute("PRAGMA foreign_keys=OFF")
        conn2.execute("DROP TABLE observations")
        conn2.execute(
            "CREATE TABLE observations ("
            "observation_id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, "
            "run_id TEXT NOT NULL, frame_id TEXT, observed_at REAL NOT NULL, "
            "time_kind TEXT NOT NULL, kind TEXT NOT NULL, object_ref TEXT, "
            "sub INTEGER NOT NULL DEFAULT 0, payload TEXT NOT NULL, "
            "evidence_refs TEXT NOT NULL DEFAULT '[]', received_at REAL NOT NULL)"
        )
        conn2.execute("PRAGMA user_version=10")
        conn2.commit()
        with pytest.raises(RuntimeError) as excinfo2:
            init_schema(conn2)
        msg2 = str(excinfo2.value)
        assert "半迁移" in msg2 and ".bak-v" in msg2
    finally:
        conn2.close()


def test_db_py_backs_up_before_migration_and_prunes_to_two_backups(tmp_path):
    # 验证 event_store 备份只保留最近 2 份
    es_path = tmp_path / "es.db"
    EventStore(str(es_path)).close()
    conn = sqlite3.connect(str(es_path))
    try:
        b1 = backup_before_migration(conn, 8, now=1000.0)
        os.utime(b1, (1000.0, 1000.0))
        b2 = backup_before_migration(conn, 9, now=2000.0)
        os.utime(b2, (2000.0, 2000.0))
        b3 = backup_before_migration(conn, 10, now=3000.0)
        os.utime(b3, (3000.0, 3000.0))
    finally:
        conn.close()
    es_backups = sorted(glob.glob(str(es_path) + ".bak-v*"))
    assert len(es_backups) == 2
    assert b1 not in es_backups
    assert set(es_backups) == {b2, b3}

    # 验证 scam/db.py 迁移前也做备份，且同样只留最近 2 份
    legacy_path = tmp_path / "legacy.db"
    lconn = legacy_db.connect(str(legacy_path))
    try:
        legacy_db.init_schema(lconn)
        # 模拟旧版本 v6 库升级到 v7
        lconn.execute("PRAGMA user_version=6")
        lconn.commit()
        legacy_db.init_schema(lconn)
        l_backups = glob.glob(str(legacy_path) + ".bak-v*")
        assert len(l_backups) == 1
        assert ".bak-v6-" in l_backups[0]

        # 再模拟两次升级，确认只保留最近 2 份
        for ver, ts in ((5, time.time() + 10), (6, time.time() + 20)):
            lconn.execute(f"PRAGMA user_version={ver}")
            lconn.commit()
            legacy_db.init_schema(lconn)
        l_backups_after = glob.glob(str(legacy_path) + ".bak-v*")
        assert len(l_backups_after) == 2
    finally:
        lconn.close()
