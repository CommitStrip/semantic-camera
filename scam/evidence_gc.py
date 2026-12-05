"""evidence_gc.py —— 证据文件回收：只删"两个库都已无人引用"的文件。

哈希区（evidence/blobs/）由事件库（events-v3.db）与旧版对象库（scam.db）
共用：同一张图可能同时被两边引用。任何一边删行后想回收文件，都必须核对
两边都没有引用，否则就是删别人的证据。
"""

from __future__ import annotations

import os
import sqlite3

LEGACY_DB_NAME = "scam.db"
EVENT_DB_NAME = "events-v3.db"


def _readonly(db_path):
    return sqlite3.connect("file:%s?mode=ro" % db_path, uri=True,
                           timeout=5.0)


def event_db_referenced(evidence_root, evidence_relative, event_db=None):
    """事件库是否还引用该文件（evidence_relative 相对证据根）。

    事件库默认与证据根同级（<存储>/events-v3.db 与 <存储>/evidence/）。
    库缺失视为不引用；读不了视为"引用中"（宁可不删）。
    """
    root = os.path.abspath(evidence_root)
    if event_db is None:
        event_db = os.path.join(os.path.dirname(root), EVENT_DB_NAME)
    if not os.path.isfile(event_db):
        return False
    stored = os.path.relpath(
        os.path.join(root, *str(evidence_relative).split("/")),
        os.path.dirname(os.path.abspath(event_db))).replace(os.sep, "/")
    try:
        conn = _readonly(event_db)
    except sqlite3.Error:
        return True
    try:
        return conn.execute("SELECT 1 FROM evidence WHERE path=? LIMIT 1",
                            (stored,)).fetchone() is not None
    except sqlite3.OperationalError:
        return False            # 尚无 evidence 表
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def _legacy_referenced(legacy_db, evidence_relative):
    """旧版对象库是否还引用该文件（其路径相对证据根）。库缺失视为不引用；
    库读不了视为"引用中"（宁可不删）。"""
    if not legacy_db or not os.path.isfile(legacy_db):
        return False
    try:
        conn = _readonly(legacy_db)
    except sqlite3.Error:
        return True
    try:
        for sql in ("SELECT 1 FROM evidence_assets WHERE path=? LIMIT 1",
                    "SELECT 1 FROM tracked_objects WHERE best_frame_path=?"
                    " LIMIT 1",
                    "SELECT 1 FROM semantic_events WHERE best_frame_path=?"
                    " LIMIT 1",
                    "SELECT 1 FROM event_facts WHERE best_frame_path=?"
                    " LIMIT 1",
                    "SELECT 1 FROM environment_baselines"
                    " WHERE evidence_path=? LIMIT 1"):
            try:
                if conn.execute(sql, (evidence_relative,)).fetchone():
                    return True
            except sqlite3.OperationalError:
                continue        # 表不存在：这一项不构成引用
        return False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def remove_unreferenced(store, relative_paths, *, legacy_db=None):
    """回收事件库已删行的证据文件。

    relative_paths：相对事件库目录的路径（evidence.path 的格式）。
    返回 {"deleted": [...], "kept": [...], "missing": [...], "bytes": n}。
    """
    base = os.path.dirname(os.path.abspath(store.path))
    evidence_root = os.path.join(base, "evidence")
    if legacy_db is None:
        legacy_db = os.path.join(base, LEGACY_DB_NAME)
    result = {"deleted": [], "kept": [], "missing": [], "bytes": 0}
    for relative in dict.fromkeys(relative_paths or ()):
        if not relative:
            continue
        full = os.path.abspath(os.path.join(base, relative))
        root = os.path.normcase(evidence_root)
        try:
            inside = os.path.commonpath(
                (root, os.path.normcase(full))) == root
        except ValueError:
            inside = False
        if not inside:
            result["kept"].append(relative)        # 不在证据根内：不碰
            continue
        if store.evidence_path_referenced(relative):
            result["kept"].append(relative)
            continue
        legacy_relative = os.path.relpath(full, evidence_root).replace(
            os.sep, "/")
        if _legacy_referenced(legacy_db, legacy_relative):
            result["kept"].append(relative)
            continue
        try:
            size = os.path.getsize(full)
            os.remove(full)
        except FileNotFoundError:
            result["missing"].append(relative)
            continue
        except OSError:
            result["kept"].append(relative)
            continue
        result["deleted"].append(relative)
        result["bytes"] += size
    return result
