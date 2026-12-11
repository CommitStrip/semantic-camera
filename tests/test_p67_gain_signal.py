# -*- coding: utf-8 -*-
"""第 67 轮残留收尾：**结构化解析失败时，收益信号也要能测**。

本文件回答一个问题：上一轮成本线把 quality_gain_events 记成 0，但两组
structured_problem_descriptions 都是 6/6（结构化解析**全部失败**）。
那么那个 0 到底说明什么？

它**不能**说明"质量相当"——它只说明**质量信号缺失**：结构化字段（人数/
关系/等级）一条都没解析出来，于是"质量有没有变化"这个问题在上一轮其实
没有被测量，而不是被测出"没有变化"。

所以本文件换一套**不依赖结构化解析**的信号，重新问一次能不能测。

真实 / 桩的边界（必须如实区分，不许拿桩冒充质量证据）：

  * **本文件不使用任何桩 provider，也不重新跑真实模型。**
    它只**读取已落盘的真实生产库**——那是真实 InternVL3_5-1B-Instruct
    （本机 HF 缓存快照，离线）+ 真实监控录像
    work/bench-material/Burglary033-1080p.mp4（1920x1080，1259 帧 @1fps）
    经生产入口 scam.nvr_runtime.analyze_file 跑出来的
    description_versions 与 events。不重新推理是因为 CPU 单次推理
    10–90 秒、全片一次 3–4 分钟，而证据已经在库里。
  * 因此本文件的证据等级是"**真实模型 + 真实录像的落盘记录复用**"，
    与新跑一次的区别只有"什么时候算的"，不涉及任何合成回放。

为什么只用只读连接：
  work/p66-cost-*.sqlite3 是**已交付的验收证据**。用 EventStore 打开会走
  init_schema（可能迁移、可能建表），那等于改动证据本身。这里只用
  sqlite3 + PRAGMA query_only，不建表、不迁移、不写入。

产物：work/p67-gain-record.json（**只有显式设置
SCAM_P70_ALLOW_RECORD_WRITE=1 时才写它**；默认落到系统临时目录——受保护记录
不许因为"跑了一次测试"就被重写）。

直接联跑（不加载模型，秒级）：

    python tests/test_p67_gain_signal.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scam.understanding_worker import UnderstandingWorker  # noqa: E402

REPO = _REPO_ROOT

#: 三份已落盘的生产库。A/A2 是同一配置的两次运行（用于噪声带），B 启用增强链。
SOURCE_DBS = {
    "A": os.path.join("work", "p66-cost-a.sqlite3"),
    "A2": os.path.join("work", "p66-cost-a2.sqlite3"),
    "B": os.path.join("work", "p66-cost-b.sqlite3"),
}

#: A/A2 为一组（增强链关闭），B 为一组（L2+L3+L4 全开）。
GROUP_OF = {"A": "off", "A2": "off", "B": "on"}

OUTPUT = os.path.join("work", "p67-gain-record.json")

#: 已接受证据的落盘守卫（第 70 轮）：work/p67-gain-record.json 是已接受项的
#: 证据。跑一次测试就把它重写，等于回改已接受项。所以默认**不写**它：
#: 只有显式设置 SCAM_P70_ALLOW_RECORD_WRITE=1 才落到受保护路径。
ALLOW_RECORD_WRITE_ENV = "SCAM_P70_ALLOW_RECORD_WRITE"


def _record_write_allowed():
    """是否显式开闸允许覆盖受保护记录。"""
    return os.environ.get(ALLOW_RECORD_WRITE_ENV) == "1"


#: 默认落盘目录（进程内复用，避免每次调用都新建临时目录）。
_DEFAULT_TARGET_DIR = {}


def record_target(default_path=None):
    """默认落盘目标：不开闸时落到系统临时目录，绝不碰受保护的 work 文件。"""
    if _record_write_allowed():
        return os.path.abspath(str(default_path
                                   or os.path.join(REPO, OUTPUT)))
    directory = _DEFAULT_TARGET_DIR.get("path")
    if not directory or not os.path.isdir(directory):
        directory = tempfile.mkdtemp(prefix="scam-p70-p67-")
        _DEFAULT_TARGET_DIR["path"] = directory
    return os.path.join(directory, "p67-gain-record.json")


def write_record(record, path):
    """把记录写到 path 并读回（落盘逻辑本身仍被用例覆盖，只是目标可换）。"""
    path = os.path.abspath(str(path))
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)

#: 含糊/不确定标记：模型自己承认"没看清/不确定"的措辞。
HEDGE_BODY_MARKERS = ("看不清", "无法判断", "无法确认", "不确定")

#: 断言式动作归因（词表是**观察清单**，不是"命中即违规"的判决表）。
#: 这些词出现表示模型用断言代替了"看不清/可能"，是本线的质量信号之一。
ASSERTIVE_ATTRIBUTION_TERMS = (
    "拿走了", "偷走", "偷了", "盗窃", "闯入", "撬开", "撬门", "翻越",
    "破坏了", "正在搬走", "已经离开", "得手",
)

#: 「不确定：」字段的取值剥标点后，这些值表示"没有不确定"。
NEGATED_UNCERTAINTY = ("无", "没有", "否", "暂无")

#: 文本退化检测：同一片段重复到这个长度 × 次数，就算一次退化。
REPEAT_MIN_LEN = 8
REPEAT_MIN_COUNT = 3
REPEAT_SCAN_CAP = 60

#: 更早 4 对独立 A/B 的墙钟差（秒）。**符号不稳定**——这条必须落盘，
#: 不能只在对话里说：正负号来回跳说明该指标在当时的样本量下没有稳定方向。
PRIOR_AB_WALL_DELTAS_S = (60.6, -62.4, 12.9, 38.6)

#: 保守措辞强制项：结论里必须出现这句，禁止写成"证明 L2 无收益"。
CONSERVATIVE_REQUIRED = "未观察到可核对的质量增益"

#: 严禁出现在结论里的措辞（把"没测到"说成"已证明没有"）。
FORBIDDEN_PHRASES = (
    "证明 L2 无收益",
    "证明了 L2 无收益",
    "已证明 L2 没有收益",
    "证明增强链无收益",
    "L2 无收益已被证明",
    "proves L2 has no benefit",
)

#: 结构化字段名——本文件的信号**不许**读取它们，否则等于又回到失败的那条路。
STRUCTURED_KEYS = ("structured", "structured_problems")

_DESCRIPTION_QUERY = (
    "SELECT event_id, version, source, text, payload"
    " FROM description_versions ORDER BY event_id, version")
_EVENT_QUERY = "SELECT event_id, observation_count, state FROM events ORDER BY t_start"
_RUN_QUERY = "SELECT run_id, mode, state, frames FROM runs"


# ---------------------------------------------------------------------------
# 只读装载（不迁移、不写入生产证据库）
# ---------------------------------------------------------------------------
def _absent_sources():
    """缺失的生产库（用于 skip，而不是 fail：库不在就不该伪造证据）。"""
    return [name for name, path in SOURCE_DBS.items()
            if not os.path.isfile(os.path.join(REPO, path))]


def _connect_readonly(path):
    """只读打开生产库：query_only 保证本文件不可能改到证据。"""
    absolute = os.path.join(REPO, path)
    conn = sqlite3.connect(absolute)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _file_digest(path):
    """库文件的大小与 sha256：让记录里的数字可以对着具体文件核对。"""
    absolute = os.path.join(REPO, path)
    digest = hashlib.sha256()
    with open(absolute, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return {"size_bytes": os.path.getsize(absolute),
            "sha256": digest.hexdigest()}


def _load_group(path):
    """读一份生产库：事件、描述原文、以及每条描述的非结构化信号来源字段。"""
    conn = _connect_readonly(path)
    try:
        run = conn.execute(_RUN_QUERY).fetchall()
        events = [dict(row) for row in conn.execute(_EVENT_QUERY)]
        rows = [dict(row) for row in conn.execute(_DESCRIPTION_QUERY)]
    finally:
        conn.close()
    descriptions = [
        {"event_id": row["event_id"],
         "version": row["version"],
         "source": row["source"],
         "text": row["text"],
         "payload": json.loads(row["payload"]) if row["payload"] else {}}
        for row in rows]
    return {
        "run": [dict(row) for row in run],
        "events": events,
        "descriptions": descriptions,
        "structured_census": _structured_census(descriptions),
    }


def _structured_census(descriptions):
    """结构化解析结果的**计数**（只统计，不把字段带进逐描述信号）。

    这是本文件唯一触碰 structured / structured_problems 的地方：
    它只用来**证明解析确实全失败**（从而说明老口径为何失效），
    绝不参与任何质量信号的计算。分开放在这里，是为了让
    test_signals_never_read_the_failed_structured_fields 能检出来。
    """
    parsed = 0
    failed = 0
    failed_l3_raw = 0
    problem_kinds = {}
    for entry in descriptions:
        payload = _payload_of(entry)
        layers = payload.get("layers")
        is_raw = isinstance(layers, dict) and "l3_calls" in layers
        if isinstance(payload.get("structured"), dict):
            parsed += 1
        problems = payload.get("structured_problems")
        if problems:
            failed += 1
            if is_raw:
                failed_l3_raw += 1
            for problem in problems:
                label = str(problem).split(":", 1)[0] or "unknown"
                problem_kinds[label] = problem_kinds.get(label, 0) + 1
    return {"descriptions": len(descriptions),
            "structured_parsed": parsed,
            "structured_problem_descriptions": failed,
            "structured_problem_descriptions_l3_raw": failed_l3_raw,
            "problem_kinds": problem_kinds}


def _structured_census_l3_raw(records):
    """L3 原始输出里有多少条结构化解析失败（与发布版本分开，避免混算）。"""
    return sum(1 for record in records
               if record["layer_kind"] == "l3_raw"
               and record["structured_problem"] is True)


# ---------------------------------------------------------------------------
# 不依赖结构化解析的信号提取
# ---------------------------------------------------------------------------
def _payload_of(entry):
    payload = entry.get("payload")
    return payload if isinstance(payload, dict) else {}


def _layers_of(entry):
    layers = _payload_of(entry).get("layers")
    return layers if isinstance(layers, dict) else {}


def _is_raw_l3(entry):
    """这一段是 L3 **模型原始输出**（含 l3_calls 计数字段）。

    发布版本（L4 融合/兜底文本）同样落一张 description_versions，但它不是
    模型的直接输出，拿来比"模型说得准不准"会把模板与兜底算成模型能力。
    """
    return "l3_calls" in _layers_of(entry)


def _description_body(text):
    """取「描述：」这一行的正文；没有该字段就退回全文。"""
    match = re.search(r"描述[:：]([^\n]*)", text or "")
    return match.group(1) if match else (text or "")


def _uncertainty_value(text):
    """取「不确定：」字段的取值（到行尾）；没有该字段返回 None。"""
    match = re.search(r"不确定[:：]([^\n]*)", text or "")
    return match.group(1).strip() if match else None


def _is_hedged(text):
    """这条描述有没有**自己承认不确定**。

    两路都要算（任一路成立即为真）：
      1. 「不确定：」字段的取值不是"无/没有/否"——注意必须先剥尾部标点，
         「不确定：无。」带句号仍然是"没有不确定"；
      2. 描述正文里出现看不清/无法判断/无法确认。
    这是措辞层面的信号：它只说明"说得谨慎"，不证明"说得更准"。
    """
    value = _uncertainty_value(text)
    if value is not None:
        stripped = value.strip().strip("。.，,；;！!？? ")
        if stripped and stripped not in NEGATED_UNCERTAINTY:
            return True
    body = _description_body(text)
    return any(marker in body for marker in HEDGE_BODY_MARKERS)


#: L2 关系初判是按固定模板追加到描述末尾的**机器生成**片段。
#: 它里面的重复（如 ["person 多次出现）不是模型复读，必须先剥掉，
#: 否则会把"关系条目多"误记成"模型退化"。
APPENDED_BLOCK_MARKERS = ("关系初判",)


def _model_authored_text(text):
    """剥掉机器追加的模板片段，只留模型自己写的那部分。"""
    authored = text or ""
    for marker in APPENDED_BLOCK_MARKERS:
        index = authored.find(marker)
        if index >= 0:
            authored = authored[:index]
    return authored


def _longest_repeat(text):
    """最长重复片段（长度 ≥ REPEAT_MIN_LEN 且出现 ≥ REPEAT_MIN_COUNT 次）。

    这是**质量缺陷**信号而不是信息量信号：模型掉进复读时文本会变长，
    但可读性与可用信息反而下降。返回 (片段长度, 次数, 片段)。

    只在**模型自己写的那部分**上扫：L2 关系初判是机器按模板追加的，
    它的重复说明关系条目多，不说明模型退化。
    """
    authored = _model_authored_text(text)
    if not authored:
        return (0, 0, "")
    upper = min(len(authored), REPEAT_SCAN_CAP)
    for length in range(upper, REPEAT_MIN_LEN - 1, -1):
        counts = {}
        for index in range(0, len(authored) - length + 1):
            gram = authored[index:index + length]
            counts[gram] = counts.get(gram, 0) + 1
        if not counts:
            continue
        gram, count = max(counts.items(), key=lambda item: item[1])
        if count >= REPEAT_MIN_COUNT:
            return (length, count, gram)
    return (0, 0, "")


def _match_status_census(payload):
    """source_frames 的 match_status 分布（可追溯性口径）。"""
    census = {}
    for entry in payload.get("source_frames") or ():
        status = entry.get("match_status") or "unknown"
        census[status] = census.get(status, 0) + 1
    return census


def _signals(entry):
    """一条描述的**非结构化**信号集合。

    显式约定：这里**不读** payload['structured'] / ['structured_problems']。
    那两处在本次三份库里都是"解析失败"，读了就等于又回到失败的老路。
    """
    payload = _payload_of(entry)
    layers = _layers_of(entry)
    text = entry.get("text") or ""
    body = _description_body(text)
    l2 = layers.get("l2") if isinstance(layers.get("l2"), dict) else {}
    source_frames = payload.get("source_frames") or ()
    selection = payload.get("selection") if isinstance(
        payload.get("selection"), dict) else {}
    repeat_len, repeat_count, repeat_gram = _longest_repeat(text)
    return {
        "event_id": entry["event_id"],
        "version": entry["version"],
        "source": entry["source"],
        "layer_kind": "l3_raw" if _is_raw_l3(entry) else "final_published",
        "stage": payload.get("stage"),
        # -- 分级 --------------------------------------------------------
        "kind_stored": payload.get("kind"),
        "kind_reclassified": UnderstandingWorker.classify_text(text),
        # -- 含糊 / 断言 --------------------------------------------------
        "hedged": _is_hedged(text),
        "hedge_body_markers": [marker for marker in HEDGE_BODY_MARKERS
                               if marker in body],
        "uncertainty_value": _uncertainty_value(text),
        "assertive_attribution_terms": [term
                                        for term in ASSERTIVE_ATTRIBUTION_TERMS
                                        if term in text],
        # -- 文本退化 ----------------------------------------------------
        "degenerate_repeat": {
            "length": repeat_len,
            "count": repeat_count,
            "gram": repeat_gram,
            "present": repeat_len >= REPEAT_MIN_LEN,
        },
        # -- 信息量（不等于质量） ----------------------------------------
        "text_len": len(text),
        "body_len": len(body),
        # -- 可追溯性 ----------------------------------------------------
        "match_status": _match_status_census(payload),
        "n_boxes_total": sum(int(frame.get("n_boxes") or 0)
                             for frame in source_frames),
        "frames_with_boxes": sum(1 for frame in source_frames
                                 if int(frame.get("n_boxes") or 0) > 0),
        "frames_with_facts": sum(1 for frame in source_frames
                                 if frame.get("facts")),
        "object_facts_total": len(payload.get("object_facts") or ()),
        "source_frames_total": len(source_frames),
        # -- 覆盖缺口 ----------------------------------------------------
        "gap_count": len(selection.get("gaps") or ()),
        "gap_kinds": [gap.get("kind") for gap in (selection.get("gaps") or ())
                      if isinstance(gap, dict)],
        # -- 分层痕迹 ----------------------------------------------------
        "l2_status": l2.get("status"),
        "l2_relations": len(l2.get("relations") or ()),
        "l3_gap_note_present": "l3_gap_note" in layers,
    }


def _extract_group(group_name, loaded):
    """一份库的逐描述信号 + 事件级汇总。"""
    records = [_signals(entry) for entry in loaded["descriptions"]]
    for record in records:
        # 缺口下是否承认不确定 —— 设计契约「缺口没传到理解侧时不得给确定结论」
        # 在**不看结构化字段**的情况下唯一可核对的落点。
        record["hedged_under_gap"] = bool(record["gap_count"]) and record["hedged"]
    return {
        "group": group_name,
        "enhancement": GROUP_OF[group_name],
        "events": len(loaded["events"]),
        "descriptions": len(records),
        "records": records,
    }


def _aggregate(records):
    """一组描述（只看 L3 原始输出）的汇总，供 A vs B 对照表使用。"""
    raw = [record for record in records if record["layer_kind"] == "l3_raw"]
    published = [record for record in records
                 if record["layer_kind"] == "final_published"]
    with_gap = [record for record in raw if record["gap_count"]]
    kind_stored = {}
    kind_reclassified = {}
    l2_status = {}
    match_status = {}
    for record in raw:
        kind_stored[record["kind_stored"]] = kind_stored.get(
            record["kind_stored"], 0) + 1
        kind_reclassified[record["kind_reclassified"]] = kind_reclassified.get(
            record["kind_reclassified"], 0) + 1
        status = record["l2_status"] or "absent"
        l2_status[status] = l2_status.get(status, 0) + 1
        for status_key, count in record["match_status"].items():
            match_status[status_key] = match_status.get(status_key, 0) + count
    lens = [record["text_len"] for record in raw]
    bodies = [record["body_len"] for record in raw]
    return {
        "events": None,  # 由调用方按库填
        "descriptions_total": len(records),
        "l3_raw_descriptions": len(raw),
        "final_published_descriptions": len(published),
        "kind_stored": kind_stored,
        "kind_reclassified": kind_reclassified,
        "hedged": sum(1 for record in raw if record["hedged"]),
        "hedged_under_gap": {
            "hedged": sum(1 for record in raw if record["hedged_under_gap"]),
            "with_gap": len(with_gap),
        },
        "assertive_attribution_hits": sum(
            1 for record in raw if record["assertive_attribution_terms"]),
        "degenerate_repeat_descriptions": sum(
            1 for record in raw if record["degenerate_repeat"]["present"]),
        "text_len_mean": round(sum(lens) / len(lens), 1) if lens else 0.0,
        "body_len_mean": (round(sum(bodies) / len(bodies), 1) if bodies else 0.0),
        "l2_status": l2_status,
        "l2_relations_total": sum(record["l2_relations"] for record in raw),
        "l3_gap_note_present": sum(
            1 for record in raw if record["l3_gap_note_present"]),
        "match_status": match_status,
        "n_boxes_total": sum(record["n_boxes_total"] for record in raw),
        "frames_with_facts": sum(record["frames_with_facts"] for record in raw),
        "object_facts_total": sum(record["object_facts_total"] for record in raw),
        "gap_descriptions": len(with_gap),
    }


def _by_event(groups):
    """逐事件 A / A2 / B 对照（事件 id 两边相同，同一次生产运行的切分）。"""
    table = {}
    for group_name, group in groups.items():
        for record in group["records"]:
            if record["layer_kind"] != "l3_raw":
                continue
            bucket = table.setdefault(record["event_id"], {})
            bucket.setdefault(group_name, []).append({
                "version": record["version"],
                "kind_stored": record["kind_stored"],
                "kind_reclassified": record["kind_reclassified"],
                "hedged": record["hedged"],
                "hedged_under_gap": record["hedged_under_gap"],
                "gap_count": record["gap_count"],
                "gap_kinds": record["gap_kinds"],
                "text_len": record["text_len"],
                "body_len": record["body_len"],
                "assertive_attribution_terms": record[
                    "assertive_attribution_terms"],
                "degenerate_repeat": record["degenerate_repeat"]["present"],
                "l2_status": record["l2_status"],
                "l2_relations": record["l2_relations"],
                "l3_gap_note_present": record["l3_gap_note_present"],
                "match_status": record["match_status"],
            })
    return [dict(event_id=event_id, groups=table[event_id])
            for event_id in sorted(table)]


# ---------------------------------------------------------------------------
# 记录组装
# ---------------------------------------------------------------------------
def build_record():
    """把三份生产库的替代信号、对照表、解读与保守结论组装成记录。"""
    groups = {}
    digests = {}
    structured = {}
    for group_name, path in SOURCE_DBS.items():
        loaded = _load_group(path)
        groups[group_name] = _extract_group(group_name, loaded)
        structured[group_name] = loaded["structured_census"]
        digests[group_name] = dict(
            path=path, run=loaded["run"],
            events=len(loaded["events"]),
            descriptions=len(loaded["descriptions"]),
            file=_file_digest(path))

    summary = {}
    for group_name, group in groups.items():
        aggregate = _aggregate(group["records"])
        aggregate["events"] = group["events"]
        aggregate["enhancement"] = group["enhancement"]
        summary[group_name] = aggregate

    off_mean = round((summary["A"]["text_len_mean"]
                      + summary["A2"]["text_len_mean"]) / 2.0, 1)
    return {
        "schema": "p67-gain-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": "real_model_real_video_landed_reuse",
        "evidence_kind": "reuse",
        "note": ("数据来自**真实模型 + 真实录像**经生产入口 analyze_file 落盘的"
                 "事件库（work/p66-cost-a/a2/b.sqlite3）；本文件不加载模型、"
                 "不重新推理、不使用任何桩 provider，也不修改这些库"
                 "（只读连接 + PRAGMA query_only）。"),
        "why_not_rerun": ("CPU 单次推理 10–90 秒、全片一次 3–4 分钟；"
                          "证据已在库中，重跑只增加算力与时间，不增加信息。"),
        "source_dbs": digests,
        "structured_parse_failure": {
            "meaning": ("两组的结构化解析都是 6/6 失败；所以上一轮的"
                        "quality_gain_events=0 是**信号缺失**，"
                        "不是'质量相当'的证据。"),
            "structured_problem_descriptions": {
                name: census["structured_problem_descriptions"]
                for name, census in structured.items()},
            "structured_problem_descriptions_l3_raw": {
                name: census["structured_problem_descriptions_l3_raw"]
                for name, census in structured.items()},
            "descriptions_total": {
                name: structured[name]["descriptions"] for name in groups},
            "structured_parsed": {
                name: census["structured_parsed"]
                for name, census in structured.items()},
            "problem_kinds": {
                name: census["problem_kinds"]
                for name, census in structured.items()},
            "why_b_counts_differ": (
                "B 有 12 条描述，其中 6 条是 L4 融合发布版本（不含结构化字段），"
                "所以'6 条解析失败'对 B 是 6/12 行、对 A 是 6/6 行；"
                "按 L3 原始输出口径两组都是 6/6。"),
            "structured_descriptions_note": (
                "库中 payload.structured 全为 null（解析失败），"
                "structured_problems 记录逐条失败原因；"
                "本文件的信号一律不读这两个字段，这里只统计失败条数。"),
        },
        "metric_definitions": {
            "hedged": ("「不确定：」字段取值不是 无/没有/否（先剥尾部标点），"
                       "或描述正文出现 看不清/无法判断/无法确认。"),
            "hedged_under_gap": "该条描述所在事件存在覆盖缺口，且该条承认不确定。",
            "assertive_attribution_terms": (
                "文本出现断言式动作归因词（" + "/".join(
                    ASSERTIVE_ATTRIBUTION_TERMS)
                + "）。词表是观察清单，不是违规判决表。"),
            "degenerate_repeat": (
                "同一片段长度 ≥%d 且出现 ≥%d 次：模型复读，文本变长但可用"
                "信息下降。" % (REPEAT_MIN_LEN, REPEAT_MIN_COUNT)),
            "kind_stored": "库里落盘的 payload.kind（历史判级器产物）。",
            "kind_reclassified": (
                "用**当前** UnderstandingWorker.classify_text 对落库原文重判。"),
            "l3_raw": ("含 layers.l3_calls 的描述 = L3 模型直接输出；"
                       "其余为 L4 融合/兜底发布版本，不计入模型质量口径。"),
        },
        "alternative_quality_signals": [
            {"event_id": group_name, "group": group_name,
             "enhancement": group["enhancement"],
             "events": group["events"],
             "descriptions": group["descriptions"],
             "records": group["records"]}
            for group_name, group in groups.items()],
        "a_vs_b_table": {
            "groups": summary,
            "off_group_text_len_mean": off_mean,
            "by_event": _by_event(groups),
            "orders": {
                "A": "enhancement 关闭（L2 未运行）",
                "A2": "enhancement 关闭（同一配置的第二次运行，噪声带）",
                "B": "enhancement 开启（L2+L3+L4）",
            },
        },
        "signal_interpretation": _interpretation(summary),
        "prior_ab_sign_instability": {
            "deltas_wall_s": list(PRIOR_AB_WALL_DELTAS_S),
            "pairs": [{"pair": index + 1, "delta_wall_s": value,
                       "sign": "+" if value > 0 else "-"}
                      for index, value in enumerate(PRIOR_AB_WALL_DELTAS_S)],
            "sign_changes": sum(1 for index in range(
                1, len(PRIOR_AB_WALL_DELTAS_S))
                if (PRIOR_AB_WALL_DELTAS_S[index] > 0)
                != (PRIOR_AB_WALL_DELTAS_S[index - 1] > 0)),
            "interpretation": (
                "更早 4 对独立 A/B 的墙钟差符号来回跳（+ / − / + / +），"
                "说明在这个样本量下该指标没有稳定方向；"
                "任何单次 A/B 的墙钟差都不足以支撑'更快/更慢'的结论。"),
            "must_not_be_dropped": True,
        },
        "verdict": _verdict(summary),
        "limitations": [
            "每组只有一次生产运行（A 有 A2 作噪声带）；n=5 事件 / 6 条 L3 原始描述，"
            "任何比例差异都只有一个观测单位。",
            "两组不是随机化对照：A 先跑、B 后跑，机器负载与模型抖动无法完全排除。",
            "同一批库中 payload 全为 null 的结构化字段，说明上一轮的收益口径确实失效；"
            "本文件只是换信号，不是重跑质量实验。",
            "本文件的信号全部是**措辞层面**（承认不确定、复读、断言归因），"
            "没有人工真值标注说明画面里究竟发生了什么，"
            "因此'措辞更谨慎'不能等价于'理解更准确'。",
            "layers.l3_gap_note 在三份库中都不存在：这批库早于本轮新增的缺口提示改动，"
            "所以本记录**不提供**该接线是否生效的证据。",
        ],
    }


def _residual(group_summary):
    """有缺口但**没有**承认不确定的条数（分子/分母），即契约未落实的残留。"""
    with_gap = group_summary["hedged_under_gap"]["with_gap"]
    hedged = group_summary["hedged_under_gap"]["hedged"]
    return "%d/%d" % (with_gap - hedged, with_gap)


def _pair(summary, key):
    """把一个汇总字段按 A / A2 / B 排开（off 组取 A/A2，on 组取 B）。"""
    return {name: summary[name][key] for name in ("A", "A2", "B")}


def _mean_pair(summary, key):
    """同上，但补齐 A/A2 的均值，便于与 B 直接比长度。"""
    values = _pair(summary, key)
    values["off_mean"] = round((summary["A"][key] + summary["A2"][key]) / 2.0, 1)
    return values


def _interpretation(summary):
    """哪些信号能反映质量、哪些只是信息量、哪些不可用。

    这是本文件最容易被误读的部分，所以三类分开写死，
    不允许下游把"文本更长"当成"理解更好"。
    """
    return {
        "values_live_in": "a_vs_b_table.groups（A/A2=增强链关闭，B=开启）",
        "can_reflect_quality": [
            {"signal": "hedged / hedged_under_gap",
             "why": ("模型是否承认不确定；有覆盖缺口时仍下确定结论是本线"
                     "明确禁止的。看 a_vs_b_table.groups.*.hedged_under_gap")},
            {"signal": "assertive_attribution_terms",
             "why": ("用断言代替'看不清/可能'的越界归因次数。看 "
                     "a_vs_b_table.groups.*.assertive_attribution_hits")},
            {"signal": "degenerate_repeat",
             "why": ("模型复读属于文本退化，越长越差，不是越多越好。看 "
                     "a_vs_b_table.groups.*.degenerate_repeat_descriptions；"
                     "只扫模型自己写的部分，L2 关系初判模板已剥掉")},
            {"signal": "kind_reclassified",
             "why": ("用**当前**判级器重判后的分级，可与同一口径横向比。"
                     "不能改用 kind_stored 跨组比，见 classifier_version_confound")},
        ],
        "information_volume_only": [
            {"signal": "text_len_mean",
             "values": _mean_pair(summary, "text_len_mean"),
             "why": ("B 的长度增长已确认来自 L4 模板与 L2 关系摘录，"
                     "不代表模型说得更准；不得当质量证据")},
            {"signal": "body_len_mean",
             "values": _mean_pair(summary, "body_len_mean"),
             "why": ("只算「描述：」那一行正文。两组几乎相同（差 0.3 字），"
                     "说明长度增长不在正文——这是'更长不等于更好'的可核对依据")},
            {"signal": "l2_relations_total",
             "values": _pair(summary, "l2_relations_total"),
             "why": "L2 关系条数只说明送进提示词的信息更多"},
            {"signal": "n_boxes_total / frames_with_facts / object_facts_total",
             "values": _pair(summary, "n_boxes_total"),
             "why": "L1 检测与对象事实的数量，属输入侧信息量；两组完全相同"},
            {"signal": "match_status",
             "values": _pair(summary, "match_status"),
             "why": ("source_frames 的 confirmed/unmatched/unknown 分布；"
                     "本次两组完全相同，无可追溯性差异。"
                     "缺口条数 gap_descriptions 也是 4 / 4 / 4")},
            {"signal": "descriptions_total",
             "values": _pair(summary, "descriptions_total"),
             "why": "B 多出的 6 条是 L4 发布版本，属存储成本不是质量"},
        ],
        "unusable_for_quality": [
            {"signal": "layers.l3_gap_note",
             "why": ("三份库中均为 0：这批库早于本轮新增的缺口提示改动，"
                     "无法用作新接线证据")},
            {"signal": "structured / structured_problems",
             "why": "本次两组都是 6/6 解析失败，读它们等于回到失效口径"},
        ],
        "classifier_version_confound": (
            "A/A2 的落库 kind 由**旧判级器**产出（「不确定：无。」带句号、"
            "「关注：不确定」都被误判），用当前 classify_text 重判后 A/A2 "
            "的 6 条全部是 observation。因此'落库 kind 分布里 A 有 inference、"
            "B 没有'是判级器版本差异，不是质量差异；跨组的 kind 比较只能用"
            "kind_reclassified，且必须记住 A/A2 与 B 之间仍隔着这次判级器改动。"),
        "conclusion_guard": (
            "措辞层面能测到差异，不等于测到了质量增益；"
            "文本更长、关系更多都不构成绩效证据。"),
    }


def _verdict(summary):
    """保守结论：只允许说"测到了什么措辞差异"，不允许说"已证明没有收益"。"""
    off = summary["A"]
    on = summary["B"]
    hedge_off = off["hedged"]
    hedge_on = on["hedged"]
    raw_off = off["l3_raw_descriptions"]
    raw_on = on["l3_raw_descriptions"]
    return {
        "structured_parse_failure_blocks_old_metric": True,
        "alternative_signal_available": True,
        "alternative_signal_can_distinguish": "partially",
        "quality_gain_observed": False,
        "observed_direction": {
            "hedged": {"off": "%d/%d" % (hedge_off, raw_off),
                       "on": "%d/%d" % (hedge_on, raw_on)},
            "hedged_under_gap": {
                "off": "%d/%d" % (off["hedged_under_gap"]["hedged"],
                                  off["hedged_under_gap"]["with_gap"]),
                "on": "%d/%d" % (on["hedged_under_gap"]["hedged"],
                                 on["hedged_under_gap"]["with_gap"]),
            },
            "assertive_attribution_hits": {
                "off": off["assertive_attribution_hits"],
                "on": on["assertive_attribution_hits"],
            },
            "degenerate_repeat_descriptions": {
                "off": off["degenerate_repeat_descriptions"],
                "on": on["degenerate_repeat_descriptions"],
            },
            "note": ("方向上看，B 更常承认不确定（含糊标注更多），"
                     "同时出现 A 没有的复读退化；两者都不是'更准'的证据。"),
            "residual_definite_conclusions_under_gap": {
                "A": _residual(summary["A"]),
                "A2": _residual(summary["A2"]),
                "B": _residual(summary["B"]),
                "meaning": ("有覆盖缺口、却**没有**承认不确定的描述条数"
                            "（分子/分母）。这是设计契约「缺口没传到理解侧时"
                            "不得给确定结论」的直接落点：B 也不是全部合规，"
                            "只是比 A 少。"),
            },
            "description_body_length": {
                "A": summary["A"]["body_len_mean"],
                "A2": summary["A2"]["body_len_mean"],
                "B": summary["B"]["body_len_mean"],
                "meaning": ("只算「描述：」那一行的正文长度。两组几乎相同，"
                            "而全文长度差 40.6 字；说明长度增长**不在正文**，"
                            "而是来自外层模板与 L2 关系摘录——"
                            "这正是'更长不等于更好'的可核对依据。"),
            },
        },
        "statement": (
            "结构化解析失败时并非完全没有可核对信号：换用不依赖结构化字段的"
            "措辞信号后，仍能测到两组之间的差异。但这些差异只说明**措辞更谨慎**"
            "（以及 B 出现一处复读退化），本记录" + CONSERVATIVE_REQUIRED + "——"
            "没有人工真值标注，措辞变化不能等同于理解变准。"),
        "what_this_is_not": (
            "本记录**不是**「L2 没有收益」的证明，也**不得**被转述成"
            "「已经证明 L2 没有收益」。它只说明：老口径测不出，新口径测到了"
            "措辞差异，而措辞差异不足以支撑收益结论。"),
        "next_step_if_continued": (
            "要给收益定性，需要**人工真值标注**（同一批事件由人判定'画面里"
            "究竟发生了什么'），再与两组描述比对；继续加自动化代理指标只会"
            "重复本轮'能测到差异、测不出增益'的处境。"),
    }


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def record():
    """构建一次记录（只读库，秒级），供本模块所有用例共享。"""
    absent = _absent_sources()
    if absent:
        pytest.skip("缺少已落盘的生产库：%r" % (absent,))
    return build_record()


def test_record_written_and_structured(record, monkeypatch):
    """记录能落盘，且必需的段落齐全（结构完整，不评判数值对错）。

    落盘目标**默认是临时路径**（第 70 轮落盘守卫）：受保护的
    work/p67-gain-record.json 只有显式 SCAM_P70_ALLOW_RECORD_WRITE=1 才写。
    """
    monkeypatch.delenv(ALLOW_RECORD_WRITE_ENV, raising=False)
    path = record_target()
    assert not os.path.abspath(path).startswith(
        os.path.abspath(os.path.join(REPO, "work"))), (
            "默认落盘目标不许是受保护的 work 记录：%r" % (path,))
    write_record(record, path)
    assert os.path.isfile(path)
    with open(path, "r", encoding="utf-8") as handle:
        written = json.load(handle)

    for key in ("schema", "created_at", "evidence_class", "note",
                "source_dbs", "structured_parse_failure",
                "metric_definitions", "alternative_quality_signals",
                "a_vs_b_table", "signal_interpretation",
                "prior_ab_sign_instability", "verdict", "limitations"):
        assert key in written, "记录缺少段落：%r" % (key,)
    assert written["schema"] == "p67-gain-record/1"
    assert written["evidence_class"] == "real_model_real_video_landed_reuse"
    assert written["limitations"], "限制必须如实写，不能留空"

    # 逐事件：每份库的每个事件都在里面，且每条描述都带信号。
    groups = {entry["group"]: entry
              for entry in written["alternative_quality_signals"]}
    assert set(groups) == set(SOURCE_DBS)
    for group_name, entry in groups.items():
        assert entry["records"], "%s 组没有任何逐描述信号" % (group_name,)
        for record_entry in entry["records"]:
            for signal in ("kind_stored", "kind_reclassified", "hedged",
                           "assertive_attribution_terms", "degenerate_repeat",
                           "text_len", "match_status", "n_boxes_total",
                           "l2_status", "l2_relations",
                           "l3_gap_note_present"):
                assert signal in record_entry, (
                    "%s 的逐描述信号缺少 %r" % (group_name, signal))

    # 解读必须把"质量"与"只是信息量"分开写。
    interpretation = written["signal_interpretation"]
    assert interpretation["can_reflect_quality"]
    assert interpretation["information_volume_only"]
    assert interpretation["unusable_for_quality"]
    volume_signals = " ".join(item["signal"] for item
                              in interpretation["information_volume_only"])
    assert "text_len" in volume_signals, (
        "文本长度必须被明确归到'只是信息量'，否则会被当成质量证据")


def test_previous_ab_sign_instability_is_recorded(record):
    """更早 4 对 A/B 的墙钟差必须**落盘**（符号不稳定），不能只在对话里说。"""
    instability = record["prior_ab_sign_instability"]
    assert "deltas_wall_s" in instability
    deltas = instability["deltas_wall_s"]
    assert len(deltas) == 4, "必须正好记录 4 对独立 A/B 的墙钟差：%r" % (deltas,)
    assert deltas == list(PRIOR_AB_WALL_DELTAS_S)
    for expected in (60.6, -62.4, 12.9, 38.6):
        assert expected in deltas, "缺少历史差值 %r：%r" % (expected, deltas)
    # 符号确实不稳定（不是一路正/一路负），这是这条记录存在的理由。
    positives = [value for value in deltas if value > 0]
    negatives = [value for value in deltas if value < 0]
    assert positives and negatives, (
        "这 4 个差值必须正负混杂（符号不稳定）；实际=%r" % (deltas,))
    assert instability["sign_changes"] >= 1
    assert instability["must_not_be_dropped"] is True


def test_a_vs_b_table_comes_from_production_dbs(record):
    """对照表来自真实库：事件数、描述数与库里的**原始查询结果**逐一相等。"""
    table = record["a_vs_b_table"]
    assert set(table["groups"]) == set(SOURCE_DBS)

    for group_name, path in SOURCE_DBS.items():
        conn = _connect_readonly(path)
        try:
            event_count = conn.execute(
                "SELECT COUNT(*) FROM events").fetchone()[0]
            description_count = conn.execute(
                "SELECT COUNT(*) FROM description_versions").fetchone()[0]
            event_ids = {row[0] for row in conn.execute(
                "SELECT event_id FROM events")}
            description_keys = {(row[0], row[1]) for row in conn.execute(
                "SELECT event_id, version FROM description_versions")}
        finally:
            conn.close()

        group_summary = table["groups"][group_name]
        assert group_summary["events"] == event_count, (
            "%s 组事件数与库不一致：记录=%r 库=%r"
            % (group_name, group_summary["events"], event_count))
        assert group_summary["descriptions_total"] == description_count, (
            "%s 组描述条数与库不一致：记录=%r 库=%r"
            % (group_name, group_summary["descriptions_total"],
               description_count))

        # 逐描述信号必须覆盖库里的每一行（不多不少）。
        entry = next(item for item in record["alternative_quality_signals"]
                     if item["group"] == group_name)
        signal_keys = {(item["event_id"], item["version"])
                       for item in entry["records"]}
        assert signal_keys == description_keys, (
            "%s 组逐描述信号与库中的 (event_id, version) 不一致" % (group_name,))
        assert {item["event_id"] for item in entry["records"]} == event_ids

    # 逐事件对照必须恰好覆盖一次性生产运行切出的事件集合（两组同一批）。
    by_event = table["by_event"]
    assert by_event, "逐事件对照表不能为空"
    assert len(by_event) == table["groups"]["A"]["events"]
    for row in by_event:
        assert "B" in row["groups"], "逐事件对照缺少 B 组：%r" % (row["event_id"],)
        assert "A" in row["groups"]


def test_signals_never_read_the_failed_structured_fields(record):
    """替代信号不许偷看结构化字段——那正是本次要绕开的失效口径。"""
    failure = record["structured_parse_failure"]
    failures = failure["structured_problem_descriptions"]
    assert failures, "必须如实记录结构化解析失败条数"
    for group_name, count in failures.items():
        assert count >= 0
    # 本次事实：两组 L3 原始输出都是 6/6 解析失败（老口径因此失效）。
    raw_failures = failure["structured_problem_descriptions_l3_raw"]
    raw_totals = {name: entry["l3_raw_descriptions"]
                  for name, entry in record["a_vs_b_table"]["groups"].items()}
    assert raw_failures["A"] == raw_totals["A"] == 6
    assert raw_failures["B"] == raw_totals["B"] == 6
    assert failure["structured_parsed"] == {"A": 0, "A2": 0, "B": 0}

    # 逐描述信号里不允许出现任何以 structured 开头的键。
    for entry in record["alternative_quality_signals"]:
        for item in entry["records"]:
            for key in item:
                assert not any(
                    key == blocked or key.startswith(blocked + "_")
                    for blocked in STRUCTURED_KEYS), (
                    "逐描述信号 %r 读了结构化字段（%s）" % (key, entry["group"]))

    # 记录里所有 kind 都能用当前判级器对落库原文复算（证明分级信号可核）。
    for entry in record["alternative_quality_signals"]:
        for item in entry["records"]:
            assert item["kind_reclassified"] in ("observation", "inference",
                                                 "unknown")


def test_verdict_stays_conservative(record):
    """结论措辞必须保守：不许把"没测到"写成"已证明没有收益"。"""
    verdict = record["verdict"]
    assert verdict["structured_parse_failure_blocks_old_metric"] is True
    assert CONSERVATIVE_REQUIRED in verdict["statement"], (
        "结论必须包含保守措辞：%r" % (CONSERVATIVE_REQUIRED,))
    assert verdict["quality_gain_observed"] is False
    assert verdict["alternative_signal_can_distinguish"] == "partially"

    blob = json.dumps(record, ensure_ascii=False)
    for phrase in FORBIDDEN_PHRASES:
        assert phrase not in blob, (
            "记录里出现了禁止措辞 %r（不许写「已证明 L2 没有收益」）" % (phrase,))

    # 反过来也必须保留"这不是无收益证明"的显式声明。
    assert "不是" in verdict["what_this_is_not"]
    assert "L2" in verdict["what_this_is_not"]


# ---------------------------------------------------------------------------
# 直接执行入口：产出 work/p67-gain-record.json（不加载模型，秒级）
#
# 落盘守卫：默认**不写**受保护记录，改落系统临时目录并打印实际路径；
# 要重建正式记录必须显式开闸：
#
#     SCAM_P70_ALLOW_RECORD_WRITE=1 python tests/test_p67_gain_signal.py
# ---------------------------------------------------------------------------
def _main():
    absent = _absent_sources()
    if absent:
        print("缺少已落盘的生产库，无法产出记录：%r" % (absent,))
        return 1
    record = build_record()
    target = record_target()
    write_record(record, target)
    if _record_write_allowed():
        print("wrote %s" % (os.path.join(REPO, OUTPUT),))
    else:
        print("wrote %s（未设置 %s=1，受保护记录 %s 未被改写）"
              % (target, ALLOW_RECORD_WRITE_ENV, OUTPUT))
    groups = record["a_vs_b_table"]["groups"]
    for group_name in ("A", "A2", "B"):
        summary = groups[group_name]
        print("  %-2s events=%d desc=%d raw=%d hedged=%d/%d gap_hedged=%d/%d "
              "l2rel=%d len=%.1f rep=%d" % (
                  group_name, summary["events"],
                  summary["descriptions_total"],
                  summary["l3_raw_descriptions"],
                  summary["hedged"], summary["l3_raw_descriptions"],
                  summary["hedged_under_gap"]["hedged"],
                  summary["hedged_under_gap"]["with_gap"],
                  summary["l2_relations_total"], summary["text_len_mean"],
                  summary["degenerate_repeat_descriptions"]))
    return 0


# ---------------------------------------------------------------------------
# 第 70 轮 · 落盘守卫：跑测试不许静默重写受保护记录
# ---------------------------------------------------------------------------
PROTECTED_RECORD = os.path.join(REPO, "work", "p67-gain-record.json")

#: work 下受保护的 p66/p67/p68 记录（只读核对清单）。
PROTECTED_WORK_RECORDS = (
    "work/p66-longrun-record.json",
    "work/p67-gain-record.json",
    "work/p68-quality-record.json",
    "work/p68-quality-verify.json",
)


def _file_fingerprint(path):
    """文件的 (sha256, mtime_ns)；文件不存在时返回 None。只读。"""
    if not os.path.isfile(path):
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        digest.update(handle.read())
    return digest.hexdigest(), os.stat(path).st_mtime_ns


def _work_fingerprints(relative_paths):
    return {relative: _file_fingerprint(os.path.join(REPO, relative))
            for relative in relative_paths}


def test_fingerprint_detects_a_rewrite(tmp_path):
    """口径自检：指纹真的能发现"被重写"，否则上面的前后比对是空转。"""
    probe = tmp_path / "probe.json"
    probe.write_text("{}\n", encoding="utf-8")
    before = _file_fingerprint(str(probe))
    assert before is not None, "指纹必须能取到"
    before_mtime_s = os.stat(str(probe)).st_mtime
    probe.write_text('{"changed": true}\n', encoding="utf-8")
    after = _file_fingerprint(str(probe))
    assert after is not None
    assert after[0] != before[0], "内容变了，sha256 必须变"
    # mtime 单独验：文件系统时间粒度可能让"秒内两次写"看起来相同，
    # 所以用 os.utime 明确推后 10 秒，指纹必须跟着变。
    os.utime(str(probe), (before_mtime_s + 10.0, before_mtime_s + 10.0))
    bumped = _file_fingerprint(str(probe))
    assert bumped[1] != after[1], "mtime 变了，指纹必须变"
    assert bumped[0] == after[0], "只动 mtime 时 sha256 不能变"


def test_default_write_target_is_not_the_protected_record(monkeypatch):
    """默认落盘目标必须不是受保护记录（守卫本身的自检）。"""
    monkeypatch.delenv(ALLOW_RECORD_WRITE_ENV, raising=False)
    protected = os.path.abspath(PROTECTED_RECORD)
    target = os.path.abspath(record_target())
    assert target != protected, (
        "未开闸时仍把落盘目标指向受保护记录：%r" % (target,))
    assert not target.startswith(
        os.path.abspath(os.path.join(REPO, "work")) + os.sep), (
            "未开闸时落盘目标落在 work/ 下：%r" % (target,))

    # 显式开闸时才允许回到受保护路径（否则那条重建入口就废了）。
    monkeypatch.setenv(ALLOW_RECORD_WRITE_ENV, "1")
    assert os.path.abspath(record_target()) == protected


def test_default_run_does_not_rewrite_protected_records(record, monkeypatch):
    """默认参数下跑构建 + 落盘逻辑，受保护的 p66/p67/p68 记录一个字节都不许变。"""
    monkeypatch.delenv(ALLOW_RECORD_WRITE_ENV, raising=False)
    before = _work_fingerprints(PROTECTED_WORK_RECORDS)
    assert before["work/p67-gain-record.json"] is not None, (
        "受保护记录不存在：%s（本用例需要它作为对照物）" % (PROTECTED_RECORD,))

    # 1) 构建 + 落盘（与 test_record_written_and_structured 等价的路径）。
    payload = build_record()
    target = record_target()
    write_record(payload, target)

    # 2) 直接执行入口：默认参数下也不许写受保护记录。
    assert _main() == 0

    after = _work_fingerprints(PROTECTED_WORK_RECORDS)
    changed = {name: (before[name], after[name])
               for name in PROTECTED_WORK_RECORDS
               if before[name] != after[name]}
    assert not changed, "默认跑测试改写了受保护记录：%r" % (changed,)


if __name__ == "__main__":
    raise SystemExit(_main())
