"""venue_facts.py —— 场所事实：这只猫、后门几点锁、哪个窗口常年堆货。

为什么单独一层：这些既不是"角色关注点"（模板），也不是"用户需求"（要做什么），
而是**关于这个地方的事实**。事实错了，模型再准也会推出错误结论；所以每条事实
必须带来源与时效，过期就不再用，也不允许悄悄覆盖。

检索注入而不是全量塞：每次只取与当前相机相关、未过期的若干条，
避免提示词被稀释（长提示词会让模型忽略关键指令）。
"""

from __future__ import annotations

import os
import time
import uuid

ENTITY = "scam.venue-facts/v1"
MAX_FACTS_PER_CAMERA = 200


def _store(db_path):
    from .event_store import EventStore
    return EventStore(str(db_path))


def add(db_path, *, key, value, camera_id=None, source="owner",
        confidence=1.0, ttl_days=None, now=None):
    """新增一条事实。返回 fact_id；参数不合法抛 ValueError。"""
    key = str(key or "").strip()
    value = str(value or "").strip()
    if not key or not value:
        raise ValueError("事实的 key 与 value 都不能为空")
    if len(key) > 120 or len(value) > 500:
        raise ValueError("事实过长（key≤120，value≤500）")
    now = float(now if now is not None else time.time())
    expires = None
    if ttl_days is not None:
        days = float(ttl_days)
        if days <= 0:
            raise ValueError("ttl_days 必须为正数")
        expires = now + days * 86400.0
    fact_id = "fact:%s" % uuid.uuid4().hex[:16]
    store = _store(db_path)
    try:
        store.conn.execute(
            "INSERT INTO venue_facts (fact_id, camera_id, key, value, source,"
            " confidence, t_created, t_expires) VALUES (?,?,?,?,?,?,?,?)",
            (fact_id, camera_id, key, value, str(source or "owner"),
             float(confidence or 1.0), now, expires))
        store.conn.commit()
    finally:
        store.close()
    return fact_id


def list_facts(db_path, *, camera_id=None, include_expired=False, now=None,
               limit=MAX_FACTS_PER_CAMERA):
    """列出事实。默认只返回未过期的。"""
    now = float(now if now is not None else time.time())
    if not db_path or not os.path.isfile(str(db_path)):
        return []
    store = _store(db_path)
    try:
        sql = ("SELECT fact_id, camera_id, key, value, source, confidence,"
               " t_created, t_expires FROM venue_facts WHERE 1=1")
        params = []
        if camera_id:
            # 同时返回该相机专属与全局事实（camera_id 为空）
            sql += " AND (camera_id=? OR camera_id IS NULL)"
            params.append(camera_id)
        if not include_expired:
            sql += " AND (t_expires IS NULL OR t_expires>?)"
            params.append(now)
        sql += " ORDER BY t_created DESC LIMIT ?"
        params.append(max(1, min(int(limit), MAX_FACTS_PER_CAMERA)))
        rows = [dict(row) for row in store.conn.execute(sql, tuple(params))]
    finally:
        store.close()
    return rows


def delete(db_path, fact_id):
    """删除一条事实；不存在返回 False（不假装删过）。"""
    if not db_path or not os.path.isfile(str(db_path)):
        return False
    store = _store(db_path)
    try:
        cursor = store.conn.execute("DELETE FROM venue_facts WHERE fact_id=?",
                                    (str(fact_id),))
        store.conn.commit()
        return cursor.rowcount > 0
    finally:
        store.close()


def as_memories(db_path, *, camera_id=None, limit=5, now=None):
    """转成策略层可直接注入的记忆条目（最多 limit 条，新的优先）。"""
    facts = list_facts(db_path, camera_id=camera_id, now=now, limit=limit)
    memories = []
    seen_keys = set()
    for fact in facts:
        # 同一 key 只取最新一条：旧值不覆盖新值，也不并列造成矛盾。
        if fact["key"] in seen_keys:
            continue
        seen_keys.add(fact["key"])
        memories.append({"id": fact["fact_id"],
                         "text": "%s：%s" % (fact["key"], fact["value"]),
                         "source": fact.get("source") or "owner"})
    return memories[:max(0, int(limit))]
