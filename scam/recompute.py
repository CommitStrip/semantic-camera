"""recompute.py —— 历史证据重算：模型升级后，对旧证据重新理解。

为什么需要（这是架构能力，不是补丁）：语义层的价值依赖模型质量。模型换了、
提示词改了，历史结论就应该能重算。但重算**不能改历史**：

- 旧描述原样保留，新结果作为**新版本**追加，谁在哪一步产生的都能查；
- 新版本显式标注 recomputed=true 以及它替换的是哪一版；
- 默认只出候选清单（dry-run），真正调用模型要显式 apply 并给上限。

证据本身不动：重算只读已落库的帧，不重新抓流、不写新证据。
"""

from __future__ import annotations

import os
import time
from . import image_io

ENTITY = "scam.recompute-plan/v1"


def _rows(store, sql, params=()):
    try:
        return store.conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return []


def plan(db_path, *, since=None, until=None, camera=None, limit=20):
    """列出可重算的事件，不调用模型、不改数据。"""
    from .event_store import EventStore

    result = {"schema": ENTITY, "db": str(db_path), "available": True,
              "candidates": [], "counts": {}, "problems": [],
              "window": {"since": since, "until": until}}
    if not db_path or not os.path.isfile(str(db_path)):
        result["available"] = False
        result["problems"].append("db_missing")
        return result
    store = EventStore(str(db_path))
    try:
        clause = ""
        params = []
        if since is not None:
            clause += " AND e.t_start>=?"
            params.append(float(since))
        if until is not None:
            clause += " AND e.t_start<=?"
            params.append(float(until))
        if camera:
            clause += " AND e.camera_id=?"
            params.append(camera)
        rows = _rows(store,
                     "SELECT e.event_id AS event_id, e.camera_id AS camera_id,"
                     " e.t_start AS t_start, e.t_end AS t_end"
                     " FROM events e"
                     " WHERE EXISTS (SELECT 1 FROM description_versions d"
                     "  WHERE d.event_id=e.event_id)"
                     " AND EXISTS (SELECT 1 FROM event_evidence l"
                     "  JOIN evidence v ON v.evidence_id=l.evidence_id"
                     "  WHERE l.event_id=e.event_id AND v.kind='frame'"
                     "  AND v.state='available')"
                     + clause + " ORDER BY e.t_start DESC LIMIT ?",
                     tuple(params + [int(limit)]))
        base = os.path.dirname(os.path.abspath(str(db_path)))
        for row in rows:
            versions = _rows(store,
                             "SELECT description_id, version, text, model_ref"
                             " FROM description_versions"
                             " WHERE event_id=? ORDER BY version DESC",
                             (row["event_id"],))
            if not versions:
                continue
            newest = versions[0]
            frame = _rows(store,
                          "SELECT v.evidence_id, v.path FROM event_evidence l"
                          " JOIN evidence v ON v.evidence_id=l.evidence_id"
                          " WHERE l.event_id=? AND v.kind='frame'"
                          " AND v.state='available'"
                          " ORDER BY l.created_at DESC LIMIT 1",
                          (row["event_id"],))
            if not frame:
                continue
            full = os.path.join(base, frame[0]["path"] or "")
            if not os.path.isfile(full):
                result["problems"].append("frame_missing:%s" % row["event_id"])
                continue
            result["candidates"].append({
                "event_id": row["event_id"],
                "camera": row["camera_id"],
                "t_start": row["t_start"],
                "t_end": row["t_end"],
                "frame_evidence_id": frame[0]["evidence_id"],
                "current_version": newest["version"],
                "current_text": newest["text"],
                "current_model_ref": newest["model_ref"],
            })
        result["counts"] = {"candidates": len(result["candidates"])}
    finally:
        store.close()
    return result


def _load_frame(store, candidate):
    try:
        row = store.conn.execute(
            "SELECT evidence_id, path FROM evidence WHERE evidence_id=?",
            (candidate.get("frame_evidence_id"),)).fetchone()
    except Exception:  # noqa: BLE001
        return None, None
    if row is None:
        return None, None
    base = os.path.dirname(os.path.abspath(store.path))
    full = os.path.join(base, row["path"] or "")
    try:
        import cv2
        image = image_io.imread(full)
    except Exception:  # noqa: BLE001
        return None, None
    if image is None:
        return None, None
    return image, row["evidence_id"]


def apply(plan_doc, provider, *, model_ref="unknown", prompt=None, limit=None,
          dry_run=False):
    """按计划重算。每成功一条就追加一个新版本，旧版本不动。"""
    from .event_store import EventStore
    from .understanding_worker import DEFAULT_PROMPT

    prompt = prompt or DEFAULT_PROMPT
    outcome = {"processed": 0, "skipped": 0, "failed": 0,
               "new_versions": [], "failures": []}
    if dry_run:
        outcome["skipped"] = len((plan_doc or {}).get("candidates") or [])
        return outcome
    if not plan_doc or not plan_doc.get("available"):
        outcome["failures"].append("plan_unavailable")
        return outcome
    if provider is None:
        outcome["failures"].append("provider_missing")
        return outcome
    candidates = list(plan_doc.get("candidates") or [])
    if limit is not None:
        candidates = candidates[:max(0, int(limit))]
    store = EventStore(str(plan_doc["db"]))
    try:
        for candidate in candidates:
            frame, evidence_id = _load_frame(store, candidate)
            if frame is None:
                outcome["failed"] += 1
                outcome["failures"].append(
                    "frame_unreadable:%s" % candidate["event_id"])
                continue
            try:
                result = provider.understand_frames(prompt, [frame], None)
            except Exception as exc:  # noqa: BLE001
                outcome["failed"] += 1
                outcome["failures"].append("infer:%s:%s"
                                           % (candidate["event_id"],
                                              type(exc).__name__))
                continue
            text = (result.get("text") if isinstance(result, dict) else "") or ""
            text = text.strip()
            if not text:
                outcome["failed"] += 1
                outcome["failures"].append("empty:%s" % candidate["event_id"])
                continue
            versions = _rows(store, "SELECT version FROM description_versions"
                                    " WHERE event_id=? ORDER BY version DESC",
                             (candidate["event_id"],))
            next_version = (versions[0]["version"] if versions else 0) + 1
            payload = {
                "recomputed": True,
                "replaces_version": candidate.get("current_version"),
                "previous_text": candidate.get("current_text"),
                "previous_model_ref": candidate.get("current_model_ref"),
                "frame_evidence_id": evidence_id,
                "recompute_at": time.time(),
            }
            store.add_description(
                "desc:%s:v%d" % (candidate["event_id"], next_version),
                candidate["event_id"], next_version, "vlm", text, "low",
                evidence_refs=((evidence_id,) if evidence_id else ()),
                model_ref=model_ref, t_created=time.time(),
                payload=payload)
            outcome["processed"] += 1
            outcome["new_versions"].append(
                {"event_id": candidate["event_id"], "version": next_version})
    finally:
        store.close()
    return outcome


def render_text(plan_doc, outcome=None):
    if not plan_doc.get("available"):
        return "重算计划不可用：%s" % (", ".join(plan_doc.get("problems") or []))
    lines = ["历史证据重算（候选 %s 条）"
             % (plan_doc.get("counts") or {}).get("candidates")]
    for candidate in (plan_doc.get("candidates") or [])[:10]:
        lines.append("  %s  %s  当前 v%s  %s"
                     % (time.strftime("%m-%d %H:%M",
                                      time.localtime(candidate["t_start"] or 0)),
                        candidate["camera"], candidate["current_version"],
                        (candidate["current_text"] or "")[:40]))
    if outcome is not None:
        lines.append("")
        lines.append("结果：成功 %s，失败 %s，跳过 %s"
                     % (outcome.get("processed"), outcome.get("failed"),
                        outcome.get("skipped")))
        for failure in (outcome.get("failures") or [])[:5]:
            lines.append("  未完成：%s" % failure)
    lines.append("")
    lines.append("旧描述不会被覆盖：重算结果作为新版本追加，并标注来源。")
    return "\n".join(lines)
