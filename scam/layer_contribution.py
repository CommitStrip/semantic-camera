"""layer_contribution.py —— 按"对最终描述的实际占比"衡量各层值不值得留。

为什么要有它
------------
删除一个架构层，理由不能是"看起来没用"，也不能是"测试分数低"。可核对的
事实是：**最终给用户看的那句话，有多少是这一层贡献的**。所以这里只统计
可归因的产出，不估分、不打分。

归因口径（全部来自已落库的行，不推断）：

- L1 感知：事件里检出的对象事实（object_facts）是否写进了描述。它决定
  "系统知不知道画面里有人"，是后续一切描述的前提。
- L2 情境：描述版本 payload 的 `layers.l2` 是否如实记成参与过（`used`），
  以及是否真的产出了关系——`skipped_*` 是降级，不算贡献。
- L3 叙事：描述版本里带 layer=narrative 标记的行。
- L4 融合：`payload.layer == "l4"` / `stage == "final"` 的最终记录行，以及
  "整理后是否比理解那句更长"这一可核对事实。

占比的分母是"该事件最终一条描述"。没有任何一层贡献时如实显示 0，
并标明样本量——样本太小时不给结论，只给事实。
"""

from __future__ import annotations

import json

ENTITY = "scam.layer-contribution/v1"

#: 样本量低于此值时不给出"该删"的倾向，只报事实。
MIN_SAMPLE = 20


def _loads(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def collect(db_path):
    """统计各层对最终描述的贡献。库不存在时如实返回 unavailable。"""
    import os

    from .event_store import EventStore

    report = {"schema": ENTITY, "db": str(db_path), "available": True,
              "min_sample": MIN_SAMPLE, "layers": {}, "events": 0,
              "warnings": []}
    if not db_path or not os.path.isfile(str(db_path)):
        report["available"] = False
        report["reason"] = "db_missing"
        return report

    store = EventStore(str(db_path))
    try:
        rows = list(store.conn.execute(
            "SELECT d.event_id, d.version, d.source, d.text, d.payload,"
            " d.model_ref FROM description_versions d"
            " ORDER BY d.event_id, d.version"))
        event_ids = {row["event_id"] for row in rows}
        report["events"] = len(event_ids)
        if not event_ids:
            report["available"] = False
            report["reason"] = "no_descriptions"
            return report

        # 每事件的最后一条描述 = 用户最终看到的那句
        final = {}
        for row in rows:
            final[row["event_id"]] = row

        l1_facts = l2_ok = l2_in_final = l3_narrative = l4_fused = 0
        l4_longer = 0
        l2_attempted = l4_attempted = 0
        l2_skipped = 0
        l2_details = {}
        for event_id, row in final.items():
            payload = _loads(row["payload"])
            if payload.get("object_facts"):
                l1_facts += 1
            if payload.get("layer") == "narrative":
                l3_narrative += 1
            layers = payload.get("layers") or {}
            l2 = layers.get("l2") if isinstance(layers, dict) else None
            final_is_l4 = (payload.get("layer") == "l4"
                           or payload.get("stage") == "final")
            if isinstance(l2, dict):
                l2_attempted += 1
                if l2.get("used"):
                    l2_ok += 1
                    # L2 只有经 L4 整理进最终记录才算"进了那句话"。
                    if final_is_l4:
                        l2_in_final += 1
                else:
                    l2_skipped += 1
                    detail = str(l2.get("status") or "unknown")
                    l2_details[detail] = l2_details.get(detail, 0) + 1
            if final_is_l4:
                l4_fused += 1
                v1_text = ""
                for candidate in rows:
                    if (candidate["event_id"] == event_id
                            and candidate["version"] == row["version"] - 1):
                        v1_text = candidate["text"] or ""
                        break
                if len(row["text"] or "") > len(v1_text):
                    l4_longer += 1
        l4_attempted = l4_fused

        total = len(final)
        report["layers"] = {
            "L1": {"role": "检出对象事实并写进描述",
                   "in_final": l1_facts,
                   "share": round(l1_facts / total, 3) if total else 0.0},
            "L2": {"role": "推断人物关系",
                   "attempted": l2_attempted, "succeeded": l2_ok,
                   "skipped": l2_skipped,
                   "in_final": l2_in_final,
                   "share": round(l2_in_final / total, 3) if total else 0.0,
                   "failure_details": l2_details},
            "L3": {"role": "补一段来龙去脉",
                   "in_final": l3_narrative,
                   "share": round(l3_narrative / total, 3) if total else 0.0},
            "L4": {"role": "把各层融合成一句完整描述",
                   "attempted": l4_attempted, "in_final": l4_fused,
                   "longer_than_v1": l4_longer,
                   "share": round(l4_fused / total, 3) if total else 0.0},
        }
        report["total_final_descriptions"] = total
        if total < MIN_SAMPLE:
            report["warnings"].append(
                "sample_small:%d/%d" % (total, MIN_SAMPLE))
    finally:
        store.close()
    return report


def render_text(report):
    if not report.get("available"):
        return "分层贡献：不可用（%s）" % (report.get("reason") or "unknown",)
    lines = ["分层贡献（%d 个事件 / %d 条最终描述）"
             % (report["events"], report["total_final_descriptions"])]
    for name in ("L1", "L2", "L3", "L4"):
        item = report["layers"][name]
        lines.append("  %s  %-22s 进入最终描述 %d 条（占比 %.1f%%）"
                     % (name, item["role"], item["in_final"],
                        item["share"] * 100))
        if item.get("failure_details"):
            for detail, count in sorted(item["failure_details"].items(),
                                        key=lambda kv: -kv[1])[:3]:
                lines.append("      失败原因 %s ×%d" % (detail[:60], count))
    for warning in report.get("warnings") or ():
        lines.append("  注意：%s（样本不足，不给结论）" % (warning,))
    return "\n".join(lines)
