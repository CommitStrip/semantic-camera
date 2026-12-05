"""evidence_repair.py —— 修复"库里有记录、磁盘上没文件"的证据引用（默认预览）。

背景：旧库按"事件/对象"各存一份 JPEG，后来证据图统一收进内容哈希区
（`evidence/blobs/<sha 前两位>/<sha>.jpg`）。路径迁移只改了一部分行，
于是库里留着指向旧位置的路径，文件其实已经在哈希区里——同一内容的图
还在，只是路径没跟着改。这属于**记录与文件脱节**，不是证据丢失。

本模块只做一件事：用**内容哈希**把这类行重新指向真实存在的文件。

纪律：
- 默认只预览（`plan`）：只读打开、不写文件、不改库；
- 只有哈希区里**同内容、校验通过**的文件才算可修复；校验不过一律判
  不可修复并报告原因；
- 不可修复的行**只报告、绝不删除、绝不置空**——证据缺失也要留痕；
- `apply` 先整库备份为 `<库>.bak-repair-<时间>`，备份失败即中止；
- 幂等：修完再跑一遍，可修复数应为 0；
- 路径解析只在证据根内进行，拒绝绝对路径与父目录段（防越界写）。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time

from .blob_store import blob_relpath, read_verified

#: 旧库里引用证据图的列：表、列、事件键列、对象键列。
#: （对象键用来回查 evidence_assets 里的内容哈希。）
LEGACY_PATH_COLUMNS = (
    ("event_facts", "best_frame_path", "event_id", "object_id"),
    ("tracked_objects", "best_frame_path", "object_id", "object_id"),
    ("semantic_events", "best_frame_path", "semantic_event_id", "object_id"),
)

LEGACY_DB = "scam.db"

#: 可修复原因（受控取值，报告与 JSON 输出共用）。
REPAIRABLE_REASONS = ("blob_same_content", "asset_path_stale")

#: 不可修复原因（只报告）。
UNREPAIRABLE_REASONS = ("no_object_id", "no_asset", "no_blob",
                        "sha_mismatch", "path_escapes_root", "no_sha256")


def _safe_relpath(relative_path):
    """库里的相对路径 → 根内路径；越界/绝对路径返回 None（不解析）。"""
    raw = str(relative_path or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or os.path.isabs(raw):
        return None
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _absolute(evidence_root, relative_path):
    parts = str(relative_path).split("/")
    return os.path.join(os.path.abspath(evidence_root), *parts)


def _connect_readonly(db_path):
    """只读连接：先常规只读，受限环境再退到 immutable（不建任何旁挂文件）。

    注意 sqlite3.connect 是**惰性**的：库打不开时异常不在 connect 抛出，而是
    推迟到第一条语句。所以这里显式探一次 schema——否则"打不开"会被当成
    "没有数据"，报出 0 行这种静默假结论（已实测）。
    """
    quoted = str(db_path).replace("\\", "/")
    last = None
    for uri in ("file:%s?mode=ro" % quoted,
                "file:%s?mode=ro&immutable=1" % quoted):
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            try:
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except Exception:
                conn.close()
                raise
            return conn
        except sqlite3.OperationalError as exc:
            last = exc
    raise last if last is not None else sqlite3.OperationalError("open_failed")


def _assets_for(conn, object_id):
    try:
        return conn.execute(
            "SELECT path, sha256 FROM evidence_assets"
            " WHERE owner_type='tracked_object' AND owner_id=?"
            " AND kind='clean_best_frame' ORDER BY updated_at DESC, asset_id",
            (object_id,)).fetchall()
    except sqlite3.OperationalError:
        return []


def _blob_for_sha(evidence_root, sha256):
    """哈希区里该内容的文件；路径结构合法且文件存在才返回相对路径。"""
    sha = str(sha256 or "").lower()
    if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
        return None
    try:
        relative = blob_relpath(sha)
    except ValueError:
        return None
    if not os.path.isfile(_absolute(evidence_root, relative)):
        return None
    return relative


def _verified(evidence_root, relative, sha256):
    """内容复核：文件名是哈希，落盘内容必须真的等哈希（防半截/被改）。"""
    status, _content = read_verified(_absolute(evidence_root, relative), sha256)
    return status == "ok"


def _resolve_row(conn, evidence_root, row):
    """单行判定：返回 (repair_relative_or_None, reason, detail)。"""
    raw = str(row["path"] or "")
    safe = _safe_relpath(raw)
    if safe is None:
        return None, "path_escapes_root", raw[:160]
    object_id = row["object_id"]
    if not object_id:
        return None, "no_object_id", ""
    assets = _assets_for(conn, object_id)
    if not assets:
        return None, "no_asset", str(object_id)[:80]
    mismatch = False
    for asset in assets:
        sha = str(asset["sha256"] or "")
        if not sha:
            mismatch = True
            continue
        blob = _blob_for_sha(evidence_root, sha)
        if blob is None:
            mismatch = True
            continue
        if not _verified(evidence_root, blob, sha):
            mismatch = True
            continue
        # 资产自己登记的就是这个路径且存在 → 属于"资产路径过期"，同样可修。
        return blob, "blob_same_content", ""
    return None, "sha_mismatch" if mismatch else "no_blob", str(object_id)[:80]


def _table_columns(conn, table):
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.OperationalError:
        return set()


#: 修复只允许落在这几张表／这几个主键列上（表名、列名拼进 SQL 前必须过这道
#: 闸；值仍然一律参数绑定）。清单之外的一律拒绝，绝不按库里的字符串拼 SQL。
_UPDATABLE = {
    "event_facts": "event_id",
    "tracked_objects": "object_id",
    "semantic_events": "semantic_event_id",
    "evidence_assets": "asset_id",
}


def _checked_table(table):
    if table not in _UPDATABLE:
        raise ValueError("拒绝改写非白名单表: %r" % (table,))
    return table


def _checked_key(table):
    return _UPDATABLE[_checked_table(table)]


def plan(db_path, evidence_root):
    """只读预览：找出指不到文件的证据引用，给出可修复清单。

    返回结构（确定性排序）：
      {"db":…, "evidence_root":…, "backup_hint":…,
       "scanned": n, "missing": n, "repairable": n, "unrepairable": n,
       "items": [ {table, key, column, object_id, path, action, reason,
                   target, detail} … ]}
    """
    db_path = os.path.abspath(str(db_path))
    evidence_root = os.path.abspath(str(evidence_root))
    summary = {"db": db_path, "evidence_root": evidence_root,
               "backup_hint": "%s.bak-repair-<时间>" % db_path,
               "scanned": 0, "missing": 0, "repairable": 0,
               "unrepairable": 0, "items": []}
    if not os.path.isfile(db_path):
        summary["error"] = "db_missing"
        return summary
    try:
        conn = _connect_readonly(db_path)
    except sqlite3.Error:
        # 打不开 ≠ 没有数据：如实报错，绝不输出"0 行需修复"这种假结论。
        summary["error"] = "db_unreadable"
        return summary
    conn.row_factory = sqlite3.Row
    try:
        for table, column, key_column, object_column in LEGACY_PATH_COLUMNS:
            columns = _table_columns(conn, table)
            if column not in columns or key_column not in columns:
                continue
            object_expr = (object_column if object_column in columns
                           else "NULL")
            rows = conn.execute(
                "SELECT %s AS key, %s AS object_id, %s AS path"
                " FROM %s WHERE %s IS NOT NULL AND %s <> ''"
                " ORDER BY 1" % (key_column, object_expr, column, table,
                                 column, column)).fetchall()
            for row in rows:
                summary["scanned"] += 1
                safe = _safe_relpath(row["path"])
                if safe is not None and os.path.isfile(
                        _absolute(evidence_root, safe)):
                    continue
                summary["missing"] += 1
                target, reason, detail = _resolve_row(conn, evidence_root, row)
                item = {"table": table, "key": row["key"],
                        "object_id": row["object_id"], "column": column,
                        "path": str(row["path"]), "detail": detail,
                        "reason": reason, "target": target,
                        "action": ("repoint" if target else "report_only")}
                if target:
                    summary["repairable"] += 1
                else:
                    summary["unrepairable"] += 1
                summary["items"].append(item)
        # 资产表自身：登记的路径指不到文件，但哈希区里有同内容 → 同样是路径过期。
        if "path" in _table_columns(conn, "evidence_assets"):
            rows = conn.execute(
                "SELECT asset_id AS key, path, sha256,"
                " owner_id AS object_id FROM evidence_assets"
                " WHERE path IS NOT NULL AND path <> ''"
                " ORDER BY asset_id").fetchall()
            for row in rows:
                summary["scanned"] += 1
                safe = _safe_relpath(row["path"])
                if safe is not None and os.path.isfile(
                        _absolute(evidence_root, safe)):
                    continue
                summary["missing"] += 1
                sha = str(row["sha256"] or "")
                target = _blob_for_sha(evidence_root, sha)
                if target is not None and _verified(evidence_root, target, sha):
                    reason, detail = "asset_path_stale", ""
                else:
                    target = None
                    reason = "no_blob" if sha else "no_sha256"
                    detail = str(row["key"])[:80]
                item = {"table": "evidence_assets", "key": row["key"],
                        "object_id": row["object_id"], "column": "path",
                        "path": str(row["path"]), "detail": detail,
                        "reason": reason, "target": target,
                        "action": ("repoint" if target else "report_only")}
                if target:
                    summary["repairable"] += 1
                else:
                    summary["unrepairable"] += 1
                summary["items"].append(item)
    finally:
        conn.close()
    return summary


def backup_database(db_path, *, stamp=None):
    """整库备份为 `<库>.bak-repair-<时间>`；目标已存在则拒绝覆盖（抛错）。"""
    db_path = os.path.abspath(str(db_path))
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S", time.localtime())
    target = "%s.bak-repair-%s" % (db_path, stamp)
    if os.path.exists(target):
        raise RuntimeError("备份文件已存在，拒绝覆盖：%s" % (target,))
    source = sqlite3.connect(db_path, timeout=30.0)
    try:
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    if not os.path.isfile(target) or os.path.getsize(target) <= 0:
        raise RuntimeError("备份未生成：%s" % (target,))
    return target


def apply(planned, *, backup=True, stamp=None):
    """执行修复：备份 → 逐行复核 → 改路径。不可修复的行原样保留。

    返回：{"backup": 路径或 None, "updated": {表: 行数}, "repaired": n,
           "skipped": n, "failures": [原因…], "remaining": n}

    逐行在**执行时**重新复核内容哈希：预览到执行之间文件若被换掉，那一行
    就跳过并记 failure，绝不照着过期结论改库。
    """
    db_path = planned["db"]
    evidence_root = planned["evidence_root"]
    result = {"backup": None, "updated": {}, "repaired": 0, "skipped": 0,
              "failures": [], "remaining": 0}
    if planned.get("error"):
        # 预览都没读成库（打不开/不存在）：一行都不改，也不去生成备份。
        result["failures"].append("plan_unavailable:%s" % (planned["error"],))
        return result
    if not os.path.isfile(db_path):
        result["failures"].append("db_missing")
        return result
    if backup:
        try:
            result["backup"] = backup_database(db_path, stamp=stamp)
        except Exception as exc:  # noqa: BLE001
            result["failures"].append("backup_failed:%s" % (type(exc).__name__,))
            # 没执行就别声称"已无待修行"：如实回报预览到的缺失数。
            result["remaining"] = int(planned.get("missing") or 0)
            return result
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        for item in planned.get("items") or ():
            target = item.get("target")
            if not target:
                result["skipped"] += 1
                continue
            safe_target = _safe_relpath(target)
            if safe_target is None:
                result["skipped"] += 1
                result["failures"].append("target_invalid:%s" % (item.get("key"),))
                continue
            sha = os.path.basename(safe_target).split(".", 1)[0]
            if not _verified(evidence_root, safe_target, sha):
                result["skipped"] += 1
                result["failures"].append("content_changed:%s" % (item.get("key"),))
                continue
            # 表名/列名只来自本模块内的固定清单（LEGACY_PATH_COLUMNS 与
            # 字面量 evidence_assets），值一律参数绑定。
            cur = conn.execute(
                "UPDATE %s SET %s=? WHERE %s=? AND %s=?"
                % (_checked_table(item["table"]), item["column"],
                   _checked_key(item["table"]), item["column"]),
                (safe_target, item["key"], item["path"]))
            if cur.rowcount:
                result["repaired"] += cur.rowcount
                result["updated"][item["table"]] = (
                    result["updated"].get(item["table"], 0) + cur.rowcount)
            else:
                result["skipped"] += 1
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        result["failures"].append("db_error:%s" % (type(exc).__name__,))
    finally:
        conn.close()
    result["remaining"] = plan(db_path, evidence_root)["missing"]
    return result


def render_text(planned):
    """人读的预览文本（不写任何东西）。"""
    items = planned.get("items") or []
    by_reason = {}
    for item in items:
        by_reason[item["reason"]] = by_reason.get(item["reason"], 0) + 1
    lines = [
        "证据引用修复计划（未修改任何文件或数据库）",
        "  库文件            %s" % (planned["db"],),
        "  证据根            %s" % (planned["evidence_root"],),
    ]
    if planned.get("error"):
        lines.append("  结果              无法读取该库（%s）；未做任何修改。"
                     % (planned["error"],))
        return "\n".join(lines)
    lines.extend([
        "  检查的引用行      %d" % (planned["scanned"],),
        "  指不到文件的      %d" % (planned["missing"],),
        "  可修复            %d" % (planned["repairable"],),
        "  不可修复（仅报告）%d" % (planned["unrepairable"],),
    ])
    if by_reason:
        lines.append("  原因分布：")
        for reason in sorted(by_reason):
            lines.append("    %-20s %d" % (reason, by_reason[reason]))
    for item in items:
        if item["action"] == "repoint":
            lines.append("    [可修] %s %s → %s" % (
                item["table"], item["key"], item["target"]))
        else:
            lines.append("    [仅报告] %s %s（%s）%s" % (
                item["table"], item["key"], item["reason"],
                ("：" + item["detail"]) if item["detail"] else ""))
    lines.append("")
    lines.append("加 --apply 执行：先备份为 %s，再只改这些行的路径；"
                 "不可修复的行原样保留。" % (planned["backup_hint"],))
    return "\n".join(lines)


def digest_row(item):
    """一行修复项的稳定摘要（供报告/测试比对，不含时间）。"""
    payload = "%s|%s|%s|%s|%s" % (item.get("table"), item.get("key"),
                                  item.get("column"), item.get("path"),
                                  item.get("target"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
