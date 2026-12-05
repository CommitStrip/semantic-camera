"""attention_baseline.py —— 场所基线：先知道"平时什么样"，再判断"现在算不算异常"。

愿景里的关键判断：异常是**偏离基线**，不是超过某个固定阈值。固定阈值换个
场所就报废（这家的作息、这条走廊的人流都不一样）。

三条克制：

1. 只做**标注**，不做压制：基线再安静，也不丢任何变化事实，只是影响"值不值得
   现在就理解"的排序；宁可疑、不可漏。
2. 历史不足就说历史不足（unknown），不把"没数据"当成"一切正常"或"异常"。
3. 数字全部给出（当前量、基线量、倍数），让人能自己判断，而不是只给一个标签。
"""

from __future__ import annotations

import os
import time

ENTITY = "scam.attention-baseline/v1"
MIN_DAYS = 3          #: 少于这么多天历史 -> unknown
SPIKE_FACTOR = 3.0    #: 超过基线这么多倍 -> unusual


def _rows(store, sql, params=()):
    try:
        return store.conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return []


def _median(values):
    items = sorted(values)
    if not items:
        return None
    middle = len(items) // 2
    if len(items) % 2:
        return float(items[middle])
    return (items[middle - 1] + items[middle]) / 2.0


def profile(db_path, *, camera=None, days=30, now=None):
    """按小时学习场所活动基线：每小时每天平均发生多少事件。"""
    from .event_store import EventStore

    now = float(now if now is not None else time.time())
    result = {"schema": ENTITY, "db": str(db_path), "available": True,
              "camera": camera, "days": days, "hours": {},
              "samples_days": 0, "problems": []}
    if not db_path or not os.path.isfile(str(db_path)):
        result["available"] = False
        result["problems"].append("db_missing")
        return result
    cutoff = now - max(1, int(days)) * 86400.0
    store = EventStore(str(db_path))
    try:
        clause = " WHERE t_start>=? AND t_start<=?"
        params = [cutoff, now]
        if camera:
            clause += " AND camera_id=?"
            params.append(camera)
        rows = _rows(store, "SELECT t_start FROM events" + clause,
                     tuple(params))
    finally:
        store.close()
    # 按（日期, 小时）计数，再对每个小时取各天中位数。
    per_day_hour = {}
    days_seen = set()
    for row in rows:
        stamp = row["t_start"]
        if stamp is None:
            continue
        local = time.localtime(stamp)
        day = (local.tm_year, local.tm_yday)
        days_seen.add(day)
        key = "{:02d}".format(local.tm_hour)
        per_day_hour.setdefault(key, {}).setdefault(day, 0)
        per_day_hour[key][day] += 1
    hours = {}
    for hour, per_day in per_day_hour.items():
        counts = [per_day.get(day, 0) for day in days_seen]
        hours[hour] = {"median": _median(counts),
                       "max": max(counts) if counts else None,
                       "samples": len(counts)}
    result["hours"] = dict(sorted(hours.items()))
    result["samples_days"] = len(days_seen)
    return result


def deviation(db_path, *, camera=None, now=None, window_min=60, days=30,
              learned=None):
    """当前这段与基线比，偏离到什么程度。

    level：
      unknown  —— 历史不足，无法判断（不是"正常"）
      quiet    —— 明显低于基线
      normal   —— 与基线相当
      unusual  —— 明显高于基线
    """
    now = float(now if now is not None else time.time())
    learned = learned or profile(db_path, camera=camera, days=days, now=now)
    result = {"schema": ENTITY, "camera": camera, "now": now,
              "window_min": window_min, "level": "unknown",
              "current": None, "baseline": None, "ratio": None,
              "reason": None, "available": learned.get("available", False)}
    if not learned.get("available"):
        result["reason"] = "db_missing"
        return result
    if int(learned.get("samples_days") or 0) < MIN_DAYS:
        result["reason"] = "insufficient_history"
        result["samples_days"] = learned.get("samples_days")
        return result
    hour_key = "{:02d}".format(time.localtime(now).tm_hour)
    hour_profile = (learned.get("hours") or {}).get(hour_key) or {}
    median = hour_profile.get("median")
    if median is None:
        result["reason"] = "no_baseline_for_hour"
        return result
    from .event_store import EventStore

    window = max(1.0, float(window_min)) * 60.0
    store = EventStore(str(db_path))
    try:
        clause = " WHERE t_start>=?"
        params = [now - window]
        if camera:
            clause += " AND camera_id=?"
            params.append(camera)
        rows = _rows(store, "SELECT COUNT(*) AS n FROM events" + clause,
                     tuple(params))
    finally:
        store.close()
    current = rows[0]["n"] if rows else 0
    expected = float(median) * (window / 3600.0)
    result["current"] = current
    result["baseline"] = round(expected, 2)
    result["hour"] = hour_key
    if expected <= 0:
        result["ratio"] = None
    else:
        result["ratio"] = round(current / expected, 2)
    if expected <= 0 and current > 0:
        result["level"] = "unusual"
        result["reason"] = "no_activity_baseline"
    elif current == 0 and expected >= 3:
        result["level"] = "quiet"
    elif expected > 0 and current >= max(3.0, expected * SPIKE_FACTOR):
        result["level"] = "unusual"
    else:
        result["level"] = "normal"
    return result


def render_text(result):
    level = (result or {}).get("level")
    labels = {"unknown": "无法判断（历史不足）", "quiet": "明显安静",
              "normal": "与平时相当", "unusual": "明显偏离（偏多）"}
    lines = ["当前：%s" % labels.get(level, level)]
    if result.get("reason"):
        lines.append("  原因：%s" % result["reason"])
    if result.get("current") is not None:
        lines.append("  近 %s 分钟事件 %s；该时段平时约 %s"
                     % (result.get("window_min"), result.get("current"),
                        result.get("baseline")))
        if result.get("ratio") is not None:
            lines.append("  相对基线  %s 倍" % result["ratio"])
    lines.append("  说明：这是与场所基线的比较，不是告警；基线只影响排序，不丢事实。")
    return "\n".join(lines)


#: 偏离基线的事件优先理解；平稳期的低价值事件后置。
#: 数值只影响排队顺序，不决定是否理解——任何事件都会有机会被理解。
PRIORITY_BY_LEVEL = {"unusual": 60, "normal": 0, "quiet": -20, "unknown": 0}


def priority_for(level):
    """把基线偏离等级换算成调度优先级。未知一律 0（不奖不罚）。"""
    return PRIORITY_BY_LEVEL.get(level, 0)


def attention_for(db_path, *, camera=None, now=None, window_min=60,
                  cache=None, ttl_s=120.0):
    """给调度器用的注意力分数（带缓存，避免每次提交都重算基线）。

    cache 传一个可变字典即可复用：{"at": float, "profile": {...}}。
    返回 (优先级, 偏离详情)；任何异常都退回 0，绝不因为基线算不出来
    而影响事件被理解——基线是排序建议，不是放行开关。
    """
    now = float(now if now is not None else time.time())
    cache = cache if cache is not None else {}
    try:
        learned = None
        if cache.get("profile") is not None \
                and now - float(cache.get("at") or 0.0) < float(ttl_s):
            learned = cache["profile"]
        else:
            learned = profile(db_path, camera=camera, now=now)
            cache["profile"] = learned
            cache["at"] = now
        detail = deviation(db_path, camera=camera, now=now,
                          window_min=window_min, learned=learned)
        return priority_for(detail.get("level")), detail
    except Exception:  # noqa: BLE001
        return 0, {"level": "unknown", "reason": "baseline_failed"}
