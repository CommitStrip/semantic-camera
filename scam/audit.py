"""audit.py —— 审计留痕：谁、在什么时候、做了什么判断、看了什么。

为什么必须有（愿景原话）：语义系统输出的是推断，推断就必须可质询；
而"隐私来自架构"要求系统能回答"谁看了原始证据"。

所以审计记录的是**访问与操作**，不是内容本身：
- 谁（actor）以什么角色（role）做了什么事（action）、对象是什么（target）、
  结果如何（result）——不含画面、不含描述原文；
- 记录只追加，不提供删除入口（除保留策略外），免得审计本身被"整理"掉。
"""

from __future__ import annotations

import time
import uuid

ENTITY = "scam.audit-entry/v1"


def record(store, *, actor, role, action, target=None, result="ok",
           detail=None, when=None):
    """写入一条审计。返回 audit_id；失败返回 None（不阻断主流程）。"""
    audit_id = "audit:%s:%s" % (int((when or time.time()) * 1000),
                                uuid.uuid4().hex[:8])
    try:
        store.conn.execute(
            "INSERT INTO audit_log (audit_id, actor, role, action, target,"
            " result, detail, t_audit) VALUES (?,?,?,?,?,?,?,?)",
            (audit_id, str(actor or "unknown"), str(role or "unknown"),
             str(action), (str(target) if target is not None else None),
             str(result), (str(detail) if detail is not None else None),
             float(when if when is not None else time.time())))
        store.conn.commit()
    except Exception:  # noqa: BLE001
        return None
    return audit_id


def history(db_path, *, limit=100, since=None, action=None, actor=None):
    """读审计记录（新的在前）。"""
    from .event_store import EventStore

    rows = []
    if not db_path:
        return rows
    import os
    if not os.path.isfile(str(db_path)):
        return rows
    store = EventStore(str(db_path))
    try:
        sql = ("SELECT audit_id, actor, role, action, target, result, detail,"
               " t_audit FROM audit_log WHERE 1=1")
        params = []
        if since is not None:
            sql += " AND t_audit>=?"
            params.append(float(since))
        if action:
            sql += " AND action=?"
            params.append(action)
        if actor:
            sql += " AND actor=?"
            params.append(actor)
        # t_audit 精度只到毫秒级的浮点，同一毫秒内写入两条就会并列；
        # 只按 t_audit 排会让"新的在前"变成随机顺序（实测全量跑必现）。
        # rowid 是插入序号，作为并列打破器保证结果确定。
        sql += " ORDER BY t_audit DESC, rowid DESC LIMIT ?"
        params.append(int(limit))
        rows = [dict(row) for row in store.conn.execute(sql, tuple(params))]
    except Exception:  # noqa: BLE001
        rows = []
    finally:
        store.close()
    return rows


def render_text(entries):
    if not entries:
        return "暂无审计记录"
    lines = ["审计记录（%d 条，新的在前）" % len(entries)]
    for row in entries:
        lines.append("  %s  %s/%s  %s  %s%s"
                     % (time.strftime("%m-%d %H:%M:%S",
                                      time.localtime(row.get("t_audit") or 0)),
                        row.get("actor"), row.get("role"), row.get("action"),
                        row.get("result"),
                        ("  " + str(row.get("target")))
                        if row.get("target") else ""))
    return "\n".join(lines)

def record_path(db_path, **kwargs):
    """按库路径记一条审计（短连接，避免与主库连接冲突）。"""
    import os
    if not db_path or not os.path.isfile(str(db_path)):
        return None
    from .event_store import EventStore
    store = EventStore(str(db_path))
    try:
        return record(store, **kwargs)
    finally:
        store.close()
