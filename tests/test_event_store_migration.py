"""事件库版本迁移：旧库可升级，新库与残缺库必须拒绝。"""

from __future__ import annotations

import sqlite3

import pytest

from scam.event_store import (MIGRATABLE_FROM, SCHEMA_VERSION, EventStore,
                              init_schema)


def _make_current(path):
    """建一个当前版本的空库。"""
    store = EventStore(str(path))
    store.close()
    return path


def test_fresh_database_reports_current_version(tmp_path):
    path = _make_current(tmp_path / "fresh.db")
    conn = sqlite3.connect(str(path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            SCHEMA_VERSION
    finally:
        conn.close()


def test_previous_version_is_migrated_in_place(tmp_path):
    """结构一致的前一版本必须能直接升级，否则一次版本号变更就让老用户开不了库。"""
    path = _make_current(tmp_path / "old.db")
    conn = sqlite3.connect(str(path))
    try:
        # 写入一条数据，确认迁移不丢数据。
        conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start,"
            " t_last, state, opened_by_observation, kinds_seen,"
            " object_refs, payload, created_at, updated_at) VALUES"
            " ('e1','cam1','r1',1.0,1.0,'open','obs1','[]','[]',"
            "  '{}',1.0,1.0)")
        conn.execute("PRAGMA user_version=4")
        conn.commit()
        from tests.legacy_event_schema import downgrade_fixture
        downgrade_fixture(conn)
    finally:
        conn.close()
    conn = sqlite3.connect(str(path))
    try:
        init_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == \
            SCHEMA_VERSION
        assert conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        conn.close()


def test_newer_database_is_rejected(tmp_path):
    """库比程序新时必须拒绝：降级运行的结构是未知的。"""
    path = _make_current(tmp_path / "newer.db")
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA user_version=%d" % (SCHEMA_VERSION + 1,))
        conn.commit()
        with pytest.raises(RuntimeError):
            init_schema(conn)
    finally:
        conn.close()


def test_unknown_older_version_is_rejected(tmp_path):
    """不在迁移白名单里的旧版本必须拒绝，不能一律当可用。"""
    path = _make_current(tmp_path / "ancient.db")
    unknown = min(MIGRATABLE_FROM) - 1
    assert unknown > 0, "需要一个未收录的历史版本号用于测试"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA user_version=%d" % (unknown,))
        conn.commit()
        with pytest.raises(RuntimeError):
            init_schema(conn)
    finally:
        conn.close()


def test_broken_structure_is_not_blessed(tmp_path):
    """结构残缺的旧库不能被"升级版本号"掩盖。"""
    path = _make_current(tmp_path / "broken.db")
    conn = sqlite3.connect(str(path))
    try:
        # 造出缺列的 observations，再把版本号压回可迁移版本。
        conn.execute("DROP TABLE observations")
        conn.execute("CREATE TABLE observations (observation_id TEXT)")
        conn.execute("PRAGMA user_version=4")
        conn.commit()
        with pytest.raises(RuntimeError):
            init_schema(conn)
        # 关键：失败时不得把版本号提升。
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    finally:
        conn.close()


def test_migratable_list_is_documented():
    """迁移白名单必须是非空元组，避免误写成单个 int。"""
    assert isinstance(MIGRATABLE_FROM, tuple)
    assert MIGRATABLE_FROM
    assert all(isinstance(v, int) and v > 0 for v in MIGRATABLE_FROM)
    assert SCHEMA_VERSION not in MIGRATABLE_FROM
