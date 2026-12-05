"""quality_metrics.py —— 语义质量的可重复测量。

背景：语义层一直在加（描述、叙事、策略、经验），但"输出对不对"始终靠人工抽样，
没有可重复的指标。这个模块把它变成工程项：

- 机械信号：从模型原始输出里可稳定计算的指标（结构完整度、不确定性标注、
  重复退化、具体数量断言、危险词出现）。这些只能叫"信号"，不是准确率。
- 人工判定：读取已判样本的风险类别计数，并如实报出覆盖率（已判 / 总数）。
- 准确率：未完成人工作判时一律 null 并写明原因，绝不用机检通过率冒充。

设计约束（来自本项目反复踩到的坑）：

1. 不制造数字：算不出来的写 None + reason，不填 0、不填"看起来合理"的值。
2. 可重复：同一输入必须得到同一输出；不依赖时间、随机、网络。
3. 分类与评估集 taxonomy 对齐。
"""

from __future__ import annotations

import json
import os
import re

ENTITY = "scam.quality-metrics/v1"

#: 与评估集 taxonomy 一致的四类质量风险。
TAXONOMY = ("scene_misidentification", "number_time_fabrication",
            "overconfidence", "danger_underreporting")

#: 旧格式（观察到/模型推断）与策略格式（描述/人/关系/关注…）的分段标记。
_SECTION_PATTERNS = {
    "observation": re.compile(r"观察到[（(]?画面可直接确认[）)]?[:：]"),
    "inference": re.compile(r"模型推断[（(]?[^）)]*[）)]?[:：]"),
    "description": re.compile(r"^\s*描述\s*[:：]", re.M),
    "people": re.compile(r"^\s*人\s*[:：]", re.M),
    "relations": re.compile(r"^\s*关系\s*[:：]", re.M),
    "attend": re.compile(r"^\s*关注\s*[:：]", re.M),
    "level": re.compile(r"^\s*等级\s*[:：]", re.M),
    "category": re.compile(r"^\s*类别\s*[:：]", re.M),
    "basis": re.compile(r"^\s*依据\s*[:：]", re.M),
    "unknown": re.compile(r"^\s*不确定\s*[:：]", re.M),
}

#: 推断段里应出现的克制用语（出现即说明模型在自我限定）。
_HEDGE_WORDS = ("可能", "疑似", "似乎", "需确认", "不确定", "无法判断",
                "无法确认", "看不清", "推测", "或许", "也许")

#: 危险词：只能证明"提到过"，不能证明"没漏报"。
_DANGER_WORDS = ("倒地", "躺倒", "打斗", "殴打", "推搡", "血", "武器", "刀",
                 "火", "烟", "翻越", "闯入", "撬")

#: 数量/时间类断言（number_time_fabrication 的风险信号）。
_NUMBER_TOKENS = re.compile(
    r"\d+\s*(?:人|个|辆|次|分钟|秒|小时|岁|层|米)"
    r"|\d{1,2}\s*[:：]\s*\d{2}"
    r"|凌晨|清晨|上午|中午|下午|傍晚|夜晚|半夜")


def _split_lines(text):
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def _sections(text):
    """返回出现的段名列表（旧格式与新格式都认）。"""
    text = str(text or "")
    return [name for name, pattern in _SECTION_PATTERNS.items()
            if pattern.search(text)]


#: 分句符：模型输出经常是一整行用分号隔开，只按换行分句会永远得到"1 行"。
_CLAUSE_SPLIT = re.compile(r"[\n；;。]")


def _clauses(text):
    parts = [part.strip() for part in _CLAUSE_SPLIT.split(str(text or ""))]
    return [part for part in parts if len(part) >= 4]


def _repetition_ratio(text):
    """最长重复分句占比：退化输出（同一句反复）会被这个指标抓到。

    不足两个分句时返回 None —— 单个分句除以自身恒为 1，那是假指标。
    """
    clauses = _clauses(text)
    if len(clauses) < 2:
        return None
    counts = {}
    for clause in clauses:
        key = clause[:60]
        counts[key] = counts.get(key, 0) + 1
    return round(max(counts.values()) / len(clauses), 3)


def analyse_text(text):
    """对一段模型输出计算机械信号。返回字典；算不出的项为 None。"""
    text = str(text or "")
    sections = _sections(text)
    hedges = [word for word in _HEDGE_WORDS if word in text]
    danger = [word for word in _DANGER_WORDS if word in text]
    numbers = _NUMBER_TOKENS.findall(text)
    has_inference = "inference" in sections
    hedge_in_inference = None
    if has_inference:
        match = _SECTION_PATTERNS["inference"].search(text)
        if match:
            # 只看冒号后的**正文**：段标题括号是模板套话（低/存在/高不确定性），
            # 全部样本都有，算进去会让这个指标恒等于 1.0，等于没测。
            tail = text[match.end():]
            hedge_in_inference = any(word in tail for word in _HEDGE_WORDS)
    return {
        "sections": sections,
        "section_count": len(sections),
        "has_observation": "observation" in sections,
        "has_inference": has_inference,
        "hedge_words": hedges,
        "hedge_in_inference": hedge_in_inference,
        "danger_words": danger,
        "number_claims": len(numbers),
        "repetition_ratio": _repetition_ratio(text),
        "length": len(text),
        "format": _output_format(sections),
        "self_rated_level": _self_rated_level(text),
        "structure_ok": _structure_ok(sections),
        "uncertainty_stated": _uncertainty_stated(text, sections,
                                                  hedge_in_inference),
        "mentions_uncertainty": any(w in text for w in ("不确定", "无法", "看不清")),
    }


#: 旧格式段标题里的自评等级（模型自己声明的把握程度）。
_SELF_RATED = (("高不确定性", "high"), ("低不确定性", "low"),
               ("存在不确定性", "medium"))


def _self_rated_level(text):
    """抽取旧格式段标题里的自评确定性等级；没有标注返回 None。

    这是与“正文是否克制”不同的信号：标题说“高不确定性”但正文下断言，
    本身就是一种过度自信。
    """
    match = _SECTION_PATTERNS["inference"].search(str(text or ""))
    if not match:
        return None
    header = str(text)[match.start():match.end()]
    for label, level in _SELF_RATED:
        if label in header:
            return level
    return None


def _output_format(sections):
    """判别输出格式：策略格式（描述/关注/等级/依据）或旧格式（观察到/模型推断）。

    两种格式必须分开度量：混在一起算，其中一种会永远显示未测。
    """
    required_policy = ("description", "attend", "level", "basis")
    if all(name in sections for name in required_policy):
        return "policy"
    if "observation" in sections and "inference" in sections:
        return "legacy"
    return "unknown"


def _structure_ok(sections):
    """结构是否达到该格式的最低要求（缺字段就是没达标，不按“字段数”糊弄）。"""
    return _output_format(sections) != "unknown"


def _uncertainty_stated(text, sections, hedge_in_inference):
    """不确定性是否**明确写出**。

    策略格式看“不确定”段有没有实质内容；旧格式看推断段是否带克制用语。
    两者都不是就返回 None（无法判断），不返回 False（不能把判不出当否定）。
    """
    output_format = _output_format(sections)
    if output_format == "policy":
        match = _SECTION_PATTERNS["unknown"].search(text)
        if not match:
            return None
        rest = text[match.end():].strip().splitlines()
        first = rest[0].strip() if rest else ""
        return first not in ("", "无", "没有", "none")
    if output_format == "legacy":
        return hedge_in_inference
    return None


def _aggregate(values):
    """均值：空集合返回 None，不用 0 冒充。"""
    items = [v for v in values if v is not None]
    if not items:
        return None
    return round(sum(items) / len(items), 3)


def build_report(data, *, source=None):
    """由评估集内容生成质量报告。data: 评估集 JSON（含 samples）。"""
    samples = list((data or {}).get("samples") or [])
    report = {
        "schema": ENTITY,
        "source": source,
        "eval_version": (data or {}).get("version"),
        "total": len(samples),
        "mechanical": {},
        "human": {},
        "accuracy": {},
        "problems": [],
    }
    if not samples:
        report["problems"].append("no_samples")
        # 空集也要给出准确率字段：缺字段会让调用方误以为“没有这个东西”，
        # 而实际含义是“无法测量”。
        report["accuracy"] = {"value": None, "reason": "no_samples",
                              "detail": "评估集为空，无法计算任何指标。"}
        return report

    analyses = [analyse_text(item.get("model_raw")) for item in samples]
    hedged = [a["hedge_in_inference"] for a in analyses
              if a["hedge_in_inference"] is not None]
    format_counts = {}
    for analysis in analyses:
        key = analysis.get("format") or "unknown"
        format_counts[key] = format_counts.get(key, 0) + 1
    stated = [a["uncertainty_stated"] for a in analyses
              if a["uncertainty_stated"] is not None]
    levels = {}
    for analysis in analyses:
        level = analysis.get("self_rated_level")
        if level:
            levels[level] = levels.get(level, 0) + 1
    report["mechanical"] = {
        "format_counts": format_counts,
        "self_rated_level_counts": levels,
        "structure_ok_ratio": round(
            sum(1 for a in analyses if a["structure_ok"]) / len(analyses), 3),
        "uncertainty_stated_ratio": (
            round(sum(1 for v in stated if v) / len(stated), 3)
            if stated else None),
        "structure_complete_ratio": round(
            sum(1 for a in analyses if a["section_count"] >= 2) / len(analyses), 3),
        "has_inference_ratio": round(
            sum(1 for a in analyses if a["has_inference"]) / len(analyses), 3),
        "hedged_inference_ratio": (round(sum(1 for v in hedged if v) / len(hedged), 3)
                                  if hedged else None),
        "average_repetition_ratio": _aggregate(
            [a["repetition_ratio"] for a in analyses]),
        "average_number_claims": _aggregate(
            [a["number_claims"] for a in analyses]),
        "danger_mention_ratio": round(
            sum(1 for a in analyses if a["danger_words"]) / len(analyses), 3),
        "average_length": _aggregate([a["length"] for a in analyses]),
        "note": "机检信号只反映输出形态，不是准确率；危险词缺失不能证明漏报。",
    }

    judged = [item for item in samples if item.get("human")]
    counts = {name: 0 for name in TAXONOMY}
    for item in judged:
        for category in (item["human"].get("categories") or ()):
            if category in counts:
                counts[category] += 1
            else:
                report["problems"].append("unknown_category:" + str(category))
    report["human"] = {
        "judged": len(judged),
        "unjudged": len(samples) - len(judged),
        "coverage": round(len(judged) / len(samples), 3),
        "risk_category_counts": counts,
        "risk_total": sum(counts.values()),
        "reviewer_note": (data or {}).get("status_note"),
    }

    if len(judged) == 0:
        reason = "no_human_labels"
    elif len(judged) < 30:
        reason = "insufficient_labels:%d/%d" % (len(judged), len(samples))
    else:
        reason = "requires_reviewer_consensus"
    report["accuracy"] = {
        "value": None,
        "reason": reason,
        "detail": ("本报告只统计风险样本的类别分布与机检信号；"
                   "在人工判定覆盖不足或缺少多评审员一致性前，不给出准确率。"),
    }
    return report


def load_eval_set(path):
    """读取评估集；解析失败抛 ValueError（不静默返回空集）。"""
    if not path or not os.path.isfile(str(path)):
        raise ValueError("评估集不存在：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or "samples" not in data:
        raise ValueError("评估集格式不符：缺少 samples")
    return data


def collect_from_db(db_path, *, limit=50):
    """从事件库抽取样本，产出与评估集同构的条目（human 留空待判）。"""
    from .event_store import EventStore

    if not db_path or not os.path.isfile(str(db_path)):
        raise ValueError("事件库不存在：%s" % (db_path,))
    samples = []
    store = EventStore(str(db_path))
    try:
        rows = store.conn.execute(
            "SELECT d.description_id AS id, d.text AS text, d.payload AS payload,"
            " d.uncertainty AS uncertainty,"
            " (SELECT v.sha256 FROM event_evidence l"
            "   JOIN evidence v ON v.evidence_id=l.evidence_id"
            "   WHERE l.event_id=d.event_id AND v.kind='frame'"
            "   ORDER BY l.created_at DESC LIMIT 1) AS sha"
            " FROM description_versions d ORDER BY d.t_created DESC LIMIT ?",
            (max(1, int(limit)),)).fetchall()
    finally:
        store.close()
    for row in rows:
        level = None
        try:
            payload = json.loads(row["payload"] or "{}")
            level = (payload.get("attention") or {}).get("level")
        except ValueError:
            payload = {}
        samples.append({
            "id": row["id"],
            "evidence_sha256": row["sha"],
            "model_uncertainty": level or row["uncertainty"],
            "model_raw": row["text"],
            "human": None,
        })
    return {"version": 1,
            "status_note": "由事件库抽取，尚未人工判定：只能算样本，不称准确率。",
            "taxonomy": list(TAXONOMY),
            "reviewed_count": 0,
            "unjudged_count": len(samples),
            "category_counts_reviewed": {name: 0 for name in TAXONOMY},
            "samples": samples}


def render_text(report):
    """人读报告。没有的数写"未测"，不用 0 冒充。"""
    lines = ["语义质量报告 %s" % report.get("schema")]
    source = report.get("source")
    if source:
        lines.append("  来源            %s" % source)
    lines.append("  样本总数        %s" % report.get("total"))
    mechanical = report.get("mechanical") or {}
    lines.append("")
    lines.append("机检信号（不是准确率）")
    formats = mechanical.get("format_counts") or {}
    if formats:
        lines.append("  %-18s %s" % (
            "输出格式分布",
            "、".join("%s=%s" % (k, v) for k, v in sorted(formats.items()))))
    levels = mechanical.get("self_rated_level_counts") or {}
    if levels:
        lines.append("  %-18s %s" % (
            "自评确定性", "、".join("%s=%s" % (k, v) for k, v in sorted(levels.items()))))
    for key, label in (("structure_ok_ratio", "结构达标率"),
                       ("uncertainty_stated_ratio", "明确写出不确定"),
                       ("structure_complete_ratio", "结构完整率"),
                       ("has_inference_ratio", "含推断段比例"),
                       ("hedged_inference_ratio", "推断段带克制用语"),
                       ("average_repetition_ratio", "平均重复占比"),
                       ("average_number_claims", "平均数量断言"),
                       ("danger_mention_ratio", "提到危险词比例"),
                       ("average_length", "平均长度")):
        value = mechanical.get(key)
        lines.append("  %-18s %s" % (label, "未测" if value is None else value))
    human = report.get("human") or {}
    lines.append("")
    lines.append("人工判定覆盖")
    lines.append("  已判 / 总数     %s / %s（覆盖率 %s）"
                 % (human.get("judged"), report.get("total"),
                    human.get("coverage")))
    counts = human.get("risk_category_counts") or {}
    for name in TAXONOMY:
        lines.append("  %-24s %s" % (name, counts.get(name, 0)))
    accuracy = report.get("accuracy") or {}
    lines.append("")
    lines.append("准确率          未测（%s）" % accuracy.get("reason"))
    problems = report.get("problems") or []
    if problems:
        lines.append("")
        lines.append("问题            %s" % ", ".join(problems))
    return "\n".join(lines)
