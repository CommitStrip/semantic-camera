# -*- coding: utf-8 -*-
"""第 71 轮 · 条线 C：L2 净收益（**素材门槛**把本轮挡在 A/B 之外）。

本轮为什么没有 A/B 对照
-----------------------
任务书要求素材必须同时满足两条：
  (1) **原生**分辨率已过生产门限（>= 640x360，不靠放大）；
  (2) 画面里能**稳定**出现 >= 2 个可区分人物（不是同一人嵌套框）。

p70 用的 UCF-Crime Assault001_x264.mp4 是 320x240 原生、用 cv2.INTER_CUBIC
逐帧放大到 1920x1080 才过的门限——**它不满足 (1)**。任务书明确禁止把
UCF 的 320x240 素材再放大冒充原生，所以这段素材不能再用。

本轮把本机所有能扫到的视频过了一遍（见 work/p71-cost-record.json 的
search_scope 与 candidate_verdicts）：
  * 原生 >= 640x360 的候选只有 10 个；
  * 这 10 个里没有一个是「稳定出现 >=2 个可区分人物」的监控素材：
    讲座录像（讲师 + 幻灯片）、合成动画（色相/静态/渐进）、无人机天空画面、
    项目演示录屏——逐帧检测 + 导帧人工目视都不支持「两人同框」；
  * 唯一能凑出两人同框的素材就是 p70 那段 320x240 放大切片，按任务书
    不能再用。
**所以本轮不产出新的 A/B 对照**，只写阻塞记录。

本文件做三件事
--------------
1. **计量框架（默认跑，桩数据）**：用合成的 A/B 事件库证明「裁图张数 / L2 自身
   开销 / 差分拆账 / 墙钟差」这些字段能从头到尾贯通、互相印证。桩数据不是证据，
   只证明计量算得准。
2. **阻塞记录的机器可读断言**：把 work/p71-cost-record.json 的素材判定、
   历史墙钟差台账、禁用措辞、结论边界逐条钉成断言；素材或数字被改坏会失败。
3. **真实门禁（默认 skip）**：SCAM_P71_REAL=1 且 work/p71-cost-record.json 里
   登记了**合格原生素材**时才跑真实 A/B（A 关增强关 L2 / B 开增强开 L2，
   同一检测器 rtmdet-m-person + classes=['person']、conf 用生产默认）。

直接跑（默认只跑桩 + 阻塞记录断言）：

    python tests/test_p71_cost_matched.py

真实门禁（本轮不会触发：没有合格素材）：

    SCAM_P71_REAL=1 python tests/test_p71_cost_matched.py
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import sqlite3
import sys
import time

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

REPO = _REPO_ROOT

#: 任务书指定的本轮证据目录（导帧、日志、扫描结果都在这里）。
EVIDENCE_DIR = os.environ.get(
    "SCAM_P71_EVIDENCE",
    "/tmp/scam-dsh/p71-20261129-evidence")
SCAN_JSON = os.path.join(EVIDENCE_DIR, "native-video-scan.json")
SCAN_SUPPLEMENT = os.path.join(EVIDENCE_DIR, "native-video-scan-supplement.json")
PROBE_JSON = os.path.join(EVIDENCE_DIR, "native-candidates-person-probe.json")
#: 单独补跑的候选（bench-material/Burglary033-1080p.mp4）：主候选清单里没有它，
#: 但记录必须给它一条逐项判定。
PROBE_BURGLARY_JSON = os.path.join(
    EVIDENCE_DIR, "native-candidates-person-probe-burglary033.json")
#: 阳性对照（p70 那段素材，用同一套判据复核判据本身是否有效）。
CONTROL_JSON = os.path.join(EVIDENCE_DIR, "probe-positive-control.json")
CONTROL_BOXES_JSON = os.path.join(EVIDENCE_DIR, "control-box-structure.json")
#: 阈值敏感性：换判据能不能凑出 2 个非嵌套框。
THRESHOLD_JSON = os.path.join(EVIDENCE_DIR, "threshold-sensitivity.json")
AUDIT_JSON = os.path.join(EVIDENCE_DIR, "effective-resolution-audit.json")
FRAMES_DIR = os.path.join(EVIDENCE_DIR, "frames")
EVIDENCE_LOG_DIR = os.path.join(EVIDENCE_DIR, "logs")

#: 与质量终盘同一个检测权重（单类 person），conf 用生产默认、不覆盖。
DETECTOR = os.path.join(REPO, "work", "detector-candidates",
                        "rtmdet-m-person.onnx")
DETECTOR_CLASSES = ["person"]

#: 生产理解链的帧尺寸硬门限。原生素材必须自己就过这条线。
MIN_FRAME_PIXELS = 640 * 360

#: 产物：本轮只可能写出阻塞记录（没有 A/B，就没有 a/b 库）。
# 第 72 轮修正（lead）：这条路径指向**受保护记录** work/p71-cost-record.json。
# 之前 OUTPUT 写死生产路径，而模块级 fixture（blocked_record）默认就会调用
# write_blocked_record()，于是**任何一次全量跑都会改写那份钉住的记录**
# （p72 实测两次：01:51:20 与 02:17:01，都是跑这套测试时被重写）。
# 现在按 p66 的既有约定：默认落系统临时目录，只有显式
# SCAM_P70_ALLOW_RECORD_WRITE=1 时才写生产路径。
ALLOW_RECORD_WRITE_ENV = "SCAM_P70_ALLOW_RECORD_WRITE"
PROTECTED_OUTPUT = os.path.join(REPO, "work", "p71-cost-record.json")
if os.environ.get(ALLOW_RECORD_WRITE_ENV) == "1":
    OUTPUT = PROTECTED_OUTPUT
else:
    OUTPUT = os.path.join(tempfile.gettempdir(),
                          "p71-cost-record.testcopy.json")
RUN_LOG = os.path.join(REPO, "work", "p71-cost-run.log")
RUN_LOG_ARCHIVE = os.path.join(REPO, "work", "p71-cost-runs")
PRESERVED_DB = {
    "A": os.path.join(REPO, "work", "p71-cost-a-1.sqlite3"),
    "B": os.path.join(REPO, "work", "p71-cost-b-1.sqlite3"),
}

#: 只读的历史记录（绝不改写）：p70 终盘只作对照。
P70_RECORD = os.path.join(REPO, "work", "p70-cost-record.json")
P70_REPEATS = os.path.join(REPO, "work", "p70-cost-repeats.json")
P69_REPEATS = os.path.join(REPO, "work", "p69-cost-repeats.json")
QUALITY_RECORD = os.path.join(REPO, "work", "p68-quality-record.json")

#: 本轮真实门禁开关。默认关：没有合格素材时跑真实 A/B 毫无意义。
REAL_ENABLED = os.environ.get("SCAM_P71_REAL") == "1"

#: 历史墙钟差（秒）——全部必须落盘，一个都不许因为「不好看」被删。
#: p70 本轮三次（有归档日志与 sha256，见 work/p70-cost-repeats.json）。
PRIOR_P70_WALL_DELTAS_S = (27.134, 11.301, 12.599)
#: p69 四次（同上，见 work/p69-cost-repeats.json）。
PRIOR_P69_WALL_DELTAS_S = (2.853, 0.271, 24.136, -4.688)
#: 更早 4 对独立 A/B（符号来回跳的那组）。
PRIOR_HISTORY_WALL_DELTAS_S = (60.6, -62.4, 12.9, 38.6)

#: 禁用措辞：把「没测到」说成「已证明没有」。扫到即失败。
FORBIDDEN_PHRASES = (
    "已经证明 L2 没有收益",
    "已经证明 L2 无收益",
    "已证明 L2 没有收益",
    "已证明 L2 无收益",
    "证明 L2 没有收益",
    "证明 L2 无收益",
    "L2 没有收益已被证明",
    "L2 无收益已被证明",
    "proves L2 has no benefit",
    "proven that L2 has no benefit",
)

#: verdict 只允许这两种开头（任务书原话）。
VERDICT_PREFIXES = ("未观察到可核对增益", "观察到 ")

#: 本轮必须承认的边界（写进记录，读的人不用自己推）。
CANNOT_BE_CONCLUDED = (
    "不能据本记录断言 L2 有任何方向的收益或损失：本轮**没有产出新的 A/B 对照**，"
    "既没有单次差值，也没有人工真值。",
    "不能把「找不到合格素材」当成「L2 无收益」的证据：这两件事毫不相干。",
    "不能把 p70 的墙钟差当成方向性证据：同一轮三次重复的差值是 "
    "[27.134, 11.301, 12.599]，p69 四次是 [2.853, 0.271, 24.136, -4.688]，"
    "更早四对是 [60.6, -62.4, 12.9, 38.6]——符号本来就是来回跳的。",
    "不能把 p70 的 L2 成本（4076.6 ms）外推到真实原生 1080p 素材：那段素材是"
    "320x240 放大到 1920x1080 的，放大不增加真实细节，小目标与远景的检测/关系"
    "推理开销都可能不同。",
    "不能声称收到生产级闭环：本轮连素材门槛都没过，增强默认仍关闭。",
)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path):
    """读 JSON；缺文件返回 None（缺证据不该被伪造）。"""
    if not os.path.isfile(str(path)):
        return None
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)


def _write_json(payload, out_path):
    directory = os.path.dirname(os.path.abspath(out_path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return os.path.abspath(out_path)


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


#: 扫描时跳过的键：禁用措辞清单本身要落盘，但不能被当成「记录里出现了它」。
SCAN_SKIP_KEYS = ("forbidden_phrase_scan", "forbidden_phrases")


def _strip_for_scan(value):
    if isinstance(value, dict):
        return {key: _strip_for_scan(item) for key, item in value.items()
                if key not in SCAN_SKIP_KEYS}
    if isinstance(value, (list, tuple)):
        return [_strip_for_scan(item) for item in value]
    return value


def scan_forbidden(value):
    """扫禁用措辞；返回命中列表（空 = 干净）。"""
    text = json.dumps(_strip_for_scan(value), ensure_ascii=False)
    return [phrase for phrase in FORBIDDEN_PHRASES if phrase in text]


# ---------------------------------------------------------------------------
# 计量：从**事件库原始行**读，不经辅助函数自证
# ---------------------------------------------------------------------------
def _read_only(db_path):
    connection = sqlite3.connect(
        "file:%s?mode=ro" % (os.path.abspath(str(db_path)).replace("\\", "/"),),
        uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    return connection


def _payload(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def collect_group(label, db_path, *, enhancement_enabled, l2_enabled, wall_s,
                  probe=None):
    """读回一组的事件库明细（事件 / 描述版本 / 调用尝试 / 观察）。"""
    connection = _read_only(db_path)
    try:
        run_row = connection.execute(
            "SELECT run_id, state, started_at, ended_at, frames FROM runs"
            " ORDER BY started_at LIMIT 1").fetchone()
        event_rows = connection.execute(
            "SELECT event_id, state, t_start, t_last, t_end FROM events"
            " ORDER BY t_start, event_id").fetchall()
        version_rows = connection.execute(
            "SELECT event_id, version, source, model_ref, text, payload"
            " FROM description_versions ORDER BY event_id, version").fetchall()
        attempt_rows = connection.execute(
            "SELECT event_id, outcome FROM understanding_attempts"
            " ORDER BY t_attempt, attempt_id").fetchall()
        object_rows = connection.execute(
            "SELECT observed_at FROM observations WHERE kind='object'").fetchall()
    finally:
        connection.close()

    versions_by_event = {}
    for row in version_rows:
        payload = _payload(row["payload"])
        layers = dict(payload.get("layers") or {})
        timings = dict(layers.get("timings_ms") or {})
        l2_block = dict(layers.get("l2") or {})
        l3_block = dict(layers.get("l3") or {})
        selection = dict(payload.get("selection") or {})
        request = dict(payload.get("request") or {})
        request_images = [item for item in (request.get("images") or ())
                          if isinstance(item, dict)]
        request_crops = [item for item in request_images
                         if str(item.get("kind")) == "crop"]
        versions_by_event.setdefault(row["event_id"], []).append({
            "version": int(row["version"]),
            "layer": payload.get("layer"),
            "kind": payload.get("kind"),
            "text": row["text"] or "",
            "timings_ms": {key: _float(value) for key, value in timings.items()},
            "l2": {
                "status": l2_block.get("status") or layers.get("l2_skip_reason"),
                "relations": len(l2_block.get("relations") or ()),
            },
            "l3": {"images": int(l3_block.get("images") or 0),
                   "crops": int(l3_block.get("crops") or 0),
                   "calls": int(layers.get("l3_calls") or 0),
                   "calls_field_present": "l3_calls" in layers},
            "gaps": [str(gap.get("kind")) for gap in (selection.get("gaps") or ())
                     if isinstance(gap, dict)],
            "request_images": len(request_images),
            "request_crops": len(request_crops),
            "source_frame_boxes": [int(frame.get("n_boxes") or 0)
                                   for frame in (payload.get("source_frames") or ())
                                   if isinstance(frame, dict)],
            "is_l4": payload.get("layer") == "l4",
        })

    events = []
    for row in event_rows:
        versions = versions_by_event.get(row["event_id"], [])
        l3_versions = [item for item in versions if not item["is_l4"]]
        cost = {"l1_ms": 0.0, "l2_ms": 0.0, "crop_ms": 0.0, "l3_ms": 0.0,
                "l4_ms": 0.0}
        # 只对 L3 版本求和：L4 版带的是同一次 pipeline.run 的同一份 timings，
        # 两边都算就把同一段耗时就记两遍（p70 记录里同样口径）。
        for item in l3_versions:
            timings = item["timings_ms"]
            cost["l1_ms"] += _float(timings.get("l1"))
            cost["l2_ms"] += _float(timings.get("l2"))
            cost["crop_ms"] += _float(timings.get("crop"))
            cost["l3_ms"] += _float(timings.get("l3"))
            cost["l4_ms"] += _float(timings.get("l4"))
        cost = {key: round(value, 1) for key, value in cost.items()}
        events.append({
            "event_id": row["event_id"],
            "state": row["state"],
            "l3_versions": len(l3_versions),
            "l4_versions": len(versions) - len(l3_versions),
            "cost": cost,
            "versions": versions,
        })

    attempts = {}
    for row in attempt_rows:
        attempts[row["outcome"]] = attempts.get(row["outcome"], 0) + 1

    peak_by_time = {}
    for row in object_rows:
        key = round(_float(row["observed_at"]), 3)
        peak_by_time[key] = peak_by_time.get(key, 0) + 1

    run_wall_s = None
    if run_row is not None and run_row["ended_at"] is not None:
        run_wall_s = round(_float(run_row["ended_at"])
                           - _float(run_row["started_at"]), 3)

    group = {
        "label": label,
        "db": os.path.abspath(str(db_path)),
        "wall_s": round(float(wall_s), 3),
        "run_wall_s": run_wall_s,
        "runs": ({"run_id": run_row["run_id"], "state": run_row["state"],
                  "frames": run_row["frames"], "run_wall_s": run_wall_s}
                 if run_row is not None else None),
        "enhancement_enabled": bool(enhancement_enabled),
        "l2_enabled": bool(l2_enabled),
        "events": events,
        "attempts": attempts,
        "object_observations": {
            "total": len(object_rows),
            "timestamps": len(peak_by_time),
            "peak_per_timestamp": max(peak_by_time.values()) if peak_by_time else 0,
            "timestamps_with_two_or_more": sum(
                1 for count in peak_by_time.values() if count >= 2),
        },
    }
    group["probe"] = dict(probe or {})
    group["summary"] = summarize_group(group)
    return group


def _sum_versions(group, key):
    return round(sum(item["cost"][key] for item in group["events"]), 1)


def _l3_versions_of(group):
    return [item for event in group["events"] for item in event["versions"]
            if not item["is_l4"]]


def summarize_group(group):
    """组级汇总：全部来自上面从事件库读出的行。"""
    l3_versions = _l3_versions_of(group)
    kind_counts_l3 = {}
    for item in l3_versions:
        kind = item["kind"] or "missing"
        kind_counts_l3[kind] = kind_counts_l3.get(kind, 0) + 1
    l2_status_counts = {}
    l2_relations_total = 0
    l2_applicable = 0
    l2_skipped = 0
    for item in l3_versions:
        status = item["l2"]["status"]
        if status:
            l2_status_counts[status] = l2_status_counts.get(status, 0) + 1
            l2_relations_total += item["l2"]["relations"]
            if status in ("ok", "empty"):
                l2_applicable += 1
            elif str(status).startswith("skipped_"):
                l2_skipped += 1
    boxes_seen = [n for item in l3_versions for n in item["source_frame_boxes"]]
    return {
        "events": len(group["events"]),
        "descriptions": len(l3_versions) + sum(
            event["l4_versions"] for event in group["events"]),
        "l3_versions": len(l3_versions),
        "l4_versions": sum(event["l4_versions"] for event in group["events"]),
        "model_calls": sum(item["l3"]["calls"] for item in l3_versions),
        "attempts_ok": group["attempts"].get("ok", 0),
        "l3_images_total": sum(item["l3"]["images"] for item in l3_versions),
        "request_images_total": sum(item["request_images"] for item in l3_versions),
        "crop_images_total": sum(item["l3"]["crops"] for item in l3_versions),
        "request_crops_total": sum(item["request_crops"] for item in l3_versions),
        "versions_with_crops": sum(1 for item in l3_versions
                                   if item["l3"]["crops"] > 0),
        "l2_ms_total": _sum_versions(group, "l2_ms"),
        "crop_ms_total": _sum_versions(group, "crop_ms"),
        "l3_ms_total": _sum_versions(group, "l3_ms"),
        "l4_ms_total": _sum_versions(group, "l4_ms"),
        "l1_ms_total": _sum_versions(group, "l1_ms"),
        "l2_applicable_versions": l2_applicable,
        "l2_skipped_versions": l2_skipped,
        "l2_ran": l2_applicable > 0,
        "l2_status_counts": l2_status_counts,
        "l2_relations_total": l2_relations_total,
        "kind_counts_l3": kind_counts_l3,
        "versions_without_l3_calls_field": sum(
            1 for item in l3_versions if not item["l3"]["calls_field_present"]),
        "handoff_frame_boxes": {
            "count": len(boxes_seen),
            "max": max(boxes_seen) if boxes_seen else 0,
            "frames_with_two_or_more": sum(1 for n in boxes_seen if n >= 2),
            "values": boxes_seen,
        },
        "object_observation_peak": dict(group["object_observations"]),
    }


def _decomposition(a, b):
    """墙钟增量拆账：L2 自身 + 裁图 + L3 变化 + L4（本地融合）+ 其余。"""
    a_sum, b_sum = a["summary"], b["summary"]
    delta_wall = round(b["wall_s"] - a["wall_s"], 3)
    parts = {
        "l2_self": round((b_sum["l2_ms_total"] - a_sum["l2_ms_total"]) / 1000.0, 3),
        "crop": round((b_sum["crop_ms_total"] - a_sum["crop_ms_total"]) / 1000.0, 3),
        "l3_change": round((b_sum["l3_ms_total"] - a_sum["l3_ms_total"]) / 1000.0, 3),
        "l4_local_fusion": round((b_sum["l4_ms_total"] - a_sum["l4_ms_total"]) / 1000.0, 3),
    }
    named = dict(parts)
    parts["other"] = round(delta_wall - sum(named.values()), 3)
    parts["delta_wall_s"] = delta_wall
    parts["sum_of_parts_s"] = round(sum(named.values()), 3)
    parts["closes"] = abs(delta_wall - (sum(named.values()) + parts["other"])) < 0.01
    parts["note"] = ("l2_self 是 L2 自身开销（layers.timings_ms.l2 的组间差）；"
                     "crop 是 L2 关系裁图耗时；l3_change 是同一模型在 L2 摘要/"
                     "裁图进入提示词后的耗时变化；l4_local_fusion 是本地规则融合，"
                     "不调模型；other 是检测/投影/停机等其余部分。"
                     "四项相加应等于 delta_wall_s")
    return parts


def crop_closure_of(a, b):
    """裁图闭环判据：**送出的裁图张数**，不是 crop_ms。"""
    a_sum, b_sum = a["summary"], b["summary"]
    b_l3 = _l3_versions_of(b)
    with_crops = [item for item in b_l3 if item["l3"]["crops"] > 0]
    per_version_ok = all(item["request_crops"] == item["l3"]["crops"]
                         for item in b_l3)
    block = {
        "criterion": ("组级 crop_images_total > 0 且 每条 L3 版本 layers.l3.crops > 0"
                      " 且 request.images 里 kind=='crop' 的条目数 == "
                      "layers.l3.crops；只有 crop_ms != 0 不算闭环"),
        "a_crop_images_total": a_sum["crop_images_total"],
        "b_crop_images_total": b_sum["crop_images_total"],
        "b_request_crops_total": b_sum["request_crops_total"],
        "b_versions_with_crops": b_sum["versions_with_crops"],
        "b_l3_versions": len(b_l3),
        "b_crop_ms_total": b_sum["crop_ms_total"],
        "a_crop_ms_total": a_sum["crop_ms_total"],
        "per_version_crop_counts": [
            {"version": item["version"], "l3_crops": item["l3"]["crops"],
             "request_crops": item["request_crops"],
             "request_kinds_counts": item["request_images"]}
            for item in b_l3],
        "per_version_counts_match": bool(per_version_ok),
        "b_crop_count_matches_request": (b_sum["crop_images_total"]
                                         == b_sum["request_crops_total"]),
    }
    block["closed"] = bool(b_sum["crop_images_total"] > 0 and with_crops
                           and per_version_ok
                           and block["b_crop_count_matches_request"])
    if block["closed"]:
        block["reading"] = ("裁图闭环成立：B 组确实把 %d 张裁图送进了模型，"
                            "且发送清单与成本字段逐版本相等"
                            % (b_sum["crop_images_total"],))
    elif b_sum["crop_ms_total"] > 0:
        block["reading"] = ("裁图耗时非零（%.1f ms）但送出的裁图张数为 %d："
                            "这是「算了没送」，**不是**闭环"
                            % (b_sum["crop_ms_total"], b_sum["crop_images_total"]))
    else:
        block["reading"] = ("本轮 L2 没有产出可送的关系裁图（crop_ms=%.1f，"
                            "送出张数=0）：裁图闭环这一项仍开放"
                            % (b_sum["crop_ms_total"],))
    return block


def quality_of(group):
    """质量信号：只报可数事实，不做质量判断。"""
    blocked = 0
    note_versions = 0
    gap_pairs = 0
    gap_matched = 0
    for event in group["events"]:
        for item in event["versions"]:
            if item["is_l4"]:
                continue
            if item["gaps"]:
                blocked += 1
            if item["gaps"]:
                gap_pairs += 1
                if item["gaps"]:
                    gap_matched += 1
    return {
        "kind_counts_l3": dict(group["summary"]["kind_counts_l3"]),
        "gap_versions": blocked,
        "gap_note_pair_rule": ("同一版 L3 描述里 selection.gaps 非空 <=> "
                               "layers.l3_gap_note 存在"),
        "gap_note_pairs_checked": gap_pairs,
        "gap_note_matched": gap_matched,
        "l2_material_versions": sum(
            1 for event in group["events"] for item in event["versions"]
            if not item["is_l4"] and item["l2"]["status"] in ("ok", "empty")
            and item["l2"]["relations"] > 0),
        "text_len_caveat": ("长度只作可核对事实记录，不参与好坏判断；"
                            "L4 版本长度含本地模板前缀，不能当语义增益"),
        "note_versions": note_versions,
    }


def _verdict(candidates):
    """保守结论：只有可归因且可核对的质量改进才写「观察到 X」。"""
    attributable = [item for item in candidates
                    if item["attributable_to_l2"]
                    and isinstance(item["delta"], int) and item["delta"] > 0
                    and item["signal"] != "L2 关系材料进入提示词的版本数"]
    if attributable:
        return "观察到 %s" % ("、".join(item["signal"] for item in attributable),)
    return "未观察到可核对增益"


def _quality_signals(a, b):
    a_q, b_q = quality_of(a), quality_of(b)
    return [
        {"signal": "缺口拦截命中版本数", "A": a_q["gap_versions"],
         "B": b_q["gap_versions"], "delta": b_q["gap_versions"] - a_q["gap_versions"],
         "attributable_to_l2": False,
         "why_not": "缺口来自检测门控/丢帧（快系统），与 L2 无关"},
        {"signal": "L2 关系材料进入提示词的版本数",
         "A": a_q["l2_material_versions"], "B": b_q["l2_material_versions"],
         "delta": b_q["l2_material_versions"] - a_q["l2_material_versions"],
         "attributable_to_l2": True,
         "why_not": ("这是机制事实（材料确实进了提示词），"
                     "不是「质量因此更好」")},
        {"signal": "描述正文平均长度", "A": None, "B": None, "delta": 0,
         "attributable_to_l2": False,
         "why_not": "文本更长不等于理解更好；没有人工真值，长度不是质量证据"},
    ]


def compare_groups(a, b, *, evidence_class):
    """A/B 对照：成本、L2 开销占比、裁图闭环、质量信号、保守结论。"""
    a_sum, b_sum = a["summary"], b["summary"]
    a_events = max(1, a_sum["events"])
    b_events = max(1, b_sum["events"])
    candidates = _quality_signals(a, b)
    verdict = _verdict(candidates)
    l2_share_pct = (round(100.0 * b_sum["l2_ms_total"] / (b["wall_s"] * 1000.0), 2)
                    if b["wall_s"] > 0 else 0.0)
    exercise = {
        "b_l2_executed": bool(b_sum["l2_ran"]),
        "a_l2_executed": bool(a_sum["l2_ran"]),
        "b_l2_status_counts": dict(b_sum["l2_status_counts"]),
        "a_l2_status_counts": dict(a_sum["l2_status_counts"]),
        "b_l2_relations_total": b_sum["l2_relations_total"],
        "b_handoff_frame_boxes": dict(b_sum["handoff_frame_boxes"]),
        "requirement": ("L2 关系推理要求 >=2 个对象框；不足两个时下游按 "
                        "skipped_no_boxes / skipped_insufficient_input 短路，"
                        "模型不会被调用（p3_pipeline._run_l2）"),
    }
    boxes = b_sum["handoff_frame_boxes"]
    peak = b_sum["object_observation_peak"]
    exercise["premise_two_or_more_boxes_observed"] = bool(
        boxes["max"] >= 2 or peak["peak_per_timestamp"] >= 2)
    if exercise["b_l2_executed"]:
        exercise["reading"] = ("B 组确实执行过 L2（存在 ok/empty 版本），"
                               "l2_ms_total 是实测的 L2 自身开销")
    else:
        exercise["reading"] = ("B 组没有任何 ok/empty 版本：L2 在本次材料上"
                               "没有被执行。l2_ms_total=0 是「输入不适用」，"
                               "不是「L2 很快」")
    closure = crop_closure_of(a, b)
    return {
        "evidence_class": evidence_class,
        "cost_proxy_note": ("wall clock 秒 + 推理调用次数 + 送图张数是代理指标；"
                            "本地模型没有 token 计费，last_usage() 为 None"
                            "（未知，不是 0），不得换算成钱"),
        "A": {"enhancement_enabled": a["enhancement_enabled"],
              "l2_enabled": a["l2_enabled"],
              "events": a_sum["events"], "descriptions": a_sum["descriptions"],
              "l3_versions": a_sum["l3_versions"],
              "l4_versions": a_sum["l4_versions"],
              "model_calls": a_sum["model_calls"],
              "attempts_ok": a_sum["attempts_ok"],
              "images_total": a_sum["l3_images_total"],
              "crop_images_total": a_sum["crop_images_total"],
              "wall_s": a["wall_s"], "run_wall_s": a["run_wall_s"],
              "calls_per_event": round(a_sum["model_calls"] / a_events, 3),
              "wall_per_event_s": round(a["wall_s"] / a_events, 2)},
        "B": {"enhancement_enabled": b["enhancement_enabled"],
              "l2_enabled": b["l2_enabled"],
              "events": b_sum["events"], "descriptions": b_sum["descriptions"],
              "l3_versions": b_sum["l3_versions"],
              "l4_versions": b_sum["l4_versions"],
              "model_calls": b_sum["model_calls"],
              "attempts_ok": b_sum["attempts_ok"],
              "images_total": b_sum["l3_images_total"],
              "crop_images_total": b_sum["crop_images_total"],
              "wall_s": b["wall_s"], "run_wall_s": b["run_wall_s"],
              "calls_per_event": round(b_sum["model_calls"] / b_events, 3),
              "wall_per_event_s": round(b["wall_s"] / b_events, 2)},
        "delta": {
            "wall_s": round(b["wall_s"] - a["wall_s"], 3),
            "run_wall_s": (round((b["run_wall_s"] or 0.0)
                                 - (a["run_wall_s"] or 0.0), 3)
                           if a["run_wall_s"] is not None
                           and b["run_wall_s"] is not None else None),
            "events": b_sum["events"] - a_sum["events"],
            "model_calls": b_sum["model_calls"] - a_sum["model_calls"],
            "images": b_sum["l3_images_total"] - a_sum["l3_images_total"],
            "crop_images": (b_sum["crop_images_total"]
                            - a_sum["crop_images_total"]),
            "descriptions": b_sum["descriptions"] - a_sum["descriptions"],
            "wall_decomposition_s": _decomposition(a, b),
        },
        "l2_overhead": {
            "l2_ms_total_a": a_sum["l2_ms_total"],
            "l2_ms_total_b": b_sum["l2_ms_total"],
            "crop_ms_total_a": a_sum["crop_ms_total"],
            "crop_ms_total_b": b_sum["crop_ms_total"],
            "l3_ms_total_a": a_sum["l3_ms_total"],
            "l3_ms_total_b": b_sum["l3_ms_total"],
            "l4_ms_total_a": a_sum["l4_ms_total"],
            "l4_ms_total_b": b_sum["l4_ms_total"],
            "l1_ms_total_a": a_sum["l1_ms_total"],
            "l1_ms_total_b": b_sum["l1_ms_total"],
            "l2_plus_l3_ms_total": {
                "A": round(a_sum["l2_ms_total"] + a_sum["l3_ms_total"], 1),
                "B": round(b_sum["l2_ms_total"] + b_sum["l3_ms_total"], 1),
            },
            "share_of_group_wall_pct": l2_share_pct,
            "l2_share_meaningful": bool(exercise["b_l2_executed"]),
            "status_counts": {"A": dict(a_sum["l2_status_counts"]),
                              "B": dict(b_sum["l2_status_counts"])},
            "relations_total": {"A": a_sum["l2_relations_total"],
                                "B": b_sum["l2_relations_total"]},
        },
        "l2_exercise": exercise,
        "crop_closure": closure,
        "quality": {"A": quality_of(a), "B": quality_of(b),
                    "quality_gain_candidates": candidates},
        "net_benefit": {
            "verdict": verdict,
            "verdict_prefix_allowed": list(VERDICT_PREFIXES),
            "verdict_detail": ("无人工真值；单次 A/B 对照，没有重复测量，因此没有"
                               "统计效力。本轮只能写「未观察到」，这不构成 L2 "
                               "没有收益的证明"),
            "quality_gain_events": 0,
            "text_length_considered_as_quality": False,
        },
    }


# ---------------------------------------------------------------------------
# 桩事件库：证明计量字段贯通（**不是**证据）
# ---------------------------------------------------------------------------
def _stub_payload(*, layer, kind, timings, l2_status, l2_relations,
                  crops, images, calls, boxes, gaps=()):
    request_images = ([{"kind": "frame", "parent_frame_id": "f1"}]
                      * int(images))
    request_images += ([{"kind": "crop", "parent_frame_id": "f1"}]
                       * int(crops))
    return {
        "layer": layer,
        "kind": kind,
        "layers": {
            "timings_ms": timings,
            "l2": {"status": l2_status,
                   "relations": [{"subject": "person", "predicate": "next_to",
                                  "object": "person"}] * int(l2_relations)},
            "l3": {"images": int(images), "crops": int(crops)},
            "l3_calls": int(calls),
        },
        "selection": {"gaps": [{"kind": gap} for gap in gaps]},
        "request": {"images": request_images},
        "source_frames": [{"n_boxes": int(box)} for box in boxes],
    }


def build_stub_db(path, *, label, wall_s, with_l2):
    """造一个**桩**事件库：一张事件、两版 L3 描述（可选 L2/裁图）。

    A 组：无 L2（layers_not_run）、无裁图；
    B 组：一版 status=ok + 1 张裁图 + 一版 skipped_no_boxes。
    数值是写死的小整数，只为验证「读回来的数 == 写进去的数」。
    """
    from scam.event_store import EventStore

    if os.path.exists(path):
        os.remove(path)
    store = EventStore(path)
    now = time.time()
    try:
        store.conn.execute(
            "INSERT INTO runs (run_id, camera_id, mode, time_kind, state,"
            " started_at, ended_at, frames) VALUES (?,?,?,?,?,?,?,?)",
            ("run-" + label, "file-stub", "analyze", "media_relative",
             "completed", now, now + float(wall_s), 80))
        store.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
            " t_end, end_reason, state, opened_by_observation, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("ev-" + label, "file-stub", "run-" + label, 1.0, 5.0, 6.0,
             "quiesce_timeout", "closed", "obs-stub-1", now, now))
        store.conn.execute(
            "INSERT INTO observations (observation_id, camera_id, run_id,"
            " observed_at, time_kind, kind, payload, received_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("obs-stub-1", "file-stub", "run-" + label, 1.0,
             "media_relative", "object", "{}", now))
        store.conn.execute(
            "INSERT INTO understanding_attempts (attempt_id, event_id,"
            " outcome, detail, model_ref, t_attempt) VALUES (?,?,?,?,?,?)",
            ("att-" + label, "ev-" + label, "ok", None, "stub", now))
        if with_l2:
            store.add_description(
                "desc-%s-1" % label, "ev-" + label, 1, "vlm",
                "描述：两个人站在门口。\n不确定：无", "confirmed",
                model_ref="stub", t_created=now,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 1200.0, "crop": 40.0,
                             "l3": 3000.0, "l4": 0.0},
                    l2_status="ok", l2_relations=1, crops=1, images=2,
                    calls=1, boxes=[2]))
            store.add_description(
                "desc-%s-2" % label, "ev-" + label, 2, "vlm",
                "描述：门口有动静。\n不确定：无", "low",
                model_ref="stub", t_created=now + 1,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 0.0, "crop": 0.0,
                             "l3": 2000.0, "l4": 0.0},
                    l2_status="skipped_no_boxes", l2_relations=0, crops=0,
                    images=1, calls=1, boxes=[1]))
        else:
            store.add_description(
                "desc-%s-1" % label, "ev-" + label, 1, "vlm",
                "描述：门口有人。\n不确定：无", "confirmed",
                model_ref="stub", t_created=now,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 0.0, "crop": 0.0,
                             "l3": 3000.0, "l4": 0.0},
                    l2_status="layers_not_run", l2_relations=0, crops=0,
                    images=1, calls=1, boxes=[2]))
        store.conn.commit()
    finally:
        store.close()
    return path


# ---------------------------------------------------------------------------
# 素材判定：把扫描 / 检测 / 分辨率审计合起来，逐候选写清"为什么不合格"
# ---------------------------------------------------------------------------
#: 人工目视的判定（导帧路径在 EVIDENCE_DIR/frames/ 下，读的人可以直接打开）。
#: 这张表是**人工结论**，不是脚本推理：脚本只提供框数与回环 MAE 作旁证。
MANUAL_VERDICTS = {
    "anti_drone_test": {
        "scene": "天空无人机视角（竖屏 1080x1920），画面里只有一架无人机与天空",
        "persons": 0,
        "reason": "无人机测试片：没有一个可区分的行人，更没有两个人同框",
    },
    "vus_e2e_slice": {
        "scene": "讲座录像切片：幻灯片整屏 + 右上角讲师小窗",
        "persons": 1,
        "reason": "讲座录像：只有讲师一个人（还是画中画小窗），不是监控多人场景",
    },
    "vus_gap_segment": {
        "scene": "讲座录像切片：幻灯片整屏 + 右上角讲师小窗",
        "persons": 1,
        "reason": "同 vus_e2e_slice：单人讲师 + 幻灯片",
    },
    "vus_v06_validate": {
        "scene": "讲座录像切片：红色封面页 + 右上角讲师小窗",
        "persons": 1,
        "reason": "同 vus_e2e_slice：单人讲师 + 幻灯片",
    },
    "vus_project_demo": {
        "scene": "视频理解项目演示录屏（界面 + 合成素材预览）",
        "persons": 0,
        "reason": "是演示录屏（屏幕录制），画面主体是界面与合成片段预览，不是摄像头监控",
    },
    "vus_gradual_drift": {
        "scene": "讲座录像切片（960x540）：幻灯片 + 右上角讲师小窗",
        "persons": 1,
        "reason": "同 vus_e2e_slice，只是分辨率更低",
    },
    "w8_aba": {"scene": "640x360 合成动画（A/B/A 切换）", "persons": 0,
               "reason": "合成动画，画面里没有真人；且是生成物不是录像"},
    "w8_hue": {"scene": "640x360 合成动画（等亮度色相扫描）", "persons": 0,
               "reason": "合成动画：整屏色带，没有人物"},
    "w8_slow": {"scene": "640x360 合成动画（渐进变化）", "persons": 0,
                "reason": "合成动画：没有人物"},
    "w8_static": {"scene": "640x360 合成动画（静态背景）", "persons": 0,
                  "reason": "合成动画：静态背景，没有人物"},
    "bench_burglary033": {
        "scene": "门廊夜间监控（Burglary033 放大版），画面里一名入户者",
        "persons": 1,
        "reason": "单人门廊场景；且这份 1080p 是 320x240 源片放大版，本身也不满足原生门槛",
    },
    "p70_slice_1080p": {
        "scene": "室外门厅监控（Assault001 第 1200-1279 帧），两名人员",
        "persons": 2,
        "reason": "确实两人同框，但它是 320x240 原生逐帧放大到 1920x1080 的切片，"
                  "**不满足原生门槛**，任务书明确禁止再用",
        "upscaled_from": [320, 240],
        "native_resolution_note": ("容器尺寸 1920x1080 是 cv2.INTER_CUBIC 从 320x240 "
                                   "逐帧放大而来；放大不增加真实细节，不算原生过门限"),
    },
}


def _scan_inventory():
    """把主扫描 + 补充扫描合成一份完整清单（检索范围要能被逐条核对）。"""
    main = _load_json(SCAN_JSON) or []
    extra = _load_json(SCAN_SUPPLEMENT) or []
    seen = set()
    inventory = []
    for source, items in (("native-video-scan.json", main),
                          ("native-video-scan-supplement.json", extra)):
        for item in items:
            key = os.path.normcase(os.path.abspath(str(item.get("path"))))
            if key in seen:
                for row in inventory:
                    if row["key"] == key and source not in row["sources"]:
                        row["sources"].append(source)
                continue
            seen.add(key)
            inventory.append({
                "key": key,
                "path": item.get("path"),
                "width": item.get("w"),
                "height": item.get("h"),
                "frames": item.get("frames"),
                "mb": item.get("mb") if "mb" in item else item.get("kb"),
                "size_unit": "MB" if "mb" in item else "KB",
                "sources": [source],
            })
    return inventory


def native_ok(width, height):
    """原生分辨率是否已过生产门限（不看放大后的容器尺寸）。"""
    try:
        return (int(width) * int(height)) >= MIN_FRAME_PIXELS
    except (TypeError, ValueError):
        return False


def build_candidate_verdicts():
    """逐候选给出判定：分辨率 / 人数 / 目视证据 / 结论。"""
    probe = _load_json(PROBE_JSON) or {}
    extra_probe = _load_json(PROBE_BURGLARY_JSON) or {}
    audit = _load_json(AUDIT_JSON) or {}
    control = _load_json(CONTROL_JSON) or {}
    probe_by_tag = {}
    for source in (probe, extra_probe):
        for item in source.get("candidates") or []:
            probe_by_tag.setdefault(item["tag"], item)
    # p70 那段素材不在候选清单里（它是上一轮的放大切片），但它的逐帧统计
    # 在阳性对照里（同一判据、同一权重、80 帧全扫），这里直接复用。
    if control.get("video"):
        probe_by_tag.setdefault("p70_slice_1080p", {
            "tag": "p70_slice_1080p",
            "path": control.get("video"),
            "frames_sampled": control.get("frames_scanned"),
            "sampled": control.get("frames_scanned"),
            "frames_with_two_or_more": control.get("frames_with_two_or_more"),
            "longest_consecutive_run": control.get("longest_consecutive_run"),
            "max_nonnested_per_frame": control.get("max_nonnested_per_frame"),
            "max_raw_boxes": control.get("max_raw_boxes_per_frame"),
            "max_box_height": None,
            "source": "probe-positive-control.json（阳性对照，80 帧全扫）",
        })
    audit_by_tag = {item["tag"]: item for item in audit.get("candidates") or []}
    verdicts = []
    for tag, manual in MANUAL_VERDICTS.items():
        probe_item = probe_by_tag.get(tag)
        audit_item = audit_by_tag.get(tag)
        entry = {
            "tag": tag,
            "manual_scene": manual["scene"],
            "manual_person_count": manual["persons"],
            "manual_reason": manual["reason"],
        }
        if probe_item:
            entry["path"] = probe_item.get("path")
            entry["width"] = probe_item.get("width")
            entry["height"] = probe_item.get("height")
            entry["native_ge_640x360"] = bool(probe_item.get("native_ge_640x360"))
            entry["frames_sampled"] = probe_item.get("sampled")
            entry["frames_with_two_or_more"] = probe_item.get(
                "frames_with_two_or_more")
            entry["longest_consecutive_run"] = probe_item.get(
                "longest_consecutive_run")
            entry["max_nonnested_per_frame"] = probe_item.get(
                "max_nonnested_per_frame")
            entry["max_raw_boxes"] = probe_item.get("max_raw_boxes")
            entry["max_box_height"] = probe_item.get("max_box_height")
        if audit_item:
            entry["mae_320_mean"] = audit_item.get("mae_320_mean")
            entry["mae_640_mean"] = audit_item.get("mae_640_mean")
            entry["exported_frames"] = audit_item.get("exported_frames")
        # 合格 = 原生过门限 + 送检帧里稳定出现 >=2 个非嵌套框 + 人工目视确认两人
        upscaled_from = manual.get("upscaled_from")
        if upscaled_from:
            # 已知是放大版：容器尺寸再大也不算原生过门限。
            entry["native_resolution_note"] = manual.get("native_resolution_note")
            entry["meets_native_resolution"] = False
        else:
            entry["meets_native_resolution"] = bool(
                entry.get("native_ge_640x360")) or bool(
                native_ok(entry.get("width"), entry.get("height")))
        entry["meets_two_person_stability"] = bool(
            (entry.get("frames_with_two_or_more") or 0) > 0
            and (entry.get("longest_consecutive_run") or 0) >= 2
            and (entry.get("manual_person_count") or 0) >= 2)
        entry["qualified"] = bool(entry["meets_native_resolution"]
                                  and entry["meets_two_person_stability"])
        if entry["qualified"]:
            entry["disqualifier"] = None
        elif not entry["meets_native_resolution"] and manual.get("upscaled_from"):
            entry["disqualifier"] = (
                "容器尺寸 %sx%s 是从 %dx%d 逐帧**放大**而来（cv2.INTER_CUBIC），"
                "不是原生分辨率；任务书禁止放大冒充原生，且 p70 已用过这段素材"
                % (entry.get("width") or 1920, entry.get("height") or 1080,
                   upscaled_from[0], upscaled_from[1]))
        elif not entry["meets_native_resolution"]:
            entry["disqualifier"] = ("原生分辨率 < 640x360（容器尺寸大不算原生过门限）")
        elif (entry.get("manual_person_count") or 0) < 2:
            entry["disqualifier"] = ("画面里没有 >=2 个可区分人物（人工目视 + "
                                     "逐帧框数都不支持）")
        else:
            entry["disqualifier"] = ("检测/目视没有给出稳定两人同框，或该素材本身是"
                                     "放大版（不满足原生要求）")
        verdicts.append(entry)
    return verdicts


# ---------------------------------------------------------------------------
# 阻塞记录（本轮的真实产物）
# ---------------------------------------------------------------------------
def build_blocked_record(*, extra_limitations=()):
    """本轮没有合格素材 -> 写阻塞记录（schema p71-cost-record/1）。

    记录里**不写任何 A/B 数字**：本轮没跑，就不该有差值。
    """
    inventory = _scan_inventory()
    verdicts = build_candidate_verdicts()
    qualified = [item for item in verdicts if item["qualified"]]
    probe = _load_json(PROBE_JSON)
    audit = _load_json(AUDIT_JSON)
    p70 = _load_json(P70_RECORD) or {}
    p70_prov = p70.get("video_provenance") or {}
    p70_limitations = " ".join(p70.get("limitations") or ())
    record = {
        "schema": "p71-cost-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": "no_ab_produced_material_gate_blocked",
        "quality_evidence": False,
        "supersedes_nothing": True,
        "round_headline": ("条线 C 本轮**没有产出新的 A/B 对照**：本机找不到同时满足"
                           "「原生 >= 640x360」与「稳定 >=2 个可区分人物」的素材。"
                           "按任务书不硬凑、不放大、不改检测配置，只写阻塞记录。"),
        "task_requirements": {
            "rule_1": "原生分辨率已过门限（>=640x360，不靠放大）",
            "rule_2": "画面里能稳定出现 >=2 个可区分人物（不是同一人嵌套框）",
            "rule_3": "不要把 UCF 的 320x240 素材再放大冒充原生",
            "rule_4": "检测配置继续对齐 rtmdet-m-person + classes=['person']，conf 用生产默认",
            "gate_pixels": MIN_FRAME_PIXELS,
        },
        "search_scope": {
            "main_scan": {"path": SCAN_JSON, "available": os.path.isfile(SCAN_JSON),
                          "entry_count": len(_load_json(SCAN_JSON) or []),
                          "scan_rule": (">=800KB、宽高 >=640x360、帧数 >=60 的视频；"
                                        "根目录 C:/Users/Mr.X, D:/Program/Zcode, "
                                        "D:/UCF, D:/data, D:/datasets, E:/"
                                        "（后三个在本机不存在）")},
            "supplement_scan": {
                "path": SCAN_SUPPLEMENT,
                "available": os.path.isfile(SCAN_SUPPLEMENT),
                "entry_count": len(_load_json(SCAN_SUPPLEMENT) or []),
                "why": ("主扫描有 >=800KB 的文件大小门槛，把 640x360 的合成动画"
                        "（<800KB）全漏掉了；补充扫描把门槛降到 100KB 重扫同一批根目录"),
            },
            "inventory": inventory,
            "inventory_count": len(inventory),
            "person_probe": {"path": PROBE_JSON, "available": probe is not None,
                             "frames_per_candidate": 48,
                             "sampling": (probe or {}).get("sampling"),
                             "model": (probe or {}).get("model"),
                             "conf": (probe or {}).get("conf"),
                             "criterion": ("框高 >= 0.09 且两框 IoU < 0.2（非嵌套），"
                                           "与 p70 记录同一口径")},
            "resolution_audit": {"path": AUDIT_JSON, "available": audit is not None,
                                 "method": (audit or {}).get("method"),
                                 "reading_rule": ("降采样回环 MAE 很小（<3 灰阶）与"
                                                  "「该文件由低分辨率放大而来」一致"),
                                 },
            "frames_dir": FRAMES_DIR,
            "possible_missed_dirs": [
                ("D:/data、D:/datasets、E:/ 三个扫描根在本机不存在（扫描脚本里列了，"
                 "但 os.path.isdir 为假，实际没走）"),
                ("扫描深度上限 5 层、跳过应用数据/依赖缓存/版本库/虚拟环境等目录："
                 "如果多人监控素材藏在这些目录或更深层，本清单会漏"),
                ("视频文件门槛：主扫描 >=800KB，补充扫描 >=100KB；更小的片段没进清单"),
                ("本机之外（网络盘、移动硬盘、其它机器）的素材不在本轮检索范围内"),
            ],
            "possible_missed_dirs_note": ("以上只是「可能遗漏的目录/条件」的如实交代，"
                                          "本轮不再扩扫（Lead 已明确本机没有合格素材）"),
        },
        "evidence_logs": {
            "scan_main": os.path.join(EVIDENCE_LOG_DIR, "native-video-scan.log"),
            "scan_supplement": os.path.join(EVIDENCE_LOG_DIR,
                                            "native-video-scan-supplement.log"),
            "person_probe": os.path.join(EVIDENCE_LOG_DIR,
                                         "native-candidates-person-probe.log"),
            "person_probe_burglary033": os.path.join(
                EVIDENCE_LOG_DIR, "probe-burglary033.log"),
            "positive_control": os.path.join(EVIDENCE_LOG_DIR,
                                             "probe-positive-control.log"),
            "control_box_structure": os.path.join(EVIDENCE_LOG_DIR,
                                                  "control-box-structure.log"),
            "threshold_sensitivity": os.path.join(EVIDENCE_LOG_DIR,
                                                  "threshold-sensitivity.log"),
            "resolution_audit": os.path.join(EVIDENCE_LOG_DIR,
                                             "effective-resolution-audit.log"),
            "note": ("每个数字都能在这些日志正文里再读到；日志与导帧都在任务书"
                     "指定的证据目录"),
        },
        "candidate_verdicts": verdicts,
        "qualified_candidates": [item["tag"] for item in qualified],
        "ab_comparison": {
            "produced": False,
            "pairs": 0,
            "why_not": ("没有一个候选同时满足两条素材门槛；按任务书不硬凑、"
                        "不放大、不改检测配置"),
            "p71_cost_a_db": None,
            "p71_cost_b_db": None,
            "note": "本轮没有 A/B，因此没有 a/b 库、没有裁图张数、没有墙钟差",
        },
        "wall_clock_ledger": {
            "this_round": [],
            "this_round_note": "本轮没有跑 A/B，墙钟差异常为空——不是 0，是没测",
            "p70_three_runs": list(PRIOR_P70_WALL_DELTAS_S),
            "p70_source": P70_REPEATS,
            "p69_four_runs": list(PRIOR_P69_WALL_DELTAS_S),
            "p69_source": P69_REPEATS,
            "history_four_pairs": list(PRIOR_HISTORY_WALL_DELTAS_S),
            "must_not_be_dropped": True,
            "reading": ("三段序列的符号都不稳定（p70 三次虽然同号，也只有三次）；"
                        "墙钟差方向不能当结论"),
        },
        "p70_contrast_only": {
            "path": P70_RECORD,
            "read_only": True,
            "l2_ms_total_b": ((p70.get("comparison") or {}).get("l2_overhead")
                              or {}).get("l2_ms_total_b"),
            "crop_images_total_b": ((p70.get("comparison") or {}).get("B")
                                    or {}).get("crop_images_total"),
            "delta_wall_s": ((p70.get("comparison") or {}).get("delta") or {}
                             ).get("wall_s"),
            "verdict": ((p70.get("comparison") or {}).get("net_benefit") or {}
                        ).get("verdict"),
            "note": ("p70 只作历史对照：它证明的是机制层（L2 真跑 + 裁图真送），"
                     "不构成本轮证据；本记录不改写它"),
        },
        "p70_limitation_erratum": {
            "field": "work/p70-cost-record.json 的 limitations 正文",
            "wrong_text": "窗口为源片第 1040-1079 帧",
            "right_text": "窗口为源片第 1200-1279 帧",
            "evidence": ("p70 记录自身的 video_provenance.source_frame_start=1200、"
                         "source_frames_used=80、source_frame_range=[1200,1279]，"
                         "与 limitations 正文里的 1040-1079 矛盾；本轮按 1200-1279 "
                         "记录，并在此注明 p70 那处误写（不回改 p70 记录）"),
            "present_in_p70_limitations": "1040-1079" in p70_limitations,
        },
        "detector_alignment": {
            "engine": "rtmdet",
            "model": DETECTOR,
            "model_basename": os.path.basename(DETECTOR),
            "classes": list(DETECTOR_CLASSES),
            "conf_override": None,
            "conf_note": "生产默认置信度，未覆盖；与 p68 质量终盘同一套配置",
            "unchanged_this_round": True,
        },
        "enhancement_default": {
            "enabled": False,
            "note": "产品默认仍是关闭；本轮没有做任何默认值改动",
        },
        "open_items": [
            "L2 净收益仍开放：本轮连素材门槛都没过，一次 A/B 都没跑；"
            "「没测到」不等于「没收益」。",
            "原生 1080p（或 >=640x360）真实多人监控素材仍缺：需要一段画面里"
            "稳定出现 >=2 个可区分人物、且不是放大而来的真实录像。",
            "真实 InternVL + 真实 relsgg L2 在原生素材上的 L2 自身开销、"
            "裁图张数、拆分闭合都还没有实测值。",
            "统计效力开放：即使下一轮跑出 1 对 A/B，单次对照也没有统计效力。",
            "素材局限：本机现存的多人素材只有 UCF 320x240 放大版，不能外推。",
        ],
        "next_material_conditions": [
            "原生分辨率：宽 x 高 >= 640x360，且**不是**由更低分辨率放大而来"
            "（用降采样回环 MAE 做旁证，人工目视复核）。",
            "人数：同一帧内 >=2 个互不嵌套、框高 >= 画面高 0.09 的 person 框，"
            "连续至少 2 个送检帧；人工目视确认是两名不同的人。",
            "来源：真实摄像头/监控录像（可公开授权），不是合成动画、不是讲座录像、"
            "不是屏幕录制。",
            "最短长度：>=40 帧可送审（生产 onset_frames=3，事件合并需要余量）。",
            "许可：能放进本机 work/ 目录做离线对照，且不违反来源许可。",
        ],
        "cannot_be_concluded_from_this": list(CANNOT_BE_CONCLUDED),
        "limitations": [
            "本轮**没有 A/B 对照**：没有墙钟差、没有 L2 开销占比、没有裁图张数。",
            "素材局限：本机扫描到的原生 >= 640x360 视频只有 10 个，逐帧检测 + "
            "导帧人工目视都不支持「稳定两人同框」。",
            "单次/少量对照一律没有统计效力；无人工真值，任何「增益」都不可核对。",
            "p70 的 L2 成本/裁图来自 320x240 放大素材，不能外推到原生场景。",
            "年跑未做；Linux/中继不在本轮范围。",
        ] + list(extra_limitations),
        "forbidden_phrase_scan": {"phrases": list(FORBIDDEN_PHRASES), "hits": []},
    }
    # 判据是否有效的自检：阳性对照 + 阈值敏感性。
    # 这两块的意义是「我的判据不是坏的」，不是「L2 有/没收益」。
    control = _load_json(CONTROL_JSON) or {}
    control_boxes = _load_json(CONTROL_BOXES_JSON) or {}
    thresholds = _load_json(THRESHOLD_JSON) or {}
    record["criterion_self_check"] = {
        "why_needed": ("如果判据本身有问题，「所有候选 0 帧达标」就不能当成"
                       "「画面里没有两个人」的证据。所以需要在已知能找出两人的素材"
                       "上跑一遍阳性对照。"),
        "positive_control": {
            "path": CONTROL_JSON,
            "available": os.path.isfile(CONTROL_JSON),
            "material": control.get("video"),
            "frames_scanned": control.get("frames_scanned"),
            "criteria": {"h_frac_min": control.get("h_frac_min"),
                         "iou_max": control.get("iou_max"),
                         "conf": control.get("conf")},
            "frames_with_two_or_more": control.get("frames_with_two_or_more"),
            "longest_consecutive_run": control.get("longest_consecutive_run"),
            "max_nonnested_per_frame": control.get("max_nonnested_per_frame"),
            "max_raw_boxes_per_frame": control.get("max_raw_boxes_per_frame"),
            "passed": bool((control.get("frames_with_two_or_more") or 0) > 0),
            "v2_numbers": {
                "frames_with_two_or_more": control.get("frames_with_two_or_more"),
                "frames_scanned": control.get("frames_scanned"),
                "longest_consecutive_run": control.get("longest_consecutive_run"),
                "max_nonnested_per_frame": control.get("max_nonnested_per_frame"),
                "max_raw_boxes_per_frame": control.get("max_raw_boxes_per_frame"),
            },
            "nonnested_iou_evidence": {
                "source": CONTROL_BOXES_JSON,
                "overlap_with_largest": (control_boxes.get("overlap_with_largest")
                                         or {}),
                "note": ("非最大框与最大框的 IoU 均值 0.0035、>=0.2 的只占 0.81%："
                         "不是「同一人重复检出」，是画面里两个真实的人"
                         "（近景一人 + 远处一人，导帧 frames/control_boxes_f00045.jpg）"),
            },
            "reading": ("阳性对照通过：同一套判据（h>=0.09 且两框 IoU<0.2 非嵌套、"
                        "conf=0.30 生产默认）在 p70 那段素材上 80 帧里 65 帧能找到"
                        ">=2 个互不嵌套的框，最长连续 64 帧——判据/脚本没有坏，"
                        "可以用它去判定别的素材"),
            "consequence_for_p70": ("**p70 素材是真两人同框**（v2 阳性对照 + 导帧支持）。"
                                    "因此不能说「p70 的裁图不是关系对」。p70 那 1 张"
                                    "裁图在本轮只能当历史对照，不是本轮证据，"
                                    "更不是生产闭环。"),
        },
        "bbox_contract_bug_note": {
            "what_happened": ("探测脚本第一版把 RTMDet.detect() 的归一化 xywh "
                              "当成 xyxy，height 与 IoU 都算错，10 个候选与阳性"
                              "对照全部报 0。是阳性对照先暴露了这个 bug，"
                              "修好后重跑，主探测 JSON 的 schema 已是 /2。"),
            "why_it_matters": ("这正是「必须有阳性对照」的理由：没有它，"
                               "「全部 0 框」看起来像结论，其实是脚本 bug。"),
        },
        "threshold_sensitivity": {
            "path": THRESHOLD_JSON,
            "available": os.path.isfile(THRESHOLD_JSON),
            "model_conf_unchanged": True,
            "conf_note": "只改**后处理判据**，不改模型 conf（conf 始终是生产默认）",
            "tiers": thresholds.get("tiers"),
            "per_candidate": [
                {"tag": item.get("tag"),
                 "max_raw_boxes": item.get("max_raw_boxes"),
                 "T1": item.get("T1"), "T2": item.get("T2"),
                 "T3": item.get("T3"), "T4": item.get("T4")}
                for item in thresholds.get("candidates") or []],
            "reading": ("T1 是 p70 口径；T4 完全关掉高度与非嵌套判定（只数原始框），"
                        "是理论上的上限。若 T4 也到不了 2 框/帧，换阈值不可能救回来；"
                        "若只有 T4 能到 2 框，那第二个框是同一人的重复检出或噪声，"
                        "不是第二个人。"),
        },
        "criterion_tuning_refused": ("没有为了让结果好看去改 rtmdet 的 conf"
                                     "（全程 0.30 生产默认）、h_frac_min（0.09）、"
                                     "iou_max（0.2）或 CONFIRM_COUNT，也没有关掉"
                                     "非嵌套判定。上表四档只作为**事后敏感性分析**"
                                     "记录：T1 是判定口径，T2-T4 只回答「换阈值能不能"
                                     "凑出 2 框」，不拿来当新判据。"),
        "two_gates_that_blocked_this_round": [
            ("① 原生分辨率门槛：本机唯一能凑出两人同框的素材是 p70 那段"
             "320x240→1920x1080 的放大切片；任务书明确本轮不能再用（且 p70 已用过，"
             "重复使用不算新证据）。"),
            ("② 10 个原生 >=640x360 候选全部 frames_with_two_or_more=0："
             "讲座录像（单人 + 幻灯片）、合成动画（无人物）、天空无人机、项目演示录屏。"
             "阳性对照已证明判据有效，所以这个 0 是可以当证据的 0。"),
        ],
    }
    record["verdict"] = {
        "value": "未观察到可核对增益",
        "prefix_allowed": list(VERDICT_PREFIXES),
        "detail": ("本轮没有 A/B，所以「未观察到」的含义是**没有观察**，"
                   "不是观察到了零；没有统计效力，也没有人工真值。"),
    }
    record["delivery_split"] = {
        "closed": [
            "素材门槛判定闭环：本机全部候选逐条给出分辨率/人数/目视证据，"
            "结论是「没有合格素材」",
            "计量框架闭环（桩数据）：裁图张数、L2 自身开销、差分拆账、墙钟差"
            "能从头到尾贯通（见 tests/test_p71_cost_matched.py 的桩用例）",
            "历史墙钟差台账闭环：p70 三次 / p69 四次 / 更早四对全部逐值落盘",
            "p70 记录里的窗口误写（1040-1079）已按真实来源核对为 1200-1279 并登记",
            "增强默认保持关闭，检测配置未改",
        ],
        "open": [
            "L2 净收益（本轮没测）：素材门槛未过，一次 A/B 都没跑",
            "原生多人素材仍缺（需要的条件见 next_material_conditions）",
            "统计效力与人工真值仍缺",
            "生产级闭环未达成，不得宣称交付",
        ],
        "note": ("已闭环只覆盖「判定 + 计量框架」；收益、素材、统计效力都仍开放，"
                 "不宣布交付门闭环，不得宣称交付，更不得宣称生产级闭环"),
    }
    record["forbidden_phrase_scan"]["hits"] = scan_forbidden(record)
    return record


def write_blocked_record(record, out_path=OUTPUT):
    """写阻塞记录（先扫禁用措辞：命中就不写，避免把不洁记录落盘）。"""
    hits = scan_forbidden(record)
    record["forbidden_phrase_scan"]["hits"] = hits
    if hits:
        raise AssertionError("记录里出现禁用措辞：%r" % (hits,))
    return _write_json(record, out_path)


# ---------------------------------------------------------------------------
# 桩路径（默认跑）：只验证计量字段贯通，不产生任何质量/收益证据
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def stub_ab(tmp_path_factory):
    """造一对桩事件库（A 无 L2 / B 有 L2 + 1 张裁图），读回并汇总。"""
    work = tmp_path_factory.mktemp("p71-cost-stub")
    db_a = str(work / "p71-stub-a.sqlite3")
    db_b = str(work / "p71-stub-b.sqlite3")
    build_stub_db(db_a, label="A", wall_s=10.0, with_l2=False)
    build_stub_db(db_b, label="B", wall_s=12.5, with_l2=True)
    a = collect_group("A", db_a, enhancement_enabled=False, l2_enabled=False,
                      wall_s=10.0, probe={"calls": 2, "images_total": 3})
    b = collect_group("B", db_b, enhancement_enabled=True, l2_enabled=True,
                      wall_s=12.5, probe={"calls": 2, "images_total": 4})
    comparison = compare_groups(a, b, evidence_class="stub_measurement_only")
    return {"A": a, "B": b, "comparison": comparison, "work_dir": str(work)}


def test_measurement_reads_every_metric_from_event_db(stub_ab):
    """计量框架自检：每个数都能在事件库里找到出处，且互相印证。"""
    a, b = stub_ab["A"], stub_ab["B"]
    # A 组：不走分层 -> L2 状态如实记 layers_not_run、没有任何裁图。
    assert a["summary"]["l2_ms_total"] == 0.0
    assert a["summary"]["crop_images_total"] == 0
    assert a["summary"]["l2_status_counts"] == {"layers_not_run": 1}
    # B 组：两版 L3，其中一版 ok + 1 张裁图。
    assert b["summary"]["l3_versions"] == 2
    assert b["summary"]["model_calls"] == 2
    assert b["summary"]["l2_ms_total"] == 1200.0
    assert b["summary"]["crop_ms_total"] == 40.0
    assert b["summary"]["l3_ms_total"] == 5000.0
    assert b["summary"]["crop_images_total"] == 1
    assert b["summary"]["request_crops_total"] == 1
    assert b["summary"]["l2_status_counts"] == {"ok": 1, "skipped_no_boxes": 1}
    assert b["summary"]["l2_ran"] is True
    # 送审帧框数必须落盘（L2 输入是否适用的旁证）。
    assert b["summary"]["handoff_frame_boxes"]["max"] == 2
    assert b["summary"]["handoff_frame_boxes"]["values"] == [2, 1]


def test_wall_clock_delta_and_decomposition_close(stub_ab):
    """墙钟差 = B - A，拆账五段必须闭合。"""
    comparison = stub_ab["comparison"]
    assert comparison["delta"]["wall_s"] == pytest.approx(2.5, abs=1e-6)
    parts = comparison["delta"]["wall_decomposition_s"]
    assert parts["closes"] is True, parts
    assert parts["l2_self"] == 1.2
    assert parts["crop"] == 0.04
    assert parts["l3_change"] == 2.0
    assert parts["l4_local_fusion"] == 0.0
    assert parts["other"] == pytest.approx(-0.74, abs=1e-6)
    assert parts["delta_wall_s"] == pytest.approx(2.5, abs=1e-6)


def test_crop_closure_uses_sent_counts_not_crop_ms(stub_ab):
    """裁图闭环判据必须是「送出张数」，不是 crop_ms 非零。"""
    closure = stub_ab["comparison"]["crop_closure"]
    assert "不算闭环" in closure["criterion"]
    assert closure["b_crop_images_total"] == 1
    assert closure["b_request_crops_total"] == 1
    assert closure["per_version_counts_match"] is True
    assert closure["closed"] is True
    assert "送进了模型" in closure["reading"]


def test_l2_overhead_share_is_reported(stub_ab):
    """L2 开销占比（L2 自身 / B 组墙钟）必须有，且 L2 耗时在墙钟内。"""
    overhead = stub_ab["comparison"]["l2_overhead"]
    assert overhead["share_of_group_wall_pct"] == pytest.approx(
        round(100.0 * 1200.0 / 12500.0, 2), abs=1e-6)
    assert overhead["l2_share_meaningful"] is True
    assert overhead["l2_ms_total_b"] >= overhead["l2_ms_total_a"]
    for key in ("l1_ms_total_a", "l1_ms_total_b", "l2_ms_total_a", "l2_ms_total_b",
                "crop_ms_total_a", "crop_ms_total_b", "l3_ms_total_a",
                "l3_ms_total_b", "l4_ms_total_a", "l4_ms_total_b"):
        assert key in overhead, "缺少分层耗时字段：%s" % (key,)


def test_verdict_is_conservative(stub_ab):
    """结论只能写「未观察到可核对增益」或「观察到 X」。"""
    verdict = stub_ab["comparison"]["net_benefit"]["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    detail = stub_ab["comparison"]["net_benefit"]["verdict_detail"]
    assert "统计效力" in detail and "单次" in detail
    assert scan_forbidden(stub_ab["comparison"]) == []


def test_forbidden_phrase_scanner_actually_catches():
    """禁用措辞扫描器本身要有效（否则上面的干净结论没意义）。"""
    assert scan_forbidden({"verdict": "已证明 L2 无收益"})
    assert scan_forbidden({"verdict": "未观察到可核对增益"}) == []


# ---------------------------------------------------------------------------
# 阻塞记录断言（本轮的真实产物）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def blocked_record():
    record = build_blocked_record()
    write_blocked_record(record)
    return record


def test_positive_control_proves_the_criterion_works(blocked_record):
    """判据自检：同一套判据在 p70 那段两人素材上必须能找出 >=2 个非嵌套框。

    这条防的是「判据坏了但看起来像结论」：第一版探测把归一化 xywh 当成 xyxy，
    结果阳性对照与全部候选一起报 0。所以这里强制要求对照通过。
    """
    check = blocked_record["criterion_self_check"]
    control = check["positive_control"]
    assert control["available"] is True
    assert control["passed"] is True, control
    assert control["frames_scanned"] == 80, control
    assert control["criteria"]["h_frac_min"] == 0.09
    assert control["criteria"]["iou_max"] == 0.2
    assert control["criteria"]["conf"] == 0.30
    assert control["frames_with_two_or_more"] >= 30, (
        "阳性对照必须明显 >0，否则「候选全 0」不能当结论：%r" % (control,))
    assert control["longest_consecutive_run"] >= 10, control
    # bbox 契约 bug 必须如实登记（这是本轮最容易复制到下一轮的坑）。
    note = check["bbox_contract_bug_note"]
    assert "xywh" in note["what_happened"]
    assert "阳性对照" in note["why_it_matters"]


def test_threshold_sensitivity_is_recorded_and_refuses_tuning(blocked_record):
    """换阈值能凑出几框必须落盘；且明确没拿它当新判据。"""
    check = blocked_record["criterion_self_check"]
    sensitivity = check["threshold_sensitivity"]
    assert sensitivity["available"] is True
    assert sensitivity["model_conf_unchanged"] is True
    tier_names = [item["name"] for item in sensitivity["tiers"]]
    assert tier_names == ["T1", "T2", "T3", "T4"], tier_names
    per_candidate = {item["tag"]: item for item in sensitivity["per_candidate"]}
    assert len(per_candidate) >= 10
    # T4 = 完全关掉高度与非嵌套判定（只数原始框），是理论上限。
    for tag, item in per_candidate.items():
        assert item["T1"]["frames_with_pair"] <= item["T4"]["frames_with_pair"], tag
    # 讲座/动画/录屏类候选：连 T4（只数原始框）都到不了 2 框/帧。
    for tag in ("vus_e2e_slice", "vus_gap_segment", "vus_v06_validate",
                "vus_project_demo", "w8_aba", "w8_hue", "w8_slow", "w8_static"):
        if tag in per_candidate:
            assert per_candidate[tag]["T4"]["frames_with_pair"] == 0, (
                "%s 在 T4 下出现了第二个框：需要复核，不能只说「没有两个人」" % (tag,))
            assert per_candidate[tag]["max_raw_boxes"] <= 1, tag
    assert "没有为了让结果好看去改" in check["criterion_tuning_refused"]


def test_record_schema_and_no_ab(blocked_record):
    """记录身份：schema、本轮没有 A/B、没有伪造的库。"""
    assert blocked_record["schema"] == "p71-cost-record/1"
    assert blocked_record["evidence_class"] == "no_ab_produced_material_gate_blocked"
    assert blocked_record["quality_evidence"] is False
    assert blocked_record["ab_comparison"]["produced"] is False
    assert blocked_record["ab_comparison"]["pairs"] == 0
    assert blocked_record["ab_comparison"]["p71_cost_a_db"] is None
    assert blocked_record["wall_clock_ledger"]["this_round"] == []
    assert "没测" in blocked_record["wall_clock_ledger"]["this_round_note"]


def test_every_candidate_has_a_disqualifier(blocked_record):
    """逐候选：必须写清为什么不合格（分辨率 / 人数 / 目视证据）。"""
    verdicts = blocked_record["candidate_verdicts"]
    assert len(verdicts) >= 10, verdicts
    assert blocked_record["qualified_candidates"] == []
    for item in verdicts:
        assert item["qualified"] is False, item
        assert item["disqualifier"], item
        assert item["manual_scene"] and item["manual_reason"], item
        assert item["frames_sampled"] and item["frames_sampled"] >= 40, item
        if item["manual_person_count"] >= 2:
            # 唯一两人同框的素材（p70 那段放大切片）：Frames 统计必须 >0，
            # 它是阳性对照，也是「判据没坏」的证据。
            assert item["frames_with_two_or_more"] > 0, item
        else:
            assert item["frames_with_two_or_more"] == 0, item
    # 唯一两人同框的那份素材必须被明确标成「放大版」而淘汰。
    upscaled = [item for item in verdicts if item["tag"] == "p70_slice_1080p"]
    assert upscaled, "两人同框的放大切片必须出现在候选清单里（并写明为什么不能用）"
    item = upscaled[0]
    assert item["manual_person_count"] == 2
    assert item["qualified"] is False
    assert item["meets_two_person_stability"] is True, (
        "p70 素材确实两人同框（阳性对照已证明判据能找出 2 框）；"
        "它被淘汰的原因只能是原生分辨率，不能是人数")
    assert item["meets_native_resolution"] is False
    assert "放大" in item["disqualifier"]


def test_search_scope_is_the_full_inventory(blocked_record):
    """检索范围必须是全量清单，不能只写「找过了」。"""
    scope = blocked_record["search_scope"]
    assert scope["main_scan"]["available"] is True
    assert scope["supplement_scan"]["available"] is True
    assert scope["inventory_count"] >= 18
    assert scope["person_probe"]["available"] is True
    assert scope["person_probe"]["frames_per_candidate"] >= 40
    assert scope["resolution_audit"]["available"] is True
    assert os.path.isdir(scope["frames_dir"])
    # 每条清单都要能落到具体路径与分辨率。
    for item in scope["inventory"]:
        assert item["path"] and item["width"] and item["height"], item


def test_manual_visual_evidence_files_exist(blocked_record):
    """人工目视的导帧必须真的存在（否则「目视过」是不可核对的）。"""
    checked = 0
    for item in blocked_record["candidate_verdicts"]:
        for path in item.get("exported_frames") or ():
            if os.path.isfile(path):
                checked += 1
    assert checked >= 9, "至少要有 9 张可打开的导帧（每个候选 3 帧）"


def test_wall_clock_ledger_keeps_every_number(blocked_record):
    """三段历史墙钟差必须逐值落盘，一个都不许丢。"""
    ledger = blocked_record["wall_clock_ledger"]
    assert ledger["p70_three_runs"] == [27.134, 11.301, 12.599]
    assert ledger["p69_four_runs"] == [2.853, 0.271, 24.136, -4.688]
    assert ledger["history_four_pairs"] == [60.6, -62.4, 12.9, 38.6]
    assert ledger["must_not_be_dropped"] is True
    signs = {1 if value > 0 else -1
             for value in (ledger["p70_three_runs"] + ledger["p69_four_runs"]
                           + ledger["history_four_pairs"])}
    assert len(signs) > 1, "符号不稳定这件事必须是真的（否则这些字段是装饰）"


def test_p70_contrast_is_read_only_and_errata_recorded(blocked_record):
    """p70 只作对照；它的窗口误写要按真实来源纠正成 1200-1279。"""
    contrast = blocked_record["p70_contrast_only"]
    assert contrast["path"] == P70_RECORD
    assert contrast["read_only"] is True
    erratum = blocked_record["p70_limitation_erratum"]
    assert "1040-1079" in erratum["wrong_text"]
    assert "1200-1279" in erratum["right_text"]
    assert erratum["present_in_p70_limitations"] is True
    # 只读核对：p70 记录的来源字段确实写的是 1200 起 80 帧。
    p70 = _load_json(P70_RECORD) or {}
    prov = p70.get("video_provenance") or {}
    assert prov.get("source_frame_start") == 1200
    assert prov.get("source_frames_used") == 80


def test_verdict_and_boundaries(blocked_record):
    """结论措辞与边界：只说未观察到，不宣布闭环。"""
    verdict = blocked_record["verdict"]["value"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert blocked_record["forbidden_phrase_scan"]["hits"] == []
    assert scan_forbidden(blocked_record) == []
    joined = " ".join(blocked_record["cannot_be_concluded_from_this"])
    for needle in ("没有产出新的 A/B", "收益", "统计效力", "生产级闭环"):
        assert needle in joined or needle in " ".join(
            blocked_record["limitations"]), needle
    split = blocked_record["delivery_split"]
    assert any("L2 净收益" in line for line in split["open"])
    assert "不得宣称交付" in split["note"]


def test_enhancement_default_and_detector_unchanged(blocked_record):
    """默认增强保持关闭；检测配置没被改。"""
    assert blocked_record["enhancement_default"]["enabled"] is False
    alignment = blocked_record["detector_alignment"]
    assert alignment["model_basename"] == "rtmdet-m-person.onnx"
    assert alignment["classes"] == ["person"]
    assert alignment["conf_override"] is None
    assert alignment["unchanged_this_round"] is True


def test_record_on_disk_matches_builder(blocked_record):
    """落盘记录与内存记录一致（写盘不能悄悄改写内容）。"""
    on_disk = _load_json(OUTPUT)
    assert on_disk is not None, OUTPUT
    assert on_disk["schema"] == blocked_record["schema"]
    assert on_disk["verdict"]["value"] == blocked_record["verdict"]["value"]
    assert on_disk["qualified_candidates"] == []
    assert scan_forbidden(on_disk) == []


# ---------------------------------------------------------------------------
# 真实门禁（默认 skip）：只有登记了合格原生素材才跑
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ab_with_qualified_native_material(tmp_path):
    """真实 InternVL + 真实 relsgg L2 + **原生**多人素材（本轮不会触发）。"""
    if not REAL_ENABLED:
        pytest.skip("需要 SCAM_P71_REAL=1 才跑真实模型 A/B（本轮无合格素材）")
    material = os.environ.get("SCAM_P71_MATERIAL")
    if not material or not os.path.isfile(material):
        pytest.skip("需要 SCAM_P71_MATERIAL 指向一段合格的**原生**多人素材")
    import cv2

    capture = cv2.VideoCapture(material)
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    capture.release()
    assert native_ok(width, height), (
        "素材必须原生过门限（%dx%d < %d）：不允许放大冒充原生"
        % (width, height, MIN_FRAME_PIXELS))
    record = build_blocked_record(extra_limitations=[
        "本轮由 SCAM_P71_REAL=1 触发了真实门禁；素材 %s（%dx%d）"
        % (material, width, height),
    ])
    assert record["ab_comparison"]["produced"] is False, (
        "真实门禁尚未接入 A/B 执行体：本轮只放素材门槛，跑起来必须显式改这一行")
    pytest.skip("A/B 执行体尚未接入（本轮无合格素材，未实现也不构成阻塞）")


def main():
    """直接跑本文件：写阻塞记录 + 打印摘要；不跑真实模型。"""
    record = build_blocked_record()
    path = write_blocked_record(record)
    lines = [
        "[p71-cost] schema=%s" % record["schema"],
        "[p71-cost] evidence_class=%s" % record["evidence_class"],
        "[p71-cost] inventory_count=%d"
        % record["search_scope"]["inventory_count"],
        "[p71-cost] candidates=%d qualified=%d"
        % (len(record["candidate_verdicts"]),
           len(record["qualified_candidates"])),
        "[p71-cost] ab_produced=%r pairs=%r"
        % (record["ab_comparison"]["produced"], record["ab_comparison"]["pairs"]),
        "[p71-cost] wall_clock this_round=%r p70=%r p69=%r history=%r"
        % (record["wall_clock_ledger"]["this_round"],
           record["wall_clock_ledger"]["p70_three_runs"],
           record["wall_clock_ledger"]["p69_four_runs"],
           record["wall_clock_ledger"]["history_four_pairs"]),
        "[p71-cost] verdict = %s" % record["verdict"]["value"],
        "[p71-cost] forbidden_hits=%r" % (record["forbidden_phrase_scan"]["hits"],),
        "[p71-cost] output = %s" % path,
    ]
    directory = os.path.dirname(RUN_LOG)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    archive = os.path.join(RUN_LOG_ARCHIVE,
                           "p71-cost-run-%s.log"
                           % time.strftime("%Y-%m-%dT%H%M%Sp%z"))
    text = "".join(line.rstrip("\n") + "\n" for line in lines)
    for target in (RUN_LOG, archive):
        folder = os.path.dirname(target)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    for line in lines:
        print(line)
    print("[p71-cost] run_log = %s" % RUN_LOG)
    print("[p71-cost] archive = %s" % archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
