"""持久化缓存：重启后仍命中，失败降级为内存。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.event_store import EventStore
from scam.p4_habituation import HabituationCache


def _db(tmp_path):
    db = tmp_path / "e.db"
    store = EventStore(str(db))
    store.close()
    return db


def test_persisted_put_survives_new_instance(tmp_path):
    db = _db(tmp_path)
    first = HabituationCache(event_db=str(db))
    assert first.put("k1", "画面中有一名人员", confirmed=True) is True
    first_entries = first.status()["entries"]
    assert first_entries == 1

    second = HabituationCache(event_db=str(db))     # 模拟重启
    assert second.status()["entries"] == 0           # 内存为空
    hit = second.get("k1")
    assert hit is not None
    assert hit["text"] == "画面中有一名人员"
    assert hit.get("from_store") is True
    assert second.status()["entries"] == 1


def test_unconfirmed_not_persisted(tmp_path):
    db = _db(tmp_path)
    cache = HabituationCache(event_db=str(db))
    assert cache.put("k1", "描述", confirmed=False) is False
    store = EventStore(str(db))
    try:
        assert store.pattern_count() == 0
    finally:
        store.close()


def test_persistence_respects_max_entries(tmp_path):
    db = _db(tmp_path)
    cache = HabituationCache(max_entries=2, event_db=str(db))
    for index in range(4):
        cache.put("k%d" % index, "描述%d" % index, confirmed=True)
    store = EventStore(str(db))
    try:
        assert store.pattern_count() <= 2
    finally:
        store.close()


def test_without_event_db_stays_memory_only(tmp_path):
    cache = HabituationCache()
    cache.put("k1", "描述", confirmed=True)
    assert cache.get("k1") is not None
    assert cache.event_db is None


def test_unreadable_db_degrades_to_memory(tmp_path):
    """库路径不可用时不得抛异常：降级为内存缓存。"""
    bad = tmp_path / "nested" / "missing" / "e.db"
    cache = HabituationCache(event_db=str(bad))
    assert cache.put("k1", "描述", confirmed=True) is True
    assert cache.get("k1") is not None
    assert cache.persist_errors >= 0


def test_miss_still_miss_after_store_lookup(tmp_path):
    db = _db(tmp_path)
    cache = HabituationCache(event_db=str(db))
    assert cache.get("absent") is None
    assert cache.status()["misses"] == 1
