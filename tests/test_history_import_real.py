"""真实旧库导入验证（只读副本，不依赖本机 work 资产）。

默认 skip：仅当提供 SCAM_REAL_LEGACY_DB 环境变量指向一份旧库时才执行，
避免公共测试依赖本机历史目录（设计 §10.2）。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from scam.event_store import EventStore
from scam.history_import import import_history

REAL_DB = os.environ.get("SCAM_REAL_LEGACY_DB")


@pytest.mark.skipif(not REAL_DB, reason="未提供 SCAM_REAL_LEGACY_DB")
def test_real_legacy_import_counts_and_conflicts(tmp_path):
    source = Path(REAL_DB)
    assert source.is_file()
    copy = tmp_path / "legacy-copy.db"
    shutil.copy2(source, copy)
    target = tmp_path / "events-v3.db"
    report = import_history(copy, target)
    assert report["imported"] is True
    assert report["unmapped"] == []
    with EventStore(target) as store:
        for table, count in (("events", report["counts"]["events"]),
                             ("observations", report["counts"]["observations"]),
                             ("evidence", report["counts"]["evidence"]),
                             ("description_versions",
                              report["counts"]["descriptions"]),
                             ("notifications", report["counts"]["notifications"])):
            actual = store.conn.execute(
                "SELECT COUNT(*) FROM " + table).fetchone()[0]
            assert actual == count, (table, actual, count)
    # 旧库未被修改
    conn = sqlite3.connect(str(copy))
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM event_facts").fetchone()[0] > 0
    finally:
        conn.close()
