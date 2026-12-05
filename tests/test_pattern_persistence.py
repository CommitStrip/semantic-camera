"""习惯化缓存持久化：写入新事件库 pattern_cache，重启后仍命中。"""

from __future__ import annotations


from scam.event_store import SCHEMA_VERSION, EventStore


def _store(tmp_path):
    db = tmp_path / "e.db"
    return db, EventStore(str(db))


def test_schema_version_is_pinned(tmp_path):
    """新库钉在声明版本上；v12 新增独立的未确认候选提示表。"""
    db, store = _store(tmp_path)
    try:
        version = store.conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        store.close()
    assert SCHEMA_VERSION == 13   # 第 29 轮：新增投递账本表
    assert version == SCHEMA_VERSION


def test_upgrade_from_v8_adds_columns(tmp_path):
    """v7 旧库升级到 v8 只补列/建表，已有数据必须保留。"""
    import sqlite3

    from scam.event_projector import EventProjector
    from scam.observation import Observation

    db = tmp_path / "events.db"
    store = EventStore(str(db))
    try:
        EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        before = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        store.close()
    conn = sqlite3.connect(str(db))
    from tests.legacy_event_schema import downgrade_fixture
    downgrade_fixture(conn)
    conn.execute("PRAGMA user_version=8")
    conn.execute("DROP TABLE venue_facts")
    conn.commit()
    conn.close()
    store = EventStore(str(db))
    try:
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == \
            SCHEMA_VERSION
        after = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        has_facts = bool(store.conn.execute(
            "SELECT name FROM sqlite_master WHERE name='venue_facts'"
        ).fetchone())
        has_audit = bool(store.conn.execute(
            "SELECT name FROM sqlite_master WHERE name='audit_log'"
        ).fetchone())
    finally:
        store.close()
    assert after == before
    assert has_facts
    assert has_audit


def test_upsert_and_get_pattern(tmp_path):
    db, store = _store(tmp_path)
    try:
        store.upsert_pattern("k1", "画面中有一名人员", model_ref="m1")
        row = store.get_pattern("k1")
        assert row["text"] == "画面中有一名人员"
        assert row["model_ref"] == "m1"
    finally:
        store.close()


def test_get_pattern_increments_hits(tmp_path):
    db, store = _store(tmp_path)
    try:
        store.upsert_pattern("k1", "描述")
        store.get_pattern("k1")
        row = store.get_pattern("k1", touch=False)
        assert row["hits"] == 1
    finally:
        store.close()


def test_get_missing_pattern_returns_none(tmp_path):
    db, store = _store(tmp_path)
    try:
        assert store.get_pattern("nope") is None
    finally:
        store.close()


def test_upsert_overwrites_text(tmp_path):
    db, store = _store(tmp_path)
    try:
        store.upsert_pattern("k1", "旧")
        store.upsert_pattern("k1", "新")
        assert store.get_pattern("k1", touch=False)["text"] == "新"
        assert store.pattern_count() == 1
    finally:
        store.close()


def test_empty_key_or_text_rejected(tmp_path):
    db, store = _store(tmp_path)
    try:
        for key, text in (("", "x"), ("k", "")):
            try:
                store.upsert_pattern(key, text)
            except ValueError:
                continue
            raise AssertionError("应拒绝空值")
    finally:
        store.close()


def test_evict_keeps_most_recent(tmp_path):
    db, store = _store(tmp_path)
    try:
        for index in range(5):
            store.upsert_pattern("k%d" % index, "描述%d" % index)
            store.get_pattern("k%d" % index)
        evicted = store.evict_patterns(2)
        assert evicted == 3
        assert store.pattern_count() == 2
    finally:
        store.close()


def test_persistence_survives_reopen(tmp_path):
    """关闭再打开同一库，模式仍在（这是持久化的意义）。"""
    db, store = _store(tmp_path)
    try:
        store.upsert_pattern("k1", "画面中有一名人员", model_ref="m1")
    finally:
        store.close()
    reopened = EventStore(str(db))
    try:
        row = reopened.get_pattern("k1")
        assert row is not None and row["text"] == "画面中有一名人员"
    finally:
        reopened.close()
