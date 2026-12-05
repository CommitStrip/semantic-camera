"""第 44 轮：事件库必须自带 zones 表，工作台才能保存区域。

缺陷：Win11 运行时用 EventStore 初始化事件库，其 _DDL 当时没有 zones 表；
而工作台 save_zones() 直接 INSERT 进去 -> OperationalError: no such table。
区域专项测试用 db.init_schema() 建库（会建 zones），因此长期掩盖了它。
"""
from __future__ import annotations

import os

import pytest

from scam.event_store import SCHEMA_VERSION, EventStore
from scam.server import WorkbenchState, WorkbenchDbUnavailable


def _tables(path):
    import sqlite3
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
    finally:
        conn.close()


def test_fresh_event_store_has_zones_table(tmp_path):
    db = tmp_path / "events.db"
    EventStore(str(db)).close()
    assert "zones" in _tables(db)


def test_save_zones_on_fresh_event_store(tmp_path):
    """生产建库 → 首次保存区域必须成功（第 44 轮主缺陷）。"""
    db = tmp_path / "events.db"
    EventStore(str(db)).close()
    wb = WorkbenchState(str(db), config_path=str(tmp_path / "v.json"))
    result = wb.save_zones("front", [{"id": "door", "cells": [1]}])
    assert [(z["id"], z["cells"]) for z in result["zones"]] == [("door", [1])]
    assert [z["id"] for z in wb.zone_config("front")["zones"]] == ["door"]


def test_missing_zones_table_is_repaired_and_data_kept(tmp_path):
    """当前版本库缺 zones 表：重新初始化补表，原事件/通知保留。"""
    import sqlite3
    db = tmp_path / "events.db"
    store = EventStore(str(db))
    store.conn.execute("DROP TABLE zones")
    store.conn.commit()
    store.conn.execute(
        "INSERT INTO runs (run_id, camera_id, mode, time_kind, started_at)"
        " VALUES ('r1','front','live','host_receive',1.0)")
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at)"
        " VALUES ('e1','front','r1',1.0,2.0,'closed','o1',1.0,2.0)")
    store.conn.execute(
        "INSERT INTO notifications (notification_id, event_id, kind,"
        " created_at, state, text)"
        " VALUES ('n1','e1','initial_fact',1.0,'generated','hi')")
    store.conn.commit()
    store.close()
    assert "zones" not in _tables(db)

    reopened = EventStore(str(db))
    assert "zones" in _tables(db)
    assert reopened.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    assert reopened.conn.execute(
        "SELECT COUNT(*) FROM notifications").fetchone()[0] == 1
    reopened.close()

    wb = WorkbenchState(str(db), config_path=str(tmp_path / "v.json"))
    wb.save_zones("front", [{"id": "door", "cells": [1]}])
    wb.save_zones("front", [{"id": "door", "cells": [1, 2]}])
    assert wb.zone_config("front")["zones"][0]["cells"] == [1, 2]
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    finally:
        conn.close()


def test_schema_version_pinned_with_zones(tmp_path):
    """zones 表入 DDL 后，版本号与必需列校验仍一致。"""
    import sqlite3
    db = tmp_path / "events.db"
    EventStore(str(db)).close()
    conn = sqlite3.connect(str(db))
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(zones)")]
    finally:
        conn.close()
    assert version == SCHEMA_VERSION
    assert cols == ["camera", "data"]


def test_save_zones_releases_connection_on_failure(tmp_path, monkeypatch):
    """写入失败不得悬挂事务：连接必须已关闭。"""
    import sqlite3
    db = tmp_path / "events.db"
    EventStore(str(db)).close()
    wb = WorkbenchState(str(db), config_path=str(tmp_path / "v.json"))

    opened = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    # 制造写入失败：把 zones 换成只读视图
    conn = real_connect(str(db))
    conn.execute("DROP TABLE zones")
    conn.execute("CREATE VIEW zones AS SELECT '' AS camera, '' AS data")
    conn.commit()
    conn.close()
    opened.clear()

    with pytest.raises(WorkbenchDbUnavailable):
        wb.save_zones("front", [{"id": "door", "cells": [1]}])

    assert opened, "应当尝试过连接"
    for conn in opened:
        # 关闭后再操作会报 ProgrammingError
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
