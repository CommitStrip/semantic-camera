"""layer_metrics.py —— 分层度量：L1 / L2 / L3 各自的产出、延迟与成本。

为什么必须分层（愿景原文）：三层的失败代价完全不同，混在一个总数里
既看不出问题，也无法判断“加这一层值不值”。

本模块只报告**可观测事实**，不制造指标：

- 产出：每层实际产出了什么（观察、裁图、版本、叙事）；
- 延迟：每层的时延分位，且叙事与首版分开（延迟谱分层）；
- 成本：模型调用次数与输出字数，按层与相机分摊；
- 准确率：**没有人工标注就写 unmeasured**，绝不用“机检通过率”冒充准确率。
"""

from __future__ import annotations

import json
import os

ENTITY = "scam.layer-metrics/v1"


def _percentile(values, fraction):
    """分位值：空集返回 None，不拿 0 冒充。"""
    items = sorted(value for value in values if value is not None)
    if not items:
        return None
    index = min(len(items) - 1, int(len(items) * fraction))
    return round(items[index], 3)


def _stats(values):
    items = sorted(value for value in values if value is not None)
    if not items:
        return {"n": 0, "p50": None, "p90": None, "max": None}
    return {"n": len(items),
            "p50": _percentile(items, 0.5),
            "p90": _percentile(items, 0.9),
            "max": round(items[-1], 3)}


def collect(db_path):
    """采集分层指标。库不存在时如实返回 unavailable，不编数。"""
    from .event_store import EventStore

    report = {"schema": ENTITY, "db": str(db_path), "available": True,
              "window": {}, "L1": {}, "L2": {}, "L3": {}, "cost": {},
              "accuracy": {}, "problems": []}
    if not db_path or not os.path.isfile(str(db_path)):
        report["available"] = False
        report["problems"].append("db_missing")
        return report
    store = EventStore(str(db_path))
    try:
        _collect_l1(store, report)
        _collect_l2(store, report)
        _collect_l3(store, report)
        _collect_cost(store, report)
        _collect_accuracy(report)
    finally:
        store.close()
    return report


def _rows(store, sql, params=()):
    try:
        return store.conn.execute(sql, params).fetchall()
    except Exception:  # noqa: BLE001
        return []


def _collect_l1(store, report):
    observations = _rows(store, "SELECT kind, observed_at FROM observations")
    events = _rows(store, "SELECT event_id, t_start, t_end, observation_count,"
                          " state FROM events")
    frames = _rows(store, "SELECT evidence_id FROM evidence"
                          " WHERE kind='frame' AND state='available'")
    by_kind = {}
    for row in observations:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
    # 只统计成员挂载的延迟：late_archive 是"事件已闭合后才到的观察"
    # 的归档路径，本来就发生在事件结束后，把它算进实时性指标会得出
    # 假的高延迟（实测曾因此误报 37.6% 观察晚挂载）。
    attach = _rows(
        store,
        "SELECT eo.role AS role, eo.attached_at AS attached_at,"
        " o.observed_at AS observed_at"
        " FROM event_observations eo JOIN observations o"
        " ON o.observation_id = eo.observation_id")
    latencies = []
    archived = 0
    for row in attach:
        if row["attached_at"] is None or row["observed_at"] is None:
            continue
        if row["role"] == "late_archive":
            archived += 1
            continue
        latencies.append(row["attached_at"] - row["observed_at"])
    per_event = [row["observation_count"] for row in events
                 if row["observation_count"] is not None]
    # 大量观察"秒挂"，但有一小部分要等很久才挂上事件——这类晚形成的事件
    # 会把下游延迟整体拖长，单看平均数会被掩盖，所以单独报一个占比。
    late = sum(1 for value in latencies if value is not None and value > 5.0)
    report["L1"] = {
        "observations": len(observations),
        "observations_by_kind": by_kind,
        "events": len(events),
        "events_open": sum(1 for row in events if row["state"] == "open"),
        "observations_per_event": _stats(per_event),
        "frame_evidence": len(frames),
        "attach_latency": _stats(latencies),
        "attach_late_share": (round(late / len(latencies), 3)
                             if latencies else None),
        "attach_late_threshold_s": 5.0,
        # 归档观察单独计数：它们是设计上的补记，不参与实时性判断。
        "late_archive_observations": archived,
    }


def _collect_l2(store, report):
    crops = _rows(store, "SELECT evidence_id FROM evidence"
                         " WHERE kind='crop' AND state='available'")
    versions = _rows(store, "SELECT event_id, version, t_created, payload,"
                            " model_ref FROM description_versions")
    enhanced = 0
    covers_close = 0
    l2_used = l2_skipped = 0
    per_event = {}
    for row in versions:
        per_event.setdefault(row["event_id"], []).append(row)
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        layers = payload.get("layers") or {}
        l2 = layers.get("l2") if isinstance(layers, dict) else None
        if isinstance(l2, dict):
            # L2 到底参与了没有：used=False 就是降级，不能算成"看过关系"。
            if l2.get("used"):
                l2_used += 1
            else:
                l2_skipped += 1
        if payload.get("derived_from_ref"):
            enhanced += 1
        if payload.get("covers_close"):
            covers_close += 1
    deltas = []
    for rows_for_event in per_event.values():
        ordered = sorted(rows_for_event, key=lambda item: item["version"] or 0)
        if len(ordered) >= 2:
            first = ordered[0]["t_created"]
            second = ordered[1]["t_created"]
            if first is not None and second is not None:
                deltas.append(second - first)
    failed = _rows(store, "SELECT attempt_id FROM understanding_attempts"
                          " WHERE outcome='failed'")
    report["L2"] = {
        "crop_evidence": len(crops),
        "enhanced_versions": enhanced,
        "versions_covering_close": covers_close,
        "l2_used_versions": l2_used,
        "l2_skipped_versions": l2_skipped,
        "second_version_latency": _stats(deltas),
        "failed_attempts": len(failed),
    }


def _collect_l3(store, report):
    events = _rows(store, "SELECT event_id, t_start, t_end, t_last FROM events")
    versions = _rows(store, "SELECT event_id, version, t_created, text, payload"
                            " FROM description_versions")
    window_by_event = {}
    for row in events:
        window_by_event[row["event_id"]] = row
    first_visible = []
    narratives = []
    honest = 0
    narrative_latency = []
    inference_versions = 0
    for row in versions:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            payload = {}
        event = window_by_event.get(row["event_id"])
        if row["version"] == 1 and event and row["t_created"] is not None \
                and event["t_start"] is not None:
            first_visible.append(row["t_created"] - event["t_start"])
        if payload.get("inference"):
            inference_versions += 1
        if payload.get("layer") == "narrative":
            narratives.append(row)
            if payload.get("honest_unknown"):
                honest += 1
            if event and row["t_created"] is not None:
                end = event["t_end"] or event["t_last"] or event["t_start"]
                if end is not None:
                    narrative_latency.append(row["t_created"] - end)
    report["L3"] = {
        "versions": len(versions),
        "first_visible_latency": _stats(first_visible),
        "narratives": len(narratives),
        "narratives_honest_unknown": honest,
        "inference_versions": inference_versions,
        "narrative_latency": _stats(narrative_latency),
    }


def _collect_cost(store, report):
    versions = _rows(store, "SELECT e.camera_id AS camera_id, d.text AS text,"
                            " d.source AS source FROM description_versions d"
                            " LEFT JOIN events e ON e.event_id=d.event_id")
    ok_attempts = _rows(store, "SELECT model_ref FROM understanding_attempts"
                               " WHERE outcome='ok'")
    by_camera = {}
    chars = 0
    for row in versions:
        chars += len(row["text"] or "")
        camera = row["camera_id"] or "unknown"
        by_camera[camera] = by_camera.get(camera, 0) + 1
    events = _rows(store, "SELECT event_id FROM events")
    models = {}
    for row in ok_attempts:
        ref = row["model_ref"] or "unknown"
        models[ref] = models.get(ref, 0) + 1
    narratives = 0
    for row in versions:
        pass
    calls = len(ok_attempts)
    report["cost"] = {
        "model_calls_recorded": calls,
        "calls_by_model": models,
        "versions_by_camera": by_camera,
        "chars_out": chars,
        "events": len(events),
        "versions_per_event": (round(len(versions) / len(events), 2)
                               if events else None),
        "note": "叙事调用未单独计数，实际调用次数可能高于 recorded",
        "narratives": narratives,
    }


def _collect_accuracy(report):
    """准确率只能来自人工标注；没有就如实说没有。"""
    report["accuracy"] = {
        "measured": False,
        "reason": "no_human_labels",
        "detail": ("描述与叙事的准确性需要人工判定。系统内部的措辞分级"
                   "（观察/推断/不确定）只是表述分类，不是准确率。"),
        "how": ("导出待判样本 → 人工填判定 → 计分；"
                "未判完不会被算成判对。"),
    }


def render_text(report):
    """人读报告：只写数值，没有的写“未测”。"""
    if not report.get("available"):
        return "分层度量不可用：%s" % (", ".join(report.get("problems") or []))
    lines = ["分层度量 %s" % report["schema"]]

    def block(name, title, fields):
        section = report.get(name) or {}
        lines.append("")
        lines.append("[%s] %s" % (name, title))
        for key, label in fields:
            value = section.get(key)
            if isinstance(value, dict):
                if value.get("n"):
                    lines.append("  %-22s n=%s p50=%ss p90=%ss max=%ss"
                                 % (label, value["n"], value["p50"],
                                    value["p90"], value["max"]))
                else:
                    lines.append("  %-22s 未测" % (label,))
            elif value is None:
                lines.append("  %-22s 未测" % (label,))
            else:
                lines.append("  %-22s %s" % (label, value))

    block("L1", "感知层", [
        ("observations", "观察数"), ("events", "事件数"),
        ("events_open", "未闭合事件"), ("frame_evidence", "证据帧"),
        ("attach_latency", "成员挂载延迟"),
        ("attach_late_share", "成员挂载超 5 秒占比"),
        ("late_archive_observations", "归档观察（设计补记）")])
    block("L2", "情境层", [
        ("crop_evidence", "裁图证据"), ("enhanced_versions", "增强版本"),
        ("versions_covering_close", "覆盖闭合的版本"),
        ("second_version_latency", "第二版追加延迟"),
        ("failed_attempts", "失败尝试")])
    block("L3", "叙事层", [
        ("versions", "描述版本"), ("first_visible_latency", "首版可见延迟"),
        ("narratives", "叙事条数"), ("narratives_honest_unknown", "承认判不出"),
        ("narrative_latency", "叙事延迟")])
    block("cost", "成本", [
        ("model_calls_recorded", "已记录调用"), ("chars_out", "输出字数"),
        ("versions_per_event", "每事件版本数"), ("events", "事件数")])
    accuracy = report.get("accuracy") or {}
    lines.append("")
    lines.append("[准确率] %s" % (
        "已测" if accuracy.get("measured") else "未测（%s）"
        % accuracy.get("reason")))
    return "\n".join(lines)
