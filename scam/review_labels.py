"""人工复核判断的导出与计分。

方案 §P5 要求"人工复核 10 类场景的准确率与幻觉率"。可机检部分
（幻觉/伪造时间/空描述）已经由 `review_matrix` 完成，但它只输出
**待判清单**：没有地方记录人的判断，也没法据此算出比率。

这个模块补的就是这一半，并且守住三条：
- **未判不等于正确**：未判数量必须显式报出，不能悄悄算进分母或分子；
- **只认固定词表**：乱写的判断值直接拒绝，避免"看起来判过了"；
- **比率只在已判条目上算**：分母永远是已判数，不是总数。

它不判断描述对不对——那是人的事。
"""

from __future__ import annotations

import csv
import io

#: 允许的人工判断值。unknown 表示"判不了"，与"判错"必须分开。
VERDICTS = ("correct", "incorrect", "hallucination", "unknown")

#: 导出表头。前几列供人看，最后两列供人填。
COLUMNS = ("description_id", "event_id", "observed_classes", "text",
           "verdict", "note")

#: 判断值的中文说明，写进导出表便于填写者理解。
VERDICT_HINT = {
    "correct": "描述与画面相符",
    "incorrect": "描述与画面不符（漏述/错述，但非编造）",
    "hallucination": "编造了画面中没有的对象或事件",
    "unknown": "无法判断（画面不可辨/证据不足）",
}


def export_template(pending, *, handle=io.StringIO(), auto_issues=None):
    """把待判清单导出为可填 CSV；已有判断值原样保留。

    auto_issues：机检结论（可选）。写进 note 列并加 `[机检]` 前缀，
    **绝不写进 verdict** —— 人只需确认或改判，但判断仍然是人给出的。
    """
    hints = {}
    for row in (auto_issues or ()):
        key = row.get("description_id")
        if key:
            hints[key] = row.get("issues") or ()
    writer = csv.writer(handle)
    writer.writerow(COLUMNS)
    for item in pending or ():
        note = item.get("note") or ""
        found = hints.get(item.get("description_id")) or ()
        if found:
            hint = "[机检] " + "、".join(str(x) for x in found)
            note = (note + " " + hint).strip()
        writer.writerow([
            item.get("description_id") or "",
            item.get("event_id") or "",
            "、".join(item.get("observed_classes") or ()),
            (item.get("text") or "").replace("\n", " "),
            item.get("verdict") or "",
            note,
        ])
    return handle


def load_labels(text_or_handle):
    """读回填好的 CSV；返回 (items, problems)。未知判断值记为问题。"""
    if hasattr(text_or_handle, "read"):
        raw = text_or_handle.read()
    else:
        raw = text_or_handle
    problems = []
    items = []
    reader = csv.DictReader(io.StringIO(raw))
    missing = [name for name in ("description_id", "verdict")
               if name not in (reader.fieldnames or ())]
    if missing:
        return [], ["missing_columns:" + ",".join(missing)]
    for index, row in enumerate(reader, start=2):
        verdict = (row.get("verdict") or "").strip().lower()
        if verdict and verdict not in VERDICTS:
            problems.append("row%d:unknown_verdict:%s" % (index, verdict))
            continue
        items.append({
            "description_id": (row.get("description_id") or "").strip(),
            "verdict": verdict or None,
            "note": (row.get("note") or "").strip(),
        })
    return items, problems


def score(items):
    """按已判条目计算准确率与幻觉率；未判单独计数。"""
    total = len(items)
    counted = [item for item in items if item.get("verdict")]
    judged = len(counted)
    correct = sum(1 for item in counted if item["verdict"] == "correct")
    hallucination = sum(1 for item in counted
                        if item["verdict"] == "hallucination")
    unknown = sum(1 for item in counted if item["verdict"] == "unknown")
    incorrect = sum(1 for item in counted if item["verdict"] == "incorrect")

    decidable = judged - unknown

    def rate(numerator):
        # 分母是**可判定**数（已判且不是"判不了"）：
        # 把"判不了"算进分母会把准确率稀释成一个没有含义的数。
        # 一条可判定的都没有时不给比率，而不是给 0——0 会被读成"零错误"。
        return round(numerator / decidable, 4) if decidable else None

    return {
        "schema": "scam.review-labels/v1",
        "total": total,
        "judged": judged,
        "unjudged": total - judged,
        # 可判定 = 已判且不是"判不了"；准确率与幻觉率只在可判定条目上算。
        "decidable": decidable,
        "correct": correct,
        "incorrect": incorrect,
        "hallucination": hallucination,
        "unknown": unknown,
        "accuracy": rate(correct),
        "hallucination_rate": rate(hallucination),
        # 人为未完成时明确标注，避免被当成验收结论。
        "human_review": ("done" if total and judged == total else "partial"),
        "problems": [],
    }
