"""history_import.py —— 旧库只读 → 新事件库一次性导入（收敛设计 §5.2）。

纪律：

- 旧库以 SQLite URI `mode=ro` 打开，只读查询；绝不 UPDATE/DELETE/写事务；
- 目标库必须是**全新文件**（已存在即拒绝），导入后不做长期双写；
- 事件、观察、证据、描述版本、提醒、规则裁决一次性写入，冲突显式列出；
- 导入在单事务内完成；任一步失败整体回滚并保留失败报告；
- 输出结构化迁移报告（数量、哈希、冲突、缺失证据），供人工核对。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from .event_store import EventStore
from .observation import Observation


class HistoryImportError(RuntimeError):
    """旧库不可读、目标已存在或导入失败。"""


_LEGACY_TABLES = ("event_facts", "tracked_objects", "review_segments",
                  "semantic_events", "event_descriptions",
                  "event_notifications", "event_escalations",
                  "evidence_assets")

#: 旧库真实存在的闭合原因 → 新库白名单原因。未列出者一律显式记冲突并降级
#: manual_close，绝不静默改写成“正常”。
_END_REASON_MAP = {
    "track-lost": "manual_close",
    "stream-lost": "manual_close",
    "camera-stopped": "shutdown",
    "recovered_after_restart": "crash_recovery",
    "detection-lost": "manual_close",
    "zone-leave": "manual_close",
    "shutdown": "shutdown",
    "crash_recovery": "crash_recovery",
    "manual_close": "manual_close",
    "quiesce_timeout": "quiesce_timeout",
    "quiesce_gap": "quiesce_gap",
    "run_end": "run_end",
}



def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _open_readonly(path):
    uri = "file:%s?mode=ro" % Path(path).as_posix()
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _require_legacy_schema(conn):
    present = {row["name"] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [name for name in _LEGACY_TABLES if name not in present]
    if missing:
        raise HistoryImportError(
            "旧库缺少必需表 %s——拒绝导入（不猜测结构）" % (missing,))


def _json(raw, default):
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _legacy_run_id(event_id):
    """旧事件没有运行身份；用其自身主键构造确定性的历史运行标识。

    历史导入不伪造“同一运行”，而是让每个旧事件在自己的历史运行下可追溯。
    """
    return "legacy:" + hashlib.sha256(str(event_id).encode("utf-8")).hexdigest()[:16]


def _legacy_observation_id(event_id):
    return "legacy-obs:" + hashlib.sha256(str(event_id).encode("utf-8")).hexdigest()[:24]


def _legacy_description_id(event_id, version):
    return "legacy-desc:%s:v%s" % (event_id, version)


def _legacy_notification_id(event_id, notification_id):
    return "legacy-notif:%s:%s" % (event_id, notification_id)


def _legacy_decision_id(semantic_event_id):
    return "legacy-decision:%s" % (semantic_event_id,)


def _legacy_evidence_id(asset_id):
    return "legacy-evidence:%s" % (asset_id,)


def import_history(legacy_path, target_path):
    """把旧库一次性导入全新的新事件库，返回迁移报告。

    旧库只读；目标文件已存在即拒绝；导入失败时目标文件删除（不含既有文件）。
    """
    legacy = Path(legacy_path)
    target = Path(target_path)
    if not legacy.is_file():
        raise HistoryImportError("旧库不存在: %s" % (legacy,))
    if target.exists():
        raise HistoryImportError("目标库已存在，拒绝覆盖: %s" % (target,))
    target.parent.mkdir(parents=True, exist_ok=True)

    report = {
        "legacy_path": str(legacy),
        "legacy_sha256": _sha256_file(legacy),
        "target_path": str(target),
        "generated_at": time.time(),
        "counts": {},
        "conflicts": [],
        "missing_evidence": [],
        "unmapped": [],
        "imported": False,
    }

    source = _open_readonly(legacy)
    store = None
    try:
        _require_legacy_schema(source)
        store = EventStore(target)
        with store.transaction():
            _import_rows(source, store, report)
        report["imported"] = True
    except Exception:
        report["error"] = "history_import_failed"
        if store is not None:
            store.close()
            store = None
        # 只删除本次新建的目标；目标在开始时已确认不存在。SQLite WAL/SHM
        # 也必须一并清理，否则下一次导入会看到“目标已存在”的假象。
        for candidate in (target, Path(str(target) + "-wal"),
                          Path(str(target) + "-shm")):
            try:
                candidate.unlink()
            except OSError:
                pass
        raise
    finally:
        source.close()
        if store is not None:
            store.close()

    report["target_sha256"] = _sha256_file(target)
    return report


def _import_rows(source, store, report):
    counts = {name: 0 for name in ("events", "observations", "evidence",
                                   "descriptions", "notifications",
                                   "rule_decisions")}

    objects = {row["object_id"]: row for row in source.execute(
        "SELECT * FROM tracked_objects")}
    reviews = {row["review_id"]: row for row in source.execute(
        "SELECT * FROM review_segments")}
    semantic = {row["semantic_event_id"]: row for row in source.execute(
        "SELECT * FROM semantic_events")}
    facts = source.execute("SELECT * FROM event_facts ORDER BY t_start").fetchall()

    for fact in facts:
        event_id = fact["event_id"]
        run_id = _legacy_run_id(event_id)
        obs_id = _legacy_observation_id(event_id)
        obj = objects.get(fact["object_id"])
        if obj is None:
            report["conflicts"].append({
                "kind": "orphan_event_object", "event_id": event_id,
                "object_id": fact["object_id"]})
        payload = _json(fact["payload"], {})
        payload.update({
            "legacy_event_id": event_id,
            "legacy_object_id": fact["object_id"],
            "legacy_review_id": fact["review_id"],
            "legacy_evidence_state": fact["evidence_state"],
            "legacy_best_frame_path": fact["best_frame_path"],
            "legacy_end_reason": fact["end_reason"],
        })
        if obj is not None:
            # 对象与审查段没有独立迁移表：其完整历史属性必须保留在观察
            # payload 中，不能只留一个 object_id 字符串。
            payload["legacy_object"] = dict(obj)
        review = reviews.get(fact["review_id"])
        if review is not None:
            payload["legacy_review"] = dict(review)
        observation = Observation(
            observation_id=obs_id, camera_id=fact["camera"], run_id=run_id,
            kind="object", observed_at=float(fact["t_start"]),
            frame_id=None, time_kind="host_receive", payload=payload,
            object_ref=fact["object_id"])
        if not store.record_observation(observation, commit=False):
            report["conflicts"].append({
                "kind": "duplicate_observation", "event_id": event_id})
        store.open_event(event_id, fact["camera"], run_id, obs_id,
                         float(fact["t_start"]), commit=False)
        store.attach_observation(event_id, obs_id, "member", commit=False)
        store.advance_event(
            event_id, t_last=float(fact["t_last"]),
            kind="object", object_ref=fact["object_id"], commit=False)
        if fact["t_end"] is not None:
            legacy_reason = fact["end_reason"]
            reason = _END_REASON_MAP.get(legacy_reason, "manual_close")
            if reason != legacy_reason:
                report["conflicts"].append({
                    "kind": "end_reason_mapped", "event_id": event_id,
                    "legacy": legacy_reason, "mapped": reason})
            store.close_event(event_id, float(fact["t_end"]), reason,
                             commit=False)
        counts["events"] += 1
        counts["observations"] += 1

        for description in source.execute(
                "SELECT * FROM event_descriptions WHERE event_id=?"
                " ORDER BY version", (event_id,)):
            source_kind = (description["source"]
                           if description["source"] in
                           ("initial_observation", "pattern", "vlm", "human")
                           else "vlm")
            if source_kind != description["source"]:
                report["conflicts"].append({
                    "kind": "description_source_mapped",
                    "event_id": event_id, "legacy": description["source"],
                    "mapped": source_kind})
            if store.add_description(
                    _legacy_description_id(event_id, description["version"]),
                    event_id, int(description["version"]), source_kind,
                    description["text"], description["uncertainty"],
                    evidence_refs=_json(description["evidence_refs"], []),
                    t_created=float(description["t_created"]),
                    payload=_json(description["payload"], None),
                    commit=False):
                counts["descriptions"] += 1

        for notification in source.execute(
                "SELECT * FROM event_notifications WHERE event_id=?"
                " ORDER BY created_at", (event_id,)):
            if store.add_notification(
                    _legacy_notification_id(
                        event_id, notification["notification_id"]),
                    event_id, notification["kind"], notification["text"],
                    dedupe_key=notification["dedupe_key"],
                    channel=notification["channel"],
                    t_event=notification["t_event"],
                    created_at=float(notification["created_at"]),
                    state=notification["state"],
                    payload=_json(notification["payload"], None),
                    commit=False):
                counts["notifications"] += 1

    for semantic_event_id, row in semantic.items():
        linked_event = None
        for fact in facts:
            if fact["review_id"] == row["review_id"] and \
                    row["review_id"] is not None:
                linked_event = fact["event_id"]
                break
        if linked_event is None:
            report["unmapped"].append({
                "kind": "semantic_event_without_event",
                "semantic_event_id": semantic_event_id})
        severity = row["severity"] if row["severity"] in (
            "low", "medium", "high") else "medium"
        evidence_state = row["evidence_state"] if row["evidence_state"] in (
            "metadata_only", "image_only", "full") else "metadata_only"
        if store.add_rule_decision(
                _legacy_decision_id(semantic_event_id), row["camera"],
                row["template"], severity, row["state"],
                float(row["t_start"]), float(row["t_last"]),
                event_id=linked_event, zone_id=row["zone_id"],
                t_end=row["t_end"], end_reason=row["end_reason"],
                evidence_state=evidence_state,
                payload=_json(row["payload"], {}), commit=False):
            counts["rule_decisions"] += 1

    for asset in source.execute("SELECT * FROM evidence_assets"):
        state = asset["state"] if asset["state"] in (
            "available", "missing", "corrupt") else "missing"
        if state != asset["state"]:
            report["conflicts"].append({
                "kind": "evidence_state_mapped",
                "asset_id": asset["asset_id"], "legacy": asset["state"],
                "mapped": state})
        kind = {"clean_best_frame": "frame", "recording_segment": "clip",
                "event_clip": "clip"}.get(asset["kind"])
        if kind is None:
            report["unmapped"].append({
                "kind": "evidence_kind", "asset_id": asset["asset_id"],
                "legacy_kind": asset["kind"]})
            continue
        store.record_evidence(
            _legacy_evidence_id(asset["asset_id"]), asset["camera"], kind,
            asset["path"], asset["sha256"], int(asset["size_bytes"]),
            t_start=asset["t_start"], t_end=asset["t_end"],
            source="legacy:%s" % (asset["owner_type"],),
            created_at=float(asset["created_at"]), commit=False)
        if not Path(asset["path"]).is_file():
            # 历史证据只登记身份；文件是否仍在本机必须如实报告，不能因为
            # 有哈希就宣称证据可用。
            report["missing_evidence"].append({
                "asset_id": asset["asset_id"], "path": asset["path"]})
        if state != "available":
            store.mark_evidence_state(
                _legacy_evidence_id(asset["asset_id"]), state, commit=False)
        counts["evidence"] += 1

    report["counts"] = counts
