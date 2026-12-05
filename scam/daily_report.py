"""daily_report.py —— 主动报告：把一段时间里发生了什么，汇总成一份可读的报告。

设计原则（与告警区分）：

- **告警是打扰**：只在用户定义的规则命中时发生，要求立即处理；
- **报告是输出**：按周期主动汇总，不要求用户此刻行动。

因此报告只陈述**可核对的数字与事实**：多少事件、覆盖多少、哪些没有理解结果。
它不替用户判定"异常"——是否异常取决于用户的规则和场所基线，报告只负责把
事实排整齐，让人一眼看出哪里需要看。
"""

from __future__ import annotations

import json
import os
import time

ENTITY = "scam.daily-report/v1"
NOTE = "这是报告，不是告警；是否异常取决于你定义的规则与场所基线。"


def _public_path(value):
    """导出用的路径显示：复用 public_diagnostics 的脱敏，不另建实现。"""
    try:
        from .public_diagnostics import redact_path
        return redact_path(value)
    except Exception:  # noqa: BLE001
        return "..."

def build(db_path, *, since=None, until=None, camera=None):
    """生成报告。库不存在时如实标不可用，不编数字。"""
    from .event_store import EventStore

    until = float(until if until is not None else time.time())
    since = float(since if since is not None else until - 86400.0)
    report = {"schema": ENTITY, "available": True,
              # `db` 属于**导出面**：公开报告不能带绝对路径（会暴露用户名与
              # 目录结构）。本机界面需要真实路径时走 health.runtime 那条路。
              "db": _public_path(db_path),
              "window": {"since": since, "until": until,
                         "hours": round((until - since) / 3600.0, 2)},
              "camera": camera, "summary": {}, "understanding": {},
              "attention": {}, "notes": [NOTE], "problems": []}
    if not db_path or not os.path.isfile(str(db_path)):
        report["available"] = False
        report["problems"].append("db_missing")
        return report
    store = EventStore(str(db_path))
    try:
        _summary(store, report, since, until, camera)
        _understanding(store, report, since, until, camera)
        _attention(store, report, since, until, camera)
    finally:
        store.close()
    # 与场所基线比一比：报告里给出"现在算不算偏多"，但结论仍交给用户。
    try:
        from .attention_baseline import deviation
        report["baseline"] = deviation(str(db_path), camera=camera, now=until)
    except Exception:  # noqa: BLE001
        report["baseline"] = {"level": "unknown", "reason": "baseline_failed"}
    return report


def _rows(store, sql, params=()):
    try:
        return store.conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return []


def _summary(store, report, since, until, camera):
    clause = " WHERE t_start>=? AND t_start<=?"
    params = [since, until]
    if camera:
        clause += " AND camera_id=?"
        params.append(camera)
    events = _rows(store, "SELECT event_id, camera_id, t_start, state FROM events"
                          + clause, tuple(params))
    by_camera = {}
    by_hour = {}
    for row in events:
        by_camera[row["camera_id"]] = by_camera.get(row["camera_id"], 0) + 1
        hour = time.strftime("%H", time.localtime(row["t_start"] or 0))
        by_hour[hour] = by_hour.get(hour, 0) + 1
    hits = _rows(store, "SELECT severity, state FROM rule_decisions"
                        " WHERE t_start>=? AND t_start<=?"
                        + (" AND camera_id=?" if camera else ""),
                 tuple([since, until] + ([camera] if camera else [])))
    severity = {}
    for row in hits:
        severity[row["severity"]] = severity.get(row["severity"], 0) + 1
    report["summary"] = {
        "events": len(events),
        "events_by_camera": by_camera,
        "events_by_hour": dict(sorted(by_hour.items())),
        "busiest_hour": (max(by_hour.items(), key=lambda item: item[1])[0]
                         if by_hour else None),
        "rule_hits": len(hits),
        "rule_hits_by_severity": severity,
    }


def _understanding(store, report, since, until, camera):
    clause = " WHERE e.t_start>=? AND e.t_start<=?"
    params = [since, until]
    if camera:
        clause += " AND e.camera_id=?"
        params.append(camera)
    rows = _rows(store,
                 "SELECT e.event_id AS event_id, COUNT(d.description_id) AS n"
                 " FROM events e LEFT JOIN description_versions d"
                 " ON d.event_id=e.event_id" + clause
                 + " GROUP BY e.event_id", tuple(params))
    with_description = sum(1 for row in rows if (row["n"] or 0) > 0)
    versions = sum(row["n"] or 0 for row in rows)
    narrative = _rows(store, "SELECT COUNT(*) AS n FROM description_versions d"
                             " JOIN events e ON e.event_id=d.event_id"
                             " WHERE e.t_start>=? AND e.t_start<=?"
                             " AND d.payload LIKE '%\"layer\": \"narrative\"%'"
                             + (" AND e.camera_id=?" if camera else ""),
                      tuple([since, until] + ([camera] if camera else [])))
    failed = _rows(store, "SELECT count(*) AS n FROM understanding_attempts"
                          " WHERE t_attempt>=? AND t_attempt<=?"
                          " AND outcome IN ('failed','dropped')",
                   (since, until))
    total = len(rows)
    report["understanding"] = {
        "events": total,
        "events_with_description": with_description,
        "coverage": (round(with_description / total, 3) if total else None),
        "description_versions": versions,
        "narratives": (narrative[0]["n"] if narrative else 0),
        "failed_or_dropped_attempts": (failed[0]["n"] if failed else 0),
    }


def _attention(store, report, since, until, camera):
    params = [since, until] + ([camera] if camera else [])
    camera_clause = " AND camera_id=?" if camera else ""
    without = _rows(store,
                    "SELECT COUNT(*) AS n FROM events e"
                    " WHERE e.t_start>=? AND e.t_start<=?" + camera_clause
                    + " AND NOT EXISTS (SELECT 1 FROM description_versions d"
                    "  WHERE d.event_id=e.event_id)", tuple(params))
    open_events = _rows(store,
                        "SELECT COUNT(*) AS n FROM events"
                        " WHERE state='open' AND t_start>=? AND t_start<=?"
                        + camera_clause, tuple(params))
    report["attention"] = {
        "events_without_description": (without[0]["n"] if without else 0),
        "open_events": (open_events[0]["n"] if open_events else 0),
        "note": "没有描述的事件不等于异常；它表示这一条还没有理解结果。",
    }


def render_text(report):
    """人读报告：数字优先，缺数据如实写。"""
    if not report.get("available"):
        return "报告不可用：%s" % (", ".join(report.get("problems") or []))
    window = report.get("window") or {}
    lines = ["%s ~ %s（%s 小时）" % (
        time.strftime("%Y-%m-%d %H:%M", time.localtime(window.get("since", 0))),
        time.strftime("%Y-%m-%d %H:%M", time.localtime(window.get("until", 0))),
        window.get("hours"))]
    summary = report.get("summary") or {}
    lines.append("")
    lines.append("概况")
    lines.append("  变化事件            %s" % summary.get("events"))
    if summary.get("events_by_camera"):
        lines.append("  按相机              %s" % (
            "、".join("%s %s" % (key, value)
                     for key, value in summary["events_by_camera"].items())))
    if summary.get("busiest_hour"):
        lines.append("  最密集时段          %s 点" % summary["busiest_hour"])
    lines.append("  规则命中            %s" % summary.get("rule_hits"))
    if summary.get("rule_hits_by_severity"):
        lines.append("  按严重度            %s" % (
            "、".join("%s %s" % (key, value)
                     for key, value in summary["rule_hits_by_severity"].items())))
    understanding = report.get("understanding") or {}
    lines.append("")
    lines.append("理解覆盖")
    coverage = understanding.get("coverage")
    lines.append("  有描述的事件        %s / %s%s" % (
        understanding.get("events_with_description"),
        understanding.get("events"),
        "" if coverage is None else "（%d%%）" % round(coverage * 100)))
    lines.append("  描述版本            %s" % understanding.get("description_versions"))
    lines.append("  叙事条数            %s" % understanding.get("narratives"))
    lines.append("  失败/丢弃尝试        %s"
                 % understanding.get("failed_or_dropped_attempts"))
    attention = report.get("attention") or {}
    lines.append("")
    lines.append("需要看一眼")
    lines.append("  无描述事件          %s" % attention.get("events_without_description"))
    lines.append("  未闭合事件          %s" % attention.get("open_events"))
    baseline = report.get("baseline") or {}
    levels = {"unknown": "无法判断（历史不足）", "quiet": "明显安静",
              "normal": "与平时相当", "unusual": "明显偏离（偏多）"}
    lines.append("")
    lines.append("与场所基线比较")
    lines.append("  当前时段            %s"
                 % levels.get(baseline.get("level"), "无法判断"))
    if baseline.get("current") is not None:
        lines.append("  数量               %s（该时段平时约 %s）"
                     % (baseline.get("current"), baseline.get("baseline")))
    lines.append("")
    for note in report.get("notes") or []:
        lines.append("· %s" % note)
    return "\n".join(lines)


def push(report, webhook_cfg):
    """把报告推到 webhook（与告警同一出口，但 schema 不同，接收方可区分）。"""
    from .notify import WebhookOutlet

    if not webhook_cfg:
        return False
    outlet = WebhookOutlet({"url": (webhook_cfg or {}).get("url", "")})
    return bool(outlet.publish(report))