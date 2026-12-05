"""evidence_migration.py —— 把旧版证据图迁入内容哈希区（默认只出计划）。

旧版按"事件/对象"各存一份 JPEG，同一画面被反复保存（实测 3361 张里只有
约 304 种内容）。迁移把每种内容复制一份到 evidence/blobs/，再把两个库
（events-v3.db 与 scam.db）里的路径改指过去。

安全约束：
- 默认 dry-run：只读扫描与只读查库，不写任何文件、不改任何库；
- --apply：先整库备份两个库（<库>.bak-blobs-<时间>），备份失败即中止；
  只复制、改路径，**不删除原文件**；
- 删除原文件是单独的 delete_originals 开关：只删"哈希区已有同内容且两个库
  都不再引用"的原文件；需要用户另行确认后才可使用；
- 环境基线画面（*/baseline/*）有独立的所有权与完整性校验，不迁移。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time

from .blob_store import BLOB_DIR, blob_relpath, put_blob

EVENT_DB = "events-v3.db"
LEGACY_DB = "scam.db"

#: 旧版对象库里引用证据图（相对证据根）的列。
LEGACY_COLUMNS = (("evidence_assets", "path"),
                  ("tracked_objects", "best_frame_path"),
                  ("semantic_events", "best_frame_path"),
                  ("event_facts", "best_frame_path"))


def _sha256_file(path, chunk=1 << 20):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _readonly(path):
    return sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5.0)


def scan(storage_root):
    """扫描证据根下的旧版 JPEG（跳过哈希区与基线画面）。"""
    evidence_root = os.path.join(os.path.abspath(storage_root), "evidence")
    files = []
    skipped_baseline = 0
    if os.path.isdir(evidence_root):
        for root, dirs, names in os.walk(evidence_root):
            rel_dir = os.path.relpath(root, evidence_root).replace(os.sep, "/")
            if rel_dir == BLOB_DIR or rel_dir.startswith(BLOB_DIR + "/"):
                dirs[:] = []
                continue
            for name in sorted(names):
                if not name.lower().endswith((".jpg", ".jpeg")):
                    continue
                full = os.path.join(root, name)
                rel = os.path.relpath(full, evidence_root).replace(os.sep, "/")
                if "/baseline/" in "/" + rel:
                    skipped_baseline += 1
                    continue
                try:
                    sha, size = _sha256_file(full)
                except OSError:
                    continue
                files.append({"rel": rel, "sha256": sha, "size": size})
    unique = {}
    for item in files:
        unique.setdefault(item["sha256"], item["size"])
    return {"evidence_root": evidence_root, "files": files,
            "count": len(files), "unique": len(unique),
            "bytes_total": sum(item["size"] for item in files),
            "bytes_unique": sum(unique.values()),
            "skipped_baseline": skipped_baseline}


def _event_db_refs(event_db):
    """events-v3 里引用证据图的行：{evidence 根内相对路径: 行数}。"""
    refs = {}
    if not os.path.isfile(event_db):
        return refs
    conn = _readonly(event_db)
    try:
        rows = conn.execute("SELECT path FROM evidence"
                            " WHERE kind IN ('frame', 'crop')").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    for (path,) in rows:
        text = str(path or "").replace("\\", "/")
        if text.startswith("evidence/"):
            rel = text[len("evidence/"):]
            refs[rel] = refs.get(rel, 0) + 1
    return refs


def _legacy_refs(legacy_db):
    refs = {}
    if not os.path.isfile(legacy_db):
        return refs
    conn = _readonly(legacy_db)
    try:
        for table, column in LEGACY_COLUMNS:
            try:
                rows = conn.execute(
                    "SELECT %s FROM %s WHERE %s IS NOT NULL"
                    % (column, table, column)).fetchall()
            except sqlite3.OperationalError:
                continue
            for (path,) in rows:
                rel = str(path).replace("\\", "/")
                refs[rel] = refs.get(rel, 0) + 1
    finally:
        conn.close()
    return refs


def plan(storage_root):
    """只读：扫描文件、统计两个库的引用，给出迁移计划。"""
    storage_root = os.path.abspath(storage_root)
    scanned = scan(storage_root)
    event_refs = _event_db_refs(os.path.join(storage_root, EVENT_DB))
    legacy_refs = _legacy_refs(os.path.join(storage_root, LEGACY_DB))
    by_rel = {item["rel"]: item for item in scanned["files"]}
    mapping = {rel: blob_relpath(item["sha256"])
               for rel, item in by_rel.items()}
    unresolved = sorted(set(event_refs) | set(legacy_refs))
    unresolved = [rel for rel in unresolved
                  if rel not in by_rel and not rel.startswith(BLOB_DIR + "/")
                  and rel.lower().endswith((".jpg", ".jpeg"))
                  and "/baseline/" not in "/" + rel]
    return {"storage_root": storage_root, "scan": scanned,
            "mapping": mapping,
            "event_db_rows": sum(event_refs.get(rel, 0) for rel in by_rel),
            "legacy_db_rows": sum(legacy_refs.get(rel, 0) for rel in by_rel),
            "unreferenced_files": sum(
                1 for rel in by_rel
                if rel not in event_refs and rel not in legacy_refs),
            "references_to_missing_files": unresolved}


def _backup(db_path, stamp):
    target = "%s.bak-blobs-%s" % (db_path, stamp)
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
    return target


def apply(planned, *, delete_originals=False, now=None):
    """执行迁移：备份 → 复制到哈希区 → 两个库改路径；可选删除原文件。"""
    storage_root = planned["storage_root"]
    evidence_root = planned["scan"]["evidence_root"]
    event_db = os.path.join(storage_root, EVENT_DB)
    legacy_db = os.path.join(storage_root, LEGACY_DB)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    result = {"backups": [], "blobs_written": 0, "blobs_existing": 0,
              "event_rows_updated": 0, "legacy_rows_updated": 0,
              "originals_deleted": 0, "originals_kept": 0, "failures": []}
    # 1) 备份：任一失败就中止，什么都不改。
    for db_path in (event_db, legacy_db):
        if os.path.isfile(db_path):
            result["backups"].append(_backup(db_path, stamp))
    # 2) 复制到哈希区：按内容重新核对，文件中途变化则跳过它。
    mapping = {}
    for item in planned["scan"]["files"]:
        full = os.path.join(evidence_root, *item["rel"].split("/"))
        try:
            with open(full, "rb") as handle:
                content = handle.read()
        except OSError as exc:
            result["failures"].append("read:%s:%s" % (item["rel"],
                                                       type(exc).__name__))
            continue
        if hashlib.sha256(content).hexdigest() != item["sha256"]:
            result["failures"].append("changed:%s" % (item["rel"],))
            continue
        _sha, relative, created = put_blob(evidence_root, content)
        result["blobs_written" if created else "blobs_existing"] += 1
        mapping[item["rel"]] = relative
    # 3) 改路径（只改能映射到已写入哈希文件的行）。
    if os.path.isfile(event_db):
        from .event_store import EventStore
        # 打开即按需升级到 v11（升级前另有 .bak-v<旧版本> 备份）。
        with EventStore(event_db) as store:
            for old, new in mapping.items():
                cur = store.conn.execute(
                    "UPDATE evidence SET path=? WHERE path=?",
                    ("evidence/" + new, "evidence/" + old))
                result["event_rows_updated"] += cur.rowcount
            store.conn.commit()
    if os.path.isfile(legacy_db):
        conn = sqlite3.connect(legacy_db, timeout=30.0)
        try:
            for table, column in LEGACY_COLUMNS:
                for old, new in mapping.items():
                    try:
                        cur = conn.execute(
                            "UPDATE %s SET %s=? WHERE %s=?"
                            % (table, column, column), (new, old))
                    except sqlite3.OperationalError:
                        break           # 表不存在
                    result["legacy_rows_updated"] += cur.rowcount
            conn.commit()
        finally:
            conn.close()
    # 4) 删除原文件（单独开关）：哈希区已有同内容、两个库都不再引用。
    if delete_originals:
        event_refs = _event_db_refs(event_db)
        legacy_refs = _legacy_refs(legacy_db)
        for old, new in mapping.items():
            if old in event_refs or old in legacy_refs:
                result["originals_kept"] += 1
                continue
            blob = os.path.join(evidence_root, *new.split("/"))
            original = os.path.join(evidence_root, *old.split("/"))
            try:
                if not os.path.isfile(blob):
                    result["originals_kept"] += 1
                    continue
                os.remove(original)
                result["originals_deleted"] += 1
            except OSError as exc:
                result["failures"].append("delete:%s:%s"
                                          % (old, type(exc).__name__))
    return result


def render_text(planned):
    scanned = planned["scan"]
    return "\n".join([
        "证据去重迁移计划（未修改任何文件或数据库）",
        "  旧版证据图        %d 张（%.1f MB）" % (
            scanned["count"], scanned["bytes_total"] / 1048576.0),
        "  不同内容          %d 种（迁移后 %.1f MB）" % (
            scanned["unique"], scanned["bytes_unique"] / 1048576.0),
        "  事件库引用行      %d" % planned["event_db_rows"],
        "  对象库引用行      %d" % planned["legacy_db_rows"],
        "  无任何引用的文件  %d" % planned["unreferenced_files"],
        "  引用了但文件缺失  %d" % len(planned["references_to_missing_files"]),
        "  跳过的基线画面    %d" % scanned["skipped_baseline"],
        "",
        "加 --apply 执行：先备份两个库，再复制到 evidence/blobs/ 并改路径；"
        "原文件保留。"])
