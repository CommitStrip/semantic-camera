"""retention.py —— 保留策略：让证据与事件库有明确的寿命，而不是无限增长。

取舍：证据是长期资产，但磁盘是有限的。因此这里只提供**可控的清理**：

- 默认只出**计划**（dry-run），不动任何数据；显式 apply 才执行；
- **未闭合事件永不删除**；
- 删除事件走事件库的级联删除（描述、尝试、通知、规则判定、证据关联、
  录像引用、只属于它的观察），不留悬空行；
- 证据文件按内容哈希共用：只有事件库与旧版对象库都不再引用时才删文件；
  仍被保留事件引用的过期证据不删；文件已缺失也如实计数。

为什么不做自动清理：删除不可逆。把决定权留在运维手里，比系统自作主张安全。
"""

from __future__ import annotations

import os
import time

ENTITY = "scam.retention-plan/v1"

def _rows(store, sql, params=()):
    try:
        return store.conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return []


def plan(db_path, *, now=None, events_days=90.0, evidence_days=30.0):
    """计算清理计划，不修改任何数据。"""
    from .event_store import EventStore

    now = float(now if now is not None else time.time())
    plan = {"schema": ENTITY, "db": str(db_path), "available": True,
            "now": now, "policy": {"events_days": float(events_days),
                                   "evidence_days": float(evidence_days)},
            "events": [], "evidence": [], "counts": {}, "bytes": 0,
            "problems": []}
    if not db_path or not os.path.isfile(str(db_path)):
        plan["available"] = False
        plan["problems"].append("db_missing")
        return plan
    event_cutoff = now - max(0.0, float(events_days)) * 86400.0
    evidence_cutoff = now - max(0.0, float(evidence_days)) * 86400.0
    store = EventStore(str(db_path))
    try:
        # 只清理已闭合且未置顶的事件：未闭合的还在进行中，置顶（pinned）的永久保留。
        old_events = _rows(
            store,
            "SELECT event_id, camera_id, t_last, state FROM events"
            " WHERE state!='open' AND COALESCE(pinned, 0)=0"
            " AND COALESCE(t_last, t_start) < ?"
            " ORDER BY t_last", (event_cutoff,))
        plan["events"] = [dict(row) for row in old_events]
        old_evidence = _rows(
            store,
            "SELECT evidence_id, kind, path, size_bytes, state, t_start"
            " FROM evidence WHERE COALESCE(t_start, created_at) < ?"
            " ORDER BY t_start", (evidence_cutoff,))
        base = os.path.dirname(os.path.abspath(str(db_path)))
        resolved = []
        total = 0
        for row in old_evidence:
            full = os.path.join(base, row["path"] or "")
            exists = os.path.isfile(full)
            size = row["size_bytes"] or 0
            if exists:
                try:
                    size = os.path.getsize(full)
                except OSError:
                    pass
            if exists:
                total += size
            resolved.append({"evidence_id": row["evidence_id"],
                             "kind": row["kind"], "path": row["path"],
                             "exists": exists, "size_bytes": size})
        plan["evidence"] = resolved
        plan["bytes"] = total
        plan["counts"] = {"events": len(plan["events"]),
                          "evidence": len(plan["evidence"]),
                          "evidence_files_present": sum(
                              1 for item in resolved if item["exists"]),
                          "bytes": total}
    finally:
        store.close()
    return plan


def apply(plan, db_path=None):
    """执行计划。返回真实删除计数；失败如实回报，不静默吞掉。"""
    from .event_store import EventStore
    from .evidence_gc import remove_unreferenced

    result = {"events_deleted": 0, "evidence_deleted": 0,
              "evidence_kept_linked": 0, "files_deleted": 0,
              "files_missing": 0, "bytes_freed": 0, "failures": []}
    if not plan or not plan.get("available"):
        result["failures"].append("plan_unavailable")
        return result
    path = db_path or plan.get("db")
    if not path or not os.path.isfile(str(path)):
        result["failures"].append("db_missing")
        return result
    store = EventStore(str(path))
    try:
        candidate_paths = []
        event_ids = [event.get("event_id")
                     for event in plan.get("events") or []
                     if event.get("event_id")]
        try:
            # 只删仍是已闭合且未置顶的事件（计划生成后可能有变化）。
            closed = [row[0] for row in store.conn.execute(
                "SELECT event_id FROM events WHERE state!='open'"
                " AND COALESCE(pinned, 0)=0"
                " AND event_id IN (%s)" % ",".join("?" * len(event_ids)),
                event_ids)] if event_ids else []
            outcome = store.delete_events(closed, commit=False)
            result["events_deleted"] = outcome["events"]
            candidate_paths.extend(outcome["orphan_evidence"])
        except Exception as exc:  # noqa: BLE001
            store.conn.rollback()
            result["failures"].append("events:%s" % (type(exc).__name__,))
        for item in plan.get("evidence") or []:
            evidence_id = item.get("evidence_id")
            try:
                linked = store.conn.execute(
                    "SELECT 1 FROM event_evidence WHERE evidence_id=?"
                    " LIMIT 1", (evidence_id,)).fetchone()
                if linked is not None:
                    # 仍被保留的事件引用：证据跟随事件的寿命。
                    result["evidence_kept_linked"] += 1
                    continue
                row = store.conn.execute(
                    "SELECT path FROM evidence WHERE evidence_id=?",
                    (evidence_id,)).fetchone()
                if row is None:
                    continue            # 已随事件删除
                store.conn.execute("DELETE FROM evidence_meta"
                                   " WHERE evidence_id=?", (evidence_id,))
                store.conn.execute("DELETE FROM evidence WHERE evidence_id=?",
                                   (evidence_id,))
                result["evidence_deleted"] += 1
                if row["path"]:
                    candidate_paths.append(row["path"])
            except Exception as exc:  # noqa: BLE001
                result["failures"].append("evidence_row:%s:%s"
                                          % (evidence_id,
                                             type(exc).__name__))
        store.conn.commit()
        # 行已删、事务已提交，再回收无人引用的文件。
        files = remove_unreferenced(store, candidate_paths)
        result["files_deleted"] = len(files["deleted"])
        result["files_missing"] = len(files["missing"])
        result["bytes_freed"] = files["bytes"]
    finally:
        store.close()
    return result


def render_text(plan):
    if not plan.get("available"):
        return "保留计划不可用：%s" % (", ".join(plan.get("problems") or []))
    counts = plan.get("counts") or {}
    policy = plan.get("policy") or {}
    lines = ["保留计划（未删除任何数据）",
             "  策略：事件保留 %s 天，证据保留 %s 天"
             % (policy.get("events_days"), policy.get("evidence_days")),
             "  可清理事件        %s" % counts.get("events"),
             "  可清理证据        %s（文件存在 %s）"
             % (counts.get("evidence"), counts.get("evidence_files_present")),
             "  可释放空间        %.1f MB" % ((counts.get("bytes") or 0) / 1048576.0),
             "",
             "确认无误后加 --apply 执行；未闭合事件永不删除。"]
    return "\n".join(lines)
