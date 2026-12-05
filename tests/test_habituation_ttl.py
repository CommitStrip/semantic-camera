"""TTL：过期条目不得再命中，持久化条目同样受约束。"""

from __future__ import annotations

from scam.event_store import EventStore
from scam.p4_habituation import DEFAULT_TTL_S, HabituationCache


def _db(tmp_path):
    db = tmp_path / "e.db"
    EventStore(str(db)).close()
    return db


def test_default_ttl_is_seven_days():
    assert DEFAULT_TTL_S == 7 * 24 * 3600
    assert HabituationCache().ttl_s == DEFAULT_TTL_S


def test_expired_entry_not_returned():
    cache = HabituationCache(ttl_s=100.0)
    cache.put("k", "描述", confirmed=True, now=1000.0)
    assert cache.get("k", now=1050.0) is not None      # 未过期
    assert cache.get("k", now=1200.0) is None          # 已过期
    assert cache.status()["expired"] >= 1


def test_ttl_none_never_expires():
    cache = HabituationCache(ttl_s=None)
    cache.put("k", "描述", confirmed=True, now=1.0)
    assert cache.get("k", now=10 ** 9) is not None


def test_purge_expired_removes_only_expired():
    cache = HabituationCache(ttl_s=100.0)
    cache.put("old", "旧", confirmed=True, now=1000.0)
    cache.put("new", "新", confirmed=True, now=1150.0)
    removed = cache.purge_expired(now=1200.0)
    assert removed == 1
    assert cache.get("new", now=1200.0) is not None
    assert cache.get("old", now=1200.0) is None


def test_persisted_entry_respects_ttl(tmp_path):
    """重启后从库里读到的条目也必须按 TTL 判定，不能绕过过期。"""
    db = _db(tmp_path)
    first = HabituationCache(ttl_s=100.0, event_db=str(db))
    first.put("k", "描述", confirmed=True, now=1000.0)

    second = HabituationCache(ttl_s=100.0, event_db=str(db))
    assert second.get("k", now=1050.0) is not None
    third = HabituationCache(ttl_s=100.0, event_db=str(db))
    assert third.get("k", now=5000.0) is None
    assert third.status()["expired"] >= 1


def test_status_reports_ttl():
    status = HabituationCache(ttl_s=3600).status()
    assert status["ttl_s"] == 3600
    assert status["expired"] == 0
