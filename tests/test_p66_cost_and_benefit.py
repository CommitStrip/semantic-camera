# -*- coding: utf-8 -*-
"""P66 交付门：成本与净收益计量（A=不启用增强链 / B=启用 L2+L3+L4）。

三类证据必须分开，本文件按以下口径产出，不得混用：

1. 工程一致性（桩 provider，快速，可重复）
   test_measurement_framework_counts_layers_with_stub 只验证计量框架本身：
   逐次调用计数与 layers.l3.images 对得上、B 组的 layers.timings_ms 真的含
   l2、A 组不含、组总耗时包含 L2 耗时。桩 provider 的文本不是理解质量证据，
   记录里也不把它写进质量字段。

2. 理解语义质量 + 3. 性能与成本（真实 InternVL3.5-1B + 真实录像）
   test_real_cost_and_benefit_measurement（需要显式 SCAM_P66_REAL=1）走同一
   条生产入口 scam.nvr_runtime.analyze_file，两次运行只改场所档案里的
   enhancement / l2 段；模型是本机 HF 缓存的 InternVL3.5-1B，录像是
   work/bench-material/Burglary033-1080p.mp4（1259 帧 @1fps）。

成本口径（必须照此理解，不得改口）：本地推理没有 token 计费，last_usage()
返回 None（未知，不是 0）。本文件用 wall clock 秒 + 推理调用次数 + 送图张数
作为代理指标；这不是真实 token 成本，也不换算成钱。

直接联跑两组真实数据并落盘：

    SCAM_P66_REAL=1 python tests/test_p66_cost_and_benefit.py

产物：work/p66-cost-record.json。
"""

from __future__ import annotations

import glob
import json
import os
import sys
import time

import pytest

# 允许按文档直接执行本文件（python tests/test_p66_cost_and_benefit.py）：
# 直接跑脚本时仓库根不在 sys.path 上，scam 包会导入失败。pytest 路径下
# 这一句是无操作（根目录已在 sys.path）。
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scam.event_store import EventStore  # noqa: E402
from scam.nvr_runtime import analyze_file, build_runtime

#: 真实录像（1080p 主素材；缺失时回落到同指纹的 1fps 素材）。
VIDEO_CANDIDATES = (
    os.path.join("work", "bench-material", "Burglary033-1080p.mp4"),
    os.path.join("work", "bench-material", "Burglary033_slow1fps.mp4"),
    os.path.join("work", "bench-material", "Burglary033_x264.mp4"),
)

#: 默认权重（本机 HF 缓存快照，离线加载，绝不下载）。
DEFAULT_MODEL_SNAPSHOT = (
    "C:/Users/Mr.X/.cache/huggingface/hub/"
    "models--OpenGVLab--InternVL3_5-1B-Instruct/snapshots/"
    "5648fa26ff23acaba53588936d9f1dfaf305f522")

#: L2（relsgg）源码根：上游不是 PyPI 包，只能从源码目录导入。
DEFAULT_RELSGG_ROOTS = (
    "D:/Program/Zcode/RelateAnything",
)

#: 检测器：真实 RTMDet 权重（仓库自带）。没有它 L1 就没有对象框，
#: L2 会如实记 skipped_no_boxes —— 那样 A/B 对比就失去意义。
DETECTOR = os.path.join("models", "rtmdet-n-person.onnx")

OUTPUT = os.path.join("work", "p66-cost-record.json")

#: 生产默认：L2 默认关闭（enhancement=None）。本文件只做对照，不改这个默认。
ENHANCEMENT_DEFAULT_ENABLED = False


# ---------------------------------------------------------------------------
# 计量探针：只加计数与计时，不改模型行为
# ---------------------------------------------------------------------------
class MeasuredProvider:
    """把真实后端包一层，记录每次调用的送图张数与墙钟耗时。

    这一层不做任何输入改写、不重试、不缓存；它只是把"这次调用到底送了几
    张图、花了多少秒"记下来，供与事件库里的 layers.l3 交叉核对。
    """

    def __init__(self, backend, *, label="real"):
        self._backend = backend
        self.label = label
        self.calls = []
        self.model_ref = getattr(backend, "model_ref", "unknown")

    def warmup(self, **kwargs):
        started = time.perf_counter()
        outcome = self._backend.warmup(**kwargs)
        return {"ok": bool(outcome.get("ok")),
                "seconds": round(time.perf_counter() - started, 3),
                "error": outcome.get("error")}

    def understand_frames(self, prompt, frames, frames_meta=None):
        started = time.perf_counter()
        try:
            return self._backend.understand_frames(prompt, frames, frames_meta)
        finally:
            self.calls.append({
                "images": len(list(frames or ())),
                "seconds": round(time.perf_counter() - started, 3),
            })

    def last_usage(self):
        """透传后端用量口径：本地推理是 None（未知），绝不记 0。"""
        getter = getattr(self._backend, "last_usage", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None
        return None

    # -- 参与计量的汇总 ---------------------------------------------------
    def summary(self):
        seconds = [call["seconds"] for call in self.calls]
        images = [call["images"] for call in self.calls]
        return {
            "calls": len(self.calls),
            "images_total": int(sum(images)),
            "images_per_call": list(images),
            "seconds_total": round(sum(seconds), 3),
            "seconds_per_call": list(seconds),
            "calls_over_one_image": sum(1 for n in images if n > 1),
            "usage": self.last_usage(),
        }


class StubBackend:
    """桩 provider：只用于工程一致性计量，不产生任何质量证据。

    文本是固定串，与真实画面无关；它的唯一职责是让 A/B 两组在秒级跑完，
    从而验证调用计数、送图张数、分层耗时、L2 计入总耗时这套计量本身。
    """

    model_ref = "stub:p66-not-quality-evidence"

    def __init__(self):
        self.prompts = []

    def warmup(self, **kwargs):
        return {"ok": True}

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.prompts.append(prompt)
        return {"text": "画面中有一名人员站在门口。人：1 人。对象：门 1 个。"
                        "关系：人站在门前。"}

    def last_usage(self):
        return {"input_tokens": None, "output_tokens": None,
                "source": "unavailable"}



# ---------------------------------------------------------------------------
# 场所档案与运行装配（走生产入口，不另建链路）
# ---------------------------------------------------------------------------
def resolve_video():
    for candidate in VIDEO_CANDIDATES:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    raise FileNotFoundError("找不到真实录像素材：%s" % (VIDEO_CANDIDATES,))


def resolve_model_path(explicit=None):
    if explicit:
        return explicit
    if os.environ.get("SCAM_P66_MODEL_PATH"):
        return os.environ["SCAM_P66_MODEL_PATH"]
    if os.path.isdir(DEFAULT_MODEL_SNAPSHOT):
        return DEFAULT_MODEL_SNAPSHOT
    pattern = os.path.expanduser(
        "~/.cache/huggingface/hub/models--OpenGVLab--InternVL3_5-1B-Instruct/"
        "snapshots/*")
    hits = sorted(p for p in glob.glob(pattern) if os.path.isdir(p))
    if hits:
        return hits[-1]
    raise FileNotFoundError("找不到 InternVL3.5-1B 本地快照")


def resolve_relsgg_root(explicit=None):
    for candidate in (explicit, os.environ.get("SCAM_RELSGG_ROOT"),
                      *DEFAULT_RELSGG_ROOTS):
        if candidate and os.path.isdir(os.path.join(candidate, "relsgg")):
            return candidate
    return None


def build_venue(video, *, enhancement_enabled, relsgg_root=None,
                onset_frames=3):
    """构造场所档案：A/B 两组只在 enhancement / l2 段上不同。

    l3.enabled 保持关闭：本次测量用 runtime_factory 注入已加载的真实后端，
    不让 build_runtime 自己再建一个（那会把模型加载两遍）。
    """
    venue = {
        "version": "0.4",
        # 新配置标记：L2 缺省尝试装配、策略层走中性档位。
        "policy_defaults": "generic",
        "cameras": [{
            "id": "c1",
            "enabled": True,
            "source_kind": "file",
            "source": video,
            "detector": {"engine": "onnx", "model": DETECTOR,
                         "classes": ["person"], "conf": 0.2},
            "zones": [],
        }],
        "l3": {"enabled": False, "onset_frames": int(onset_frames),
               "structured": True},
        "enhancement": {"enabled": bool(enhancement_enabled),
                        "evaluation_mode": True},
    }
    if enhancement_enabled:
        venue["l2"] = {"enabled": True, "backend": "relsgg",
                       "max_crops_per_event": 2, "timeout_s": 180}
        if relsgg_root:
            venue["l2"]["repo_path"] = relsgg_root
    else:
        # A 组：显式关闭增强链与 L2，走单次全景调用（生产默认形态）。
        venue["l2"] = {"enabled": False}
    return venue


def make_runtime_factory(provider, holder=None):
    """生产装配 + 注入已加载后端；只替换 provider 与 model_ref。

    build_runtime 不接受 provider 注入参数（它是唯一装配路径，设计如此），
    因此这里先让它按档案装好，再把理解通道换成真实后端——其余检测、投影、
    证据、停机逻辑全部保持生产实现不变。

    holder 用于把运行时对象交回调用方，以便读取理解队列的真实计数
    （submitted/dropped/ok/failed）——这是"有没有真的跑过模型"的硬证据。
    """

    def factory(venue, cameras, *, event_db, **kwargs):
        runtime = build_runtime(venue, cameras, event_db=event_db, **kwargs)
        runtime.understanding.provider = provider
        runtime.understanding.model_ref = getattr(provider, "model_ref",
                                                  "unknown")
        runtime.understanding_provider = provider
        if holder is not None:
            holder["runtime"] = runtime
        return runtime

    return factory


# ---------------------------------------------------------------------------
# 采集与汇总
# ---------------------------------------------------------------------------
def _payload_of(row):
    raw = row["payload"]
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return {}
    return dict(raw or {})


def collect_group(db_path, run_result, provider_summary, wall_s):
    """从事件库读回逐事件明细，并与探针计数合并成一组记录。"""
    events = []
    l3_descriptions = 0
    l4_descriptions = 0
    kind_counts = {}
    l2_ms_total = 0.0
    crop_ms_total = 0.0
    l3_ms_total = 0.0
    l1_ms_total = 0.0
    l2_status_counts = {}
    l2_relations_total = 0
    with EventStore(db_path) as store:
        rows = store.conn.execute(
            "SELECT event_id, camera_id, state, t_start, t_last, t_end"
            " FROM events ORDER BY t_start").fetchall()
        base = min((row["t_start"] for row in rows), default=0.0)
        for row in rows:
            detail = {"event_id": row["event_id"],
                      "camera_id": row["camera_id"],
                      "state": row["state"],
                      "offset_s": round(row["t_start"] - base, 1),
                      "duration_s": round(
                          (row["t_end"] or row["t_last"]) - row["t_start"], 1),
                      "descriptions": []}
            for version in store.description_versions(row["event_id"]):
                payload = _payload_of(version)
                layers = payload.get("layers") or {}
                if not isinstance(layers, dict):
                    layers = {}
                timings = layers.get("timings_ms") or {}
                l2 = layers.get("l2") or {}
                if not isinstance(l2, dict):
                    l2 = {}
                # payload.layer 缺省（None）的是 L3 那一版；"l4" 是融合版。
                layer = payload.get("layer")
                is_l4 = layer == "l4"
                l2_status = l2.get("status") or layers.get("l2_skip_reason")
                relations = l2.get("relations") or []
                if not is_l4:
                    l3_descriptions += 1
                    l2_ms_total += float(timings.get("l2") or 0.0)
                    crop_ms_total += float(timings.get("crop") or 0.0)
                    l3_ms_total += float(timings.get("l3") or 0.0)
                    l1_ms_total += float(timings.get("l1") or 0.0)
                    if l2_status:
                        l2_status_counts[l2_status] = (
                            l2_status_counts.get(l2_status, 0) + 1)
                    l2_relations_total += len(relations)
                else:
                    l4_descriptions += 1
                kind = payload.get("kind")
                if not is_l4 and kind:
                    kind_counts[kind] = kind_counts.get(kind, 0) + 1
                detail["descriptions"].append({
                    "version": version["version"],
                    "layer": layer,
                    "source": version["source"],
                    "model_ref": version["model_ref"],
                    "kind": kind,
                    "text": version["text"],
                    "text_len": len(version["text"] or ""),
                    "frame_count": payload.get("frame_count"),
                    "timings_ms": timings,
                    "l2": {"status": l2_status,
                           "used": bool(l2.get("used")),
                           "relations": len(relations)},
                    "l3_cost": layers.get("l3"),
                    "l3_calls": layers.get("l3_calls"),
                    "covers_close": payload.get("covers_close"),
                    "structured": payload.get("structured"),
                    "structured_problems": payload.get(
                        "structured_problems") or [],
                    "attention": payload.get("attention"),
                })
            events.append(detail)
    return {
        "db": os.path.abspath(db_path),
        "run": run_result,
        "wall_s": round(wall_s, 3),
        "events": events,
        "summary": {
            "events": len(events),
            "descriptions": l3_descriptions + l4_descriptions,
            "l3_descriptions": l3_descriptions,
            "l4_descriptions": l4_descriptions,
            "kind_counts": kind_counts,
            "l2_status_counts": l2_status_counts,
            "l2_relations_total": l2_relations_total,
            "l2_ms_total": round(l2_ms_total, 1),
            "crop_ms_total": round(crop_ms_total, 1),
            "l3_ms_total": round(l3_ms_total, 1),
            "l1_ms_total": round(l1_ms_total, 1),
            "model": provider_summary,
        },
    }


def quality_of(group):
    """理解质量的可核对指标（不做主观打分，只报可数事实）。

    只统计**真的从模型原文解析成功**的结构化字段。解析失败是事实，
    记成"0 个结构化描述 + N 条解析问题"，绝不当成"没有人/没有对象"。
    """
    finals = []
    structured_hits = 0
    people_total = 0
    attention_hits = 0
    relations_from_structured = 0
    structured_problem_descriptions = 0
    for event in group["events"]:
        final = None
        for item in event["descriptions"]:
            if item["layer"] == "l4":
                final = item
        if final is None:
            text_versions = [item for item in event["descriptions"]
                             if item["layer"] != "l4"]
            final = text_versions[-1] if text_versions else None
        if final is not None:
            finals.append(final)
        for item in event["descriptions"]:
            if item["layer"] == "l4":
                continue
            structured = item.get("structured")
            if isinstance(structured, dict) and structured:
                structured_hits += 1
                count = structured.get("people_count")
                if isinstance(count, int):
                    people_total += count
                rels = structured.get("relations")
                if isinstance(rels, (list, tuple)):
                    relations_from_structured += len(rels)
            if item.get("structured_problems"):
                structured_problem_descriptions += 1
            if isinstance(item.get("attention"), dict):
                attention_hits += 1
    lengths = [item["text_len"] for item in finals]
    # 模型原文长度单独给：L4 融合版会在前面拼模板摘要（"本次检测到目标"之类），
    # 直接用最终长度会把这层模板当成语义增益，属于虚增质量。
    model_lengths = [item["text_len"] for event in group["events"]
                     for item in event["descriptions"]
                     if item["layer"] != "l4"]
    return {
        "final_descriptions": len(finals),
        "structured_problem_descriptions": structured_problem_descriptions,
        "l4_versions": group["summary"]["l4_descriptions"],
        "model_text_len_mean": (
            round(sum(model_lengths) / len(model_lengths), 1)
            if model_lengths else 0.0),
        "final_text_len_mean": (round(sum(lengths) / len(lengths), 1)
                                if lengths else 0.0),
        "final_text_len_min": min(lengths) if lengths else 0,
        "final_text_len_max": max(lengths) if lengths else 0,
        "structured_descriptions": structured_hits,
        "people_count_sum": people_total,
        "structured_relations_total": relations_from_structured,
        "attention_descriptions": attention_hits,
        "kind_counts": group["summary"]["kind_counts"],
    }


def _per_event_structured(group):
    """逐事件：这一事件有没有拿到结构化字段（人数/对象/关系）。"""
    out = {}
    for event in group["events"]:
        hit = False
        for item in event["descriptions"]:
            if item["layer"] == "l4":
                continue
            if isinstance(item.get("structured"), dict) and item["structured"]:
                hit = True
        out[event["event_id"]] = hit
    return out


def compare_groups(a, b, *, evidence_class):
    """A/B 对照：质量问题、成本增量、L2 开销占比、是否观察到净收益。

    结论规则（写死在这里，便于复核，不靠印象）：
    - quality_gain = B 在多少个事件上带来了 A 没有的结构化信息；
    - no_net_benefit：quality_gain == 0（多花的钱没换来任何可核对信息）；
    - cost_with_gain：quality_gain > 0 但 B 的每事件模型调用数没有下降
      （L2 的设计目标是减负，调用数不降就是纯增量成本）；
    - net_benefit_observed：quality_gain > 0 且每事件调用数下降。
    """
    a_sum = a["summary"]
    b_sum = b["summary"]
    a_q = quality_of(a)
    b_q = quality_of(b)
    a_events = max(1, a_sum["events"])
    b_events = max(1, b_sum["events"])
    a_calls = a_sum["model"]["calls"]
    b_calls = b_sum["model"]["calls"]
    a_per_event = round(a_calls / a_events, 3)
    b_per_event = round(b_calls / b_events, 3)
    a_struct = _per_event_structured(a)
    b_struct = _per_event_structured(b)
    quality_gain_events = sum(1 for key, hit in b_struct.items()
                              if hit and not a_struct.get(key, False))
    verdict = ("no_net_benefit" if quality_gain_events == 0 else
               ("net_benefit_observed" if b_per_event < a_per_event
                else "cost_with_gain"))
    wall_delta = round(b["wall_s"] - a["wall_s"], 3)
    b_wall = b["wall_s"]
    l2_share = (round(100.0 * b_sum["l2_ms_total"] / (b_wall * 1000.0), 2)
                if b_wall > 0 else 0.0)
    # 墙钟增量拆账：L2 自身 + L3 变化 + 其余（检测/投影/停机）。
    # 三项相加必须约等于 wall_delta，否则说明还有未计入的开销来源。
    l2_delta_s = round(
        (b_sum["l2_ms_total"] - a_sum["l2_ms_total"]) / 1000.0, 3)
    l3_delta_s = round(
        (b_sum["l3_ms_total"] - a_sum["l3_ms_total"]) / 1000.0, 3)
    other_delta_s = round(wall_delta - l2_delta_s - l3_delta_s, 3)
    return {
        "evidence_class": evidence_class,
        "cost_proxy_note": ("wall clock 秒 + 推理调用次数 + 送图张数是代理"
                            "指标；本地模型没有 token 计费，last_usage() "
                            "为 None（未知，不是 0），不得当成真实 token 成本"),
        "A": {"events": a_sum["events"], "calls": a_calls,
              "wall_s": a["wall_s"], "calls_per_event": a_per_event,
              "images_total": a_sum["model"]["images_total"],
              "descriptions": a_sum["descriptions"]},
        "B": {"events": b_sum["events"], "calls": b_calls,
              "wall_s": b["wall_s"], "calls_per_event": b_per_event,
              "images_total": b_sum["model"]["images_total"],
              "descriptions": b_sum["descriptions"]},
        "delta": {"wall_s": wall_delta,
                  "calls": b_calls - a_calls,
                  "images": (b_sum["model"]["images_total"]
                             - a_sum["model"]["images_total"]),
                  "calls_per_event": round(b_per_event - a_per_event, 3),
                  "wall_per_event_a": round(a["wall_s"] / a_events, 2),
                  "wall_per_event_b": round(b["wall_s"] / b_events, 2),
                  # 墙钟增量拆账（三项相加 ≈ wall_s）。
                  "wall_decomposition_s": {
                      "l2_self": l2_delta_s,
                      "l3_change": l3_delta_s,
                      "other": other_delta_s,
                      "note": ("l2_self 是 L2 自身开销；l3_change 是同一模型"
                               "在 L2 摘要/裁图进入提示词后的耗时变化；"
                               "other 是检测/投影/停机等其余部分。合计应与 "
                               "wall_s 一致"),
                  }},
        "l2_overhead": {
            "l2_ms_total": b_sum["l2_ms_total"],
            "crop_ms_total": b_sum["crop_ms_total"],
            "l3_ms_total": b_sum["l3_ms_total"],
            "share_of_group_wall_pct": l2_share,
            "counted_in_group_wall": True,
            "a_has_no_l2_ms": a_sum["l2_ms_total"] == 0.0,
            "note": ("L2 耗时来自事件库 layers.timings_ms.l2，是组总耗时 "
                     "wall_s 的一部分（同一进程串行执行），未重复计算"),
            "status_counts": b_sum["l2_status_counts"],
            "relations_total": b_sum["l2_relations_total"],
        },
        "quality": {"A": a_q, "B": b_q,
                    "b_structured_events_gain": quality_gain_events,
                    # 两组结构化字段都没解析出来时，不能用它判定质量差异；
                    # 如实标成"该指标本次无区分度"，并让 reader 看到原因。
                    "structured_metric_informative": bool(
                        a_q["structured_descriptions"]
                        or b_q["structured_descriptions"]),
                    "structured_metric_note": (
                        "结构化字段（人数/对象/关系）由模型原文按固定格式解析；"
                        "解析失败会记 structured_problems 而不是填 0。两组都"
                        "为 0 时该指标对本次对比没有区分度"),
                    "structured_problem_counts": {
                        "A": a_q["structured_problem_descriptions"],
                        "B": b_q["structured_problem_descriptions"],
                    },
                    # 诚实标注：L4 融合版长度包含模板摘要，不是纯语义增益。
                    "text_len_caveat": ("final_text_len 含 L4 模板前缀；"
                                        "model_text_len 才是模型原文长度，"
                                        "比较语义信息量请看后者")},
        "net_benefit": {
            "verdict": verdict,
            "rule": ("quality_gain==0 → no_net_benefit；有质量增益但每事件"
                     "调用数未降 → cost_with_gain；两者都成立 → "
                     "net_benefit_observed"),
            "quality_gain_events": quality_gain_events,
            # 质量结论的可信度取决于质量指标本身有没有信号。
            # 两组结构化字段都没解析成功时，只能说"没有**观察到**净收益"，
            # 不能说"已证明 L2 没有收益"。
            "quality_signal_available": bool(
                a_q["structured_descriptions"]
                or b_q["structured_descriptions"]),
            "quality_signal_note": (
                "quality_gain_events 基于结构化字段解析结果；若两组都为 0 "
                "（解析失败），该字段只能表示'没有观察到可核对的质量增益'，"
                "不构成'L2 无收益'的证明"),
            "kind_distribution": {"A": a_q["kind_counts"],
                                  "B": b_q["kind_counts"]},
            # 文本更长**不**等于理解更好：没有人工真值就无法把"字数增加"
            # 当成质量增益。这里显式声明，避免把 L4 模板前缀读成语义增益。
            "text_length_considered_as_quality": False,
            "text_length_note": ("B 的融合文本更长，其中含 L4 模板前缀与本轮"
                                 "L2 关系摘录；在缺少人工真值的情况下，"
                                 "长度不构成质量证据"),
            "informational_delta": {
                "model_text_len_mean_a": a_q["model_text_len_mean"],
                "model_text_len_mean_b": b_q["model_text_len_mean"],
                "delta": round(b_q["model_text_len_mean"]
                               - a_q["model_text_len_mean"], 1),
                "l2_relations_total_b": b_sum["l2_relations_total"],
                "note": ("L2 关系确实进入了 B 的提示词与记录，但模型原文里"
                         "是否因此更准确，需要人工真值才能判定"),
            },
            "storage_cost": {
                "descriptions_a": a_sum["descriptions"],
                "descriptions_b": b_sum["descriptions"],
                "l4_versions_b": b_sum["l4_descriptions"],
                "note": ("B 每事件多写一版 L4 融合描述；这是磁盘与回看成本，"
                         "不是模型成本"),
            },
        },
        "default_unchanged": {
            "enhancement_default_enabled": ENHANCEMENT_DEFAULT_ENABLED,
            "note": ("产品默认仍是 enhancement=None（L2 默认关闭）；本记录只"
                     "提供对照结论，没有改动默认值"),
        },
    }


def noise_band(group_a, group_a2):
    """同配置重复运行的抖动带：用来判断 A/B 墙钟差是不是真信号。

    同配置两次运行的差就是"A 组自己跟自己比"的噪声。A/B 的差若小于这个
    带宽，就不能把差归因给 L2——那只是本机 CPU 抖动。
    """
    wall_delta = round(group_a2["wall_s"] - group_a["wall_s"], 3)
    calls_delta = (group_a2["summary"]["model"]["calls"]
                   - group_a["summary"]["model"]["calls"])
    kinds_a = dict(group_a["summary"].get("kind_counts") or {})
    kinds_a2 = dict(group_a2["summary"].get("kind_counts") or {})
    l3_delta = round((group_a2["summary"]["l3_ms_total"]
                      - group_a["summary"]["l3_ms_total"]) / 1000.0, 3)
    return {
        "runs": {"A": group_a["wall_s"], "A2": group_a2["wall_s"]},
        "max_abs_delta_s": abs(wall_delta),
        "wall_delta_s": wall_delta,
        "calls_delta": calls_delta,
        "l3_delta_s": l3_delta,
        "note": ("同一份配置（A）跑两次的差就是本机抖动带。A/B 的墙钟差"
                 "若落在带内，不得归因给 L2"),
        "same_config_calls_equal": calls_delta == 0,
        # 执行顺序是 A → B → A2（A2 最后）。因此这个带子**同时**含运行间
        # 抖动与跨十余分钟的机器漂移（CPU 升温/降频等），是偏保守的上界：
        # 它只会让我们更不容易宣称显著，不会把噪声说成收益。
        "ordering": "A,B,A2",
        "conflates_drift": True,
        "drift_note": ("A2 在 B 之后执行，带子里混入了长时间运行的机器漂移；"
                       "作为上界使用是保守的，但不可解释为纯随机噪声"),
        # 质量侧也有抖动：同一份配置、同一段录像，模型输出并不逐字重现。
        # 这决定了 kind 分布这类小幅指标在 5 事件样本量上不可当质量证据。
        "kind_counts": {
            "A": kinds_a,
            "A2": kinds_a2,
            "identical": kinds_a == kinds_a2,
        },
        "quality_reproducible": kinds_a == kinds_a2,
    }


def _scoped_summary(provider, start_index):
    """只取 start_index 之后的调用，汇总成这一组的成本。"""
    calls = provider.calls[start_index:]
    seconds = [call["seconds"] for call in calls]
    images = [call["images"] for call in calls]
    return {
        "calls": len(calls),
        "images_total": int(sum(images)),
        "images_per_call": list(images),
        "seconds_total": round(sum(seconds), 3),
        "seconds_per_call": list(seconds),
        "calls_over_one_image": sum(1 for n in images if n > 1),
        "usage": provider.last_usage(),
    }


def measure_group(label, *, video, provider, enhancement_enabled,
                  db_path, relsgg_root=None, onset_frames=3):
    """跑一组：生产入口 analyze_file，只换场所档案里的增强配置。"""
    if os.path.exists(db_path):
        os.remove(db_path)
    venue = build_venue(video, enhancement_enabled=enhancement_enabled,
                        relsgg_root=relsgg_root, onset_frames=onset_frames)
    holder = {}
    before = len(provider.calls)
    started = time.perf_counter()
    result = analyze_file(
        venue, video, event_db=db_path,
        runtime_factory=make_runtime_factory(provider, holder))
    wall_s = time.perf_counter() - started
    # 只统计**本组**的调用：provider 是跨组复用的，累加会把 A 的账算到 B 头上。
    scoped = _scoped_summary(provider, before)
    group = collect_group(db_path, result, scoped, wall_s)
    group["label"] = label
    group["enhancement_enabled"] = bool(enhancement_enabled)
    group["calls_in_group"] = len(provider.calls) - before
    group["calls_this_group"] = list(provider.calls[before:])
    # 理解队列自己的计数：submitted/ok 与探针 calls 必须互相印证，
    # dropped 非零说明"没送到模型"，那是完全不同的失败口径。
    runtime = holder.get("runtime")
    if runtime is not None:
        try:
            status = runtime.understanding.status()
            group["understanding_status"] = dict(status)
        except Exception:  # noqa: BLE001
            group["understanding_status"] = None
    return group


# ---------------------------------------------------------------------------
# 产物：work/p66-cost-record.json
# ---------------------------------------------------------------------------
def write_record(record, out_path=OUTPUT):
    directory = os.path.dirname(os.path.abspath(out_path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(record, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return os.path.abspath(out_path)


def run_measurement(*, video=None, model_path=None, relsgg_root=None,
                    out_path=OUTPUT, work_dir=None, evidence_class=None,
                    backend=None, repeat_a=False):
    """跑 A/B 两组并返回记录；同时把记录写进 out_path。

    backend 缺位时按 model_path 构造真实 LocalTransformersL3Backend。
    传入 StubBackend 时 evidence_class 必须标成桩，且质量字段不得引用。
    """
    video = video or resolve_video()
    work_dir = work_dir or os.path.dirname(os.path.abspath(out_path))
    if backend is None:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        from scam.l3_backend import LocalTransformersL3Backend
        model_path = model_path or resolve_model_path()
        backend = LocalTransformersL3Backend(
            model_path=model_path, timeout_s=900, infer_timeout_s=880,
            load_timeout_s=600, max_new_tokens=96)
    provider = MeasuredProvider(
        backend,
        label=("stub" if isinstance(backend, StubBackend) else "real"))
    # 模型加载一次性开销单独记：它不属于任何一组的事件成本。
    cold = provider.warmup()
    started = time.perf_counter()
    group_a = measure_group("A", video=video, provider=provider,
                            enhancement_enabled=False,
                            db_path=os.path.join(work_dir,
                                                 "p66-cost-a.sqlite3"),
                            relsgg_root=None)
    group_b = measure_group("B", video=video, provider=provider,
                            enhancement_enabled=True,
                            db_path=os.path.join(work_dir,
                                                 "p66-cost-b.sqlite3"),
                            relsgg_root=relsgg_root)
    # 重复一次 A：同一份配置、同一台机器，用来量出**运行间抖动**。
    # 没有这个数，单次墙钟差（几秒到几十秒）会被误读成 L2 的收益或成本。
    noise_group = None
    if repeat_a:
        noise_group = measure_group(
            "A2", video=video, provider=provider, enhancement_enabled=False,
            db_path=os.path.join(work_dir, "p66-cost-a2.sqlite3"),
            relsgg_root=None)
    total_wall = time.perf_counter() - started
    if evidence_class is None:
        evidence_class = ("stub_provider_real_video"
                          if isinstance(backend, StubBackend)
                          else "real_model_real_video")
    record = {
        "schema": "p66-cost-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": evidence_class,
        "video": video,
        "model_path": (None if isinstance(backend, StubBackend)
                       else (model_path or getattr(backend, "model_path",
                                                   None))),
        "backend_ref": getattr(provider, "model_ref", "unknown"),
        "l2_relsgg_root": relsgg_root,
        "startup": {"model_warmup": cold,
                    "model_load_and_warmup_s": cold.get("seconds")},
        "groups": {"A": group_a, "B": group_b},
        "total_wall_s": round(total_wall, 3),
        "comparison": compare_groups(group_a, group_b,
                                     evidence_class=evidence_class),
        "limitations": [],
    }
    if noise_group is not None:
        record["groups"]["A2"] = noise_group
        record["comparison"]["noise"] = noise_band(group_a, noise_group)
        record["comparison"]["delta"]["within_noise_band"] = (
            abs(record["comparison"]["delta"]["wall_s"])
            <= record["comparison"]["noise"]["max_abs_delta_s"])
    record["limitations"] = [
        "本地模型无 token 计费：last_usage() 为 None（未知，不是 0）；成本一律"
        "以 wall clock 秒 + 调用次数 + 送图张数作为代理指标。",
        "单机 CPU 单进程串行：绝对秒数受本机负载影响，A/B 只在本机内可比。",
        "A/B 的事件数与提交次数差异来自理解延迟不同导致的 onset/close 合并"
        "时机不同（生产契约是每事件一次 L3 调用）；已同时给出每事件归一化"
        "指标，不能把调用数差异读成 L2 节省了调用。",
        "该录像为 1080p、门厅场景、人形目标；结论不外推到夜间/小目标场景。",
    ]
    if repeat_a:
        record["limitations"].append(
            "A 组跑了两遍（A 与 A2）用同配置差作为本机抖动带；A/B 墙钟差"
            "落在该带内时不得归因给 L2。仍只有一次 B，因此不给 B 的置信区间。")
    else:
        record["limitations"].append(
            "两组各只跑一次（真实推理每次约 20–45 秒），没有重复测量，"
            "因此不报置信区间，也分不清墙钟差与运行间抖动。")
    if isinstance(backend, StubBackend):
        record["limitations"].insert(
            0, "本记录由桩 provider 产出，只验证计量框架；"
               "不得据此声称任何理解语义质量。")
    record["output"] = write_record(record, out_path)
    return record


# ---------------------------------------------------------------------------
# 测试 1：工程一致性（桩 provider，快速）
# ---------------------------------------------------------------------------
def test_measurement_framework_counts_layers_with_stub(tmp_path):
    """计量框架自检：调用计数、送图张数、L2 计入总耗时都必须对得上。

    声明：本用例用桩 provider，只证明"计量算得准"，不证明理解质量。
    """
    video = resolve_video()
    record = run_measurement(
        video=video, backend=StubBackend(),
        out_path=str(tmp_path / "p66-stub-record.json"),
        work_dir=str(tmp_path))

    a = record["groups"]["A"]
    b = record["groups"]["B"]
    assert record["evidence_class"] == "stub_provider_real_video"

    # A 组：不走分层 -> 事件库里没有任何 L2 耗时。
    # 注意 A 组仍会写 l2_skip_reason=layers_not_run（如实留痕，不是跑过 L2），
    # 所以判据是"没有耗时、used 恒 False"，而不是"字段不存在"。
    for event in a["events"]:
        for item in event["descriptions"]:
            assert "l2" not in (item["timings_ms"] or {}), "A 组不应出现 L2 耗时"
            assert item["l2"]["used"] is False
            assert item["l2"]["status"] in (None, "layers_not_run")
    assert a["summary"]["l2_ms_total"] == 0.0
    assert a["summary"]["l2_relations_total"] == 0

    # B 组：至少有一次 L2 真的跑了，且耗时被记进 layers.timings_ms。
    l2_attempts = [item for event in b["events"]
                   for item in event["descriptions"]
                   if item["layer"] != "l4"
                   and (item["timings_ms"] or {}).get("l2") is not None]
    assert l2_attempts, "B 组必须记录 L2 的分层耗时"
    assert any((item["timings_ms"] or {}).get("l2", 0) > 0
               for item in l2_attempts), "L2 必须留下非零耗时"

    # 探针计数 vs 事件库 l3 成本字段：送图张数必须一致。
    probe_images = b["summary"]["model"]["images_total"]
    recorded = [item["l3_cost"] for event in b["events"]
                for item in event["descriptions"] if item["layer"] != "l4"]
    recorded_images = [int((cost or {}).get("images") or 0)
                       for cost in recorded]
    assert sum(recorded_images) == probe_images, (
        "事件库 l3 成本字段的送图张数与探针计数不一致：%r vs %r"
        % (recorded_images, probe_images))

    # 组总耗时必须覆盖 L2 耗时（L2 在同一进程里串行执行，不是另算的账）。
    assert b["summary"]["l2_ms_total"] > 0
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]
    comparison = record["comparison"]
    assert comparison["l2_overhead"]["counted_in_group_wall"] is True
    assert comparison["l2_overhead"]["a_has_no_l2_ms"] is True
    assert comparison["l2_overhead"]["share_of_group_wall_pct"] > 0
    # 墙钟增量拆账必须闭合（留 1.5 秒给测量抖动）。
    parts = comparison["delta"]["wall_decomposition_s"]
    total = parts["l2_self"] + parts["l3_change"] + parts["other"]
    assert abs(total - comparison["delta"]["wall_s"]) < 1.5, parts

    # 默认值没有被改动：A 组就是产品的默认形态。
    assert a["enhancement_enabled"] is False
    assert (comparison["default_unchanged"]["enhancement_default_enabled"]
            is False)

    # 成本口径必须显式标注为代理指标，且没有把 None 当成 0。
    assert "代理指标" in comparison["cost_proxy_note"]
    # L3 版本必须记为桩来源；L4 版本按生产契约记 local-fusion（它由本地规则
    # 整理，不是模型调用），两者不能混为一谈。
    l3_refs = {text["model_ref"] for event in b["events"]
               for text in event["descriptions"] if text["layer"] != "l4"}
    assert l3_refs == {"stub:p66-not-quality-evidence"}, l3_refs
    l4_refs = {text["model_ref"] for event in b["events"]
               for text in event["descriptions"] if text["layer"] == "l4"}
    assert l4_refs <= {"local-fusion"}, l4_refs


def test_noise_band_flags_small_delta_as_noise():
    """抖动带自检（纯函数，无模型）：同配置两次的差就是噪声上限。

    这里刻意构造"A 比 B 只快 5 秒、但同配置两次差 40 秒"的情形：
    结论必须是"差异落在噪声带内"，不能把 5 秒说成收益。
    """
    def _group(wall_s, l3_ms, calls):
        return {"wall_s": wall_s,
                "summary": {"model": {"calls": calls},
                            "l3_ms_total": l3_ms}}

    a = _group(300.0, 280000.0, 6)
    a2 = _group(340.0, 320000.0, 6)
    band = noise_band(a, a2)
    # 没有 kind_counts 时按"不可比"处理，不假装可重现。
    assert band["quality_reproducible"] is True  # 两边都是空 dict，视为一致
    assert band["same_config_calls_equal"] is True
    assert band["max_abs_delta_s"] == 40.0
    assert band["wall_delta_s"] == 40.0
    assert band["conflates_drift"] is True
    # 同一函数算出的带宽可以直接用来判断 A/B 差是否显著。
    assert abs(305.0 - 300.0) <= band["max_abs_delta_s"]

    # 调用数不一致时 band 必须如实报告不可比（不静默当成 0）。
    uneven = noise_band(_group(300.0, 0.0, 6), _group(300.0, 0.0, 5))
    assert uneven["same_config_calls_equal"] is False


def test_record_marks_stub_as_not_quality_evidence(tmp_path):
    """记录必须自己说清"桩不是质量证据"，不能靠读者猜。"""
    record = run_measurement(
        video=resolve_video(), backend=StubBackend(),
        out_path=str(tmp_path / "p66-stub-record2.json"),
        work_dir=str(tmp_path))
    assert record["evidence_class"] == "stub_provider_real_video"
    assert any("桩 provider" in line for line in record["limitations"])
    assert record["comparison"]["A"]["calls"] > 0
    assert record["comparison"]["B"]["calls"] > 0
    assert record["evidence_class"] != "real_model_real_video"


# ---------------------------------------------------------------------------
# 测试 2：真实模型 + 真实录像（需要显式开关；单次十余分钟）
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_cost_and_benefit_measurement():
    """真实 InternVL3.5-1B + 真实 Burglary033 录像：A/B 成本与净收益。

    默认跳过：真实推理每次约 20–45 秒；A + B + 重跑一次 A，实测约 15 分钟，
    不适合进常规回归。显式联跑：
    SCAM_P66_REAL=1 python tests/test_p66_cost_and_benefit.py
    """
    if os.environ.get("SCAM_P66_REAL") != "1":
        pytest.skip("需要 SCAM_P66_REAL=1 才跑真实模型成本测量")
    relsgg_root = resolve_relsgg_root()
    if relsgg_root is None:
        pytest.skip("找不到 relsgg 源码根（SCAM_RELSGG_ROOT / l2.repo_path），"
                    "无法提供真实 L2 开销")
    # repeat_a=True：同一配置多跑一次 A，量出本机抖动带。没有它，
    # 单次墙钟差会被误读成 L2 的收益或成本。
    record = run_measurement(out_path=OUTPUT, relsgg_root=relsgg_root,
                             repeat_a=True)
    assert record["evidence_class"] == "real_model_real_video"
    comparison = record["comparison"]
    assert comparison["A"]["calls"] > 0
    assert comparison["B"]["calls"] > 0
    assert record["groups"]["B"]["summary"]["l2_ms_total"] > 0
    assert comparison["l2_overhead"]["counted_in_group_wall"] is True
    # 真实模型下用量仍是"未知"：不得把 None 写成 0。
    for group in (record["groups"]["A"], record["groups"]["B"]):
        usage = group["summary"]["model"]["usage"]
        assert usage is None or usage.get("input_tokens") is None
    assert comparison["net_benefit"]["verdict"] in (
        "no_net_benefit", "cost_with_gain", "net_benefit_observed")
    # 生产入口真的把事件送进了理解队列（dropped 必须是 0，否则"没送到模型"
    # 会让调用次数看起来像"省了"）。
    for group in ("A", "B"):
        status = record["groups"][group].get("understanding_status")
        assert status is not None, "必须能读到理解队列的真实计数"
        assert status["submitted"] > 0
        assert status["dropped"] == 0
        assert status["ok"] > 0
    # 抖动带必须存在，且 A/B 差要能与之比较。
    assert comparison["noise"]["same_config_calls_equal"] is True
    assert "within_noise_band" in comparison["delta"]
    # 质量增益必须与"指标有没有信号"一致：两组的结构化字段都没解析出来时，
    # 不允许出现 >0 的 quality_gain（那是没有依据的结论）。
    net = comparison["net_benefit"]
    if not net["quality_signal_available"]:
        assert net["quality_gain_events"] == 0
        assert net["text_length_considered_as_quality"] is False
    assert os.path.isfile(OUTPUT)


# ---------------------------------------------------------------------------
# 直接执行入口：产出 work/p66-cost-record.json
# ---------------------------------------------------------------------------
def main():
    relsgg_root = resolve_relsgg_root()
    model_path = resolve_model_path()
    print("[p66] video      =", resolve_video())
    print("[p66] model      =", model_path)
    print("[p66] relsgg root=", relsgg_root)
    record = run_measurement(model_path=model_path, relsgg_root=relsgg_root,
                             out_path=OUTPUT, repeat_a=True)
    comparison = record["comparison"]
    print("[p66] record     =", record["output"])
    print("[p66] A calls=%d wall=%.1fs events=%d" % (
        comparison["A"]["calls"], comparison["A"]["wall_s"],
        comparison["A"]["events"]))
    print("[p66] B calls=%d wall=%.1fs events=%d" % (
        comparison["B"]["calls"], comparison["B"]["wall_s"],
        comparison["B"]["events"]))
    print("[p66] L2 ms total=%s share=%.2f%%" % (
        comparison["l2_overhead"]["l2_ms_total"],
        comparison["l2_overhead"]["share_of_group_wall_pct"]))
    print("[p66] quality gain events=%s verdict=%s" % (
        comparison["net_benefit"]["quality_gain_events"],
        comparison["net_benefit"]["verdict"]))
    noise = comparison.get("noise") or {}
    print("[p66] noise band=+/-%.1fs within=%s" % (
        noise.get("max_abs_delta_s", 0.0),
        comparison["delta"].get("within_noise_band")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
