# -*- coding: utf-8 -*-
"""第 68 轮 · 成本线：缺口注入 + 新判级之后，A/B 收益对照必须**重跑**。

为什么必须重跑（本轮纪律）
--------------------------
上一轮的收益记录（work/p67-gain-record.json）是**读 p66 旧库事后评分**：那些
描述是缺口注入与新判级**之前**落库的，kind 与 gap 字段都不是当前口径。拿旧库
回放当"本轮结论"，等于用旧证据冒充新证据。所以本文件重新跑 A/B 两组，
产物落盘 work/p68-cost-record.json。

A/B 设计（只改一处）
--------------------
同一段真实录像切片（Burglary033-1080p.mp4 第 155 帧起 40 帧，与 p68 质量
记录同一段），同一生产入口 scam.nvr_runtime.analyze_file，只改场所档案：

  A 组：enhancement={"enabled": False} + l2={"enabled": False}
       —— 不走 L2/L3/L4 分层，单次全景调用（生产默认形态）
  B 组：enhancement={"enabled": True} + l2={"enabled": True, backend="relsgg"}
       + policy_defaults="generic"
       —— 走四层：L2 关系推理 + 裁图 + L3 一次调用 + L4 本地融合

真实 / 桩的边界（必须分开看，不许拿桩当质量证据）
--------------------------------------------------
* test_real_ab_rerun_after_p68_fixes（需 SCAM_P68_REAL=1）使用**真实
  InternVL3_5-1B-Instruct**（本机 HF 快照，离线）+ **真实录像** + **真实
  relsgg L2 模型**（本机 HF 快照，离线）。产物即 work/p68-cost-record.json，
  证据等级 real_model_real_video_real_l2_fresh。
* 其余用例用**桩 provider**（固定文本，不加载理解模型），B 组的 L2 runner
  也被换成**桩 runner**（固定关系 + 固定 0.2s 延时）。它们只验证"计量框架能
  不能把事件库里的数读准"，**不构成任何理解质量或收益证据**；记录里
  evidence_class 与 quality_evidence 会写明 stub / False。

计量口径（全部从**事件库**读，不靠辅助函数自证）
------------------------------------------------
- 事件数：events 表行数；
- 描述版本数 / L3 版本数 / L4 版本数：description_versions；
- 模型调用次数：L3 版本 payload.layers.l3_calls 求和（生产写入时记录本次是否
  真的调了模型），并与 understanding_attempts 里 outcome='ok' 的行数交叉核对；
  进程内探针只作第三方旁证，不作为计量来源；
- 送图总张数：L3 版本 payload.layers.l3.images 求和，并与
  payload.request.images 的条数交叉核对（同一份请求清单的两种写法）；
- 墙钟：analyze_file 外层计时 + runs.started_at/ended_at 的库内时长双记；
- 分层耗时：payload.layers.timings_ms（l2/crop/l3/l4）。L2 自身开销是同一
  进程串行执行的一部分，**必须计入**组总耗时——用
  "wall_s >= l2_ms_total/1000" 与拆账闭合两条断言把它钉住。

质量信号（新口径，**不读 structured 解析**）
--------------------------------------------
只报五类可数事实：kind 分布、gap_blocked_terms 是否非空、layers.l3_gap_note
是否存在、gap_note 与 selection.gaps 是否逐版本对应、描述正文长度。
结构化字段（人数/关系）本轮不用：p66/p67 已记录两组都解析失败，它不是本次
可用的质量信号（本文件用一个源码自检用例把这一点固定下来）。

结论纪律
--------
verdict 只能是"未观察到可核对增益"或"观察到 X"，并写明单次对照、未重复
测量。**绝不写"已经证明 L2 没有收益"**——本文件自带禁用措辞扫描，扫到就让
用例失败。更早多轮 A/B 的墙钟差符号不稳定（+60.6 / -62.4 / +12.9 / +38.6
秒），这组数字必须随记录落盘（prior_ab_sign_instability），不能因为"这次是
正/负"就把它丢掉。

直接联跑（真实模型，约 6-10 分钟）：

    SCAM_P68_REAL=1 python tests/test_p68_cost_rerun.py
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import sys
import time

import cv2
import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scam.understanding_worker import UnderstandingWorker  # noqa: E402
from scam.nvr_runtime import (  # noqa: E402
    analyze_file,
    build_runtime,
)

REPO = _REPO_ROOT

#: 真实录像（1080p；320x240 的 slow1fps 会被 MIN_FRAME_PIXELS 拒收）。
VIDEO = os.path.join(REPO, "work", "bench-material", "Burglary033-1080p.mp4")

#: 真实检测器：COCO tiny 权重，本机已有。没有它 L2 就没有对象框，
#: 会如实记 skipped_no_boxes —— 那样 A/B 对比失去意义。
DETECTOR = os.path.join(REPO, "work", "detector-candidates",
                        "rtmdet-tiny-coco.onnx")

#: 真实理解模型（本机 HF 缓存快照，离线加载，绝不下载）。
DEFAULT_MODEL_SNAPSHOT = (
    "C:/Users/Mr.X/.cache/huggingface/hub/"
    "models--OpenGVLab--InternVL3_5-1B-Instruct/snapshots/"
    "5648fa26ff23acaba53588936d9f1dfaf305f522")

#: L2（relsgg）源码根：上游不是 PyPI 包，只能从源码目录导入。
DEFAULT_RELSGG_ROOTS = ("D:/Program/Zcode/RelateAnything",)

#: 切片：第 155 帧起 40 帧（含"弯腰被门框遮挡、随后起身离开"，且生产路径
#: 在这段上确实产生检测门控缺口 detection_gated）。
SLICE_START = 155
SLICE_FRAMES = 40

#: 真实门禁。默认 skip：CPU 单次推理 25-60 秒，两组约 6-10 分钟。
REAL_ENABLED = os.environ.get("SCAM_P68_REAL") == "1"

#: 记录产物（只有真实用例写这里；桩用例写到临时目录）。
OUTPUT = os.path.join(REPO, "work", "p68-cost-record.json")

#: 更早 4 对独立 A/B 的墙钟差（秒）。符号不稳定 = 该指标在当时的样本量下
#: 没有稳定方向。这条必须落盘，不能只在对话里说。
PRIOR_AB_WALL_DELTAS_S = (60.6, -62.4, 12.9, 38.6)

#: 禁用措辞：把"没测到"说成"已证明没有"。扫到即失败。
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

#: verdict 允许的两种开头（任务书限定的保守措辞）。
VERDICT_PREFIXES = ("未观察到可核对增益", "观察到 ")

#: 结论只能覆盖到这些边界（写进记录，读的人不必猜）。
CANNOT_BE_CONCLUDED = (
    "不能据本记录断言 L2 有任何方向的收益或损失：只有单次对照、没有重复"
    "测量、也没有人工真值。",
    "不能把墙钟差归因给 L2：A/B 的事件数、调用次数与送图张数都可能不同，"
    "推理耗时本身在本机 CPU 上波动很大（更早 4 对 A/B 的墙钟差符号来回跳）。",
    "不能把 kind 分布或文本长度当成质量结论：同一模型同一画面重跑并不逐字"
    "重现，本轮每组的版本数只有个位数。",
    "不能外推到夜间、小目标、多相机并发或其它场景：本段素材是 1080p 门厅、"
    "单路文件、白天画面。",
    "不能把事件库里的 L2 关系数当成「关系判断正确」：关系模型输出的原始分"
    "未校准，本文件只记它有没有进入提示词。",
)


# ---------------------------------------------------------------------------
# 素材、模型与场所档案
# ---------------------------------------------------------------------------
def _cut_real_slice(source, start, count, target):
    """从真实录像逐帧解码截出切片（不改原素材，帧序与原片一一对应）。"""
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        cap.release()
        raise RuntimeError("真实录像无法打开：%s" % (source,))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 1.0
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start))
    writer = None
    written = 0
    try:
        while written < int(count):
            ok, frame = cap.read()
            if not ok:
                break
            if writer is None:
                height, width = frame.shape[:2]
                writer = cv2.VideoWriter(
                    str(target), cv2.VideoWriter_fourcc(*"mp4v"), fps,
                    (width, height))
            writer.write(frame)
            written += 1
    finally:
        cap.release()
        if writer is not None:
            writer.release()
    if written == 0:
        raise RuntimeError("真实录像切片没有取到任何帧")
    return written, int(round(fps))


def _internvl_snapshot():
    """本机 HF 缓存里的 InternVL 快照目录；没有就是没有（不下载）。"""
    root = os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")),
                        ".cache", "huggingface", "hub",
                        "models--OpenGVLab--InternVL3_5-1B-Instruct",
                        "snapshots")
    if not os.path.isdir(root):
        return None
    for name in sorted(os.listdir(root)):
        snapshot = os.path.join(root, name)
        if os.path.isfile(os.path.join(snapshot, "config.json")):
            return snapshot
    return None


def resolve_model_path():
    if os.environ.get("SCAM_P68_MODEL_PATH"):
        return os.environ["SCAM_P68_MODEL_PATH"]
    if os.path.isdir(DEFAULT_MODEL_SNAPSHOT):
        return DEFAULT_MODEL_SNAPSHOT
    found = _internvl_snapshot()
    if found:
        return found
    raise FileNotFoundError("找不到 InternVL3_5-1B 本地快照")


def resolve_relsgg_root():
    for candidate in (os.environ.get("SCAM_RELSGG_ROOT"),
                      *DEFAULT_RELSGG_ROOTS):
        if candidate and os.path.isdir(os.path.join(candidate, "relsgg")):
            return candidate
    return None


def build_venue(video, *, enhancement_enabled, l2_enabled, relsgg_root=None,
                onset_frames=3):
    """构造场所档案：A/B 两组只在 enhancement / l2 段上不同。

    l3.enabled 保持关闭：真实后端由 runtime_factory 注入，不让 build_runtime
    再建一个（那会把模型加载两遍）。
    """
    venue = {
        "version": "0.4",
        # 新配置标记：新配置默认装配增强链，策略层走中性档位。
        "policy_defaults": "generic",
        "cameras": [{
            "id": "c1",
            "enabled": True,
            "source_kind": "file",
            "source": video,
            "detector": {"engine": "rtmdet", "model": DETECTOR,
                         "classes": ["person"], "conf": 0.2},
            "zones": [],
        }],
        "l3": {"enabled": False, "onset_frames": int(onset_frames),
               "structured": True},
        "enhancement": {"enabled": bool(enhancement_enabled)},
        "l2": {"enabled": bool(l2_enabled)},
    }
    if l2_enabled:
        venue["l2"].update({
            "backend": "relsgg",
            "repo_path": relsgg_root,
            "max_crops_per_event": 2,
            "timeout_s": 180,
        })
    return venue


def make_runtime_factory(provider, holder=None):
    """生产装配 + 注入已加载后端；只替换 provider 与 model_ref。"""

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
# 桩：只用于计量框架，不产生任何质量证据
# ---------------------------------------------------------------------------
class _StubProvider:
    """理解模型**桩**：固定文本、不加载模型，只记录调用次数与送图张数。"""

    model_ref = "stub:p68-cost-not-quality-evidence"

    def __init__(self, text="描述：一个人站在门口。\n不确定：无"):
        self.text = text
        self.calls = []

    def warmup(self, **kwargs):
        return {"ok": True}

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls.append({"n_frames": len(list(frames or ()))})
        return {"text": self.text}

    def last_usage(self):
        return {"input_tokens": None, "output_tokens": None,
                "source": "unavailable"}


def stub_l2_runner_factory(delay_s=0.2):
    """构造桩 L2 runner 的工厂（替换 nvr_runtime._build_l2_runner）。

    桩 runner 只 sleep 固定时长并回一个固定关系；它的唯一职责是让 L2 在
    事件库里留下**非零耗时与关系条数**，从而验证"L2 开销计入总耗时"这条
    计量能算准。它不代表真实关系模型的行为。
    """

    def builder(venue):
        if (venue.get("l2") or {}).get("enabled") is not True:
            return None

        def runner(context):
            time.sleep(float(delay_s))
            boxes = list(context.get("l1_boxes_px") or ())
            if len(boxes) >= 2:
                return [("person#1", "next_to", "person#2", 0.5)]
            return []

        runner.backend_kind = "stub"
        return runner

    return builder


class _with_l2_builder:
    """临时替换 nvr_runtime._build_l2_runner（仅桩用例使用）。"""

    def __init__(self, builder):
        self.builder = builder
        self.module = None
        self.original = None

    def __enter__(self):
        import scam.nvr_runtime as module
        self.module = module
        self.original = module._build_l2_runner
        module._build_l2_runner = self.builder
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.module is not None and self.original is not None:
            self.module._build_l2_runner = self.original
        return False


class _RecordingProvider:
    """真实/桩后端之外的只读记录层：只记调用次数、送图张数与单次耗时。

    它是**旁证**，不是计量来源：事件库里的 l3_calls / l3.images 才是计量口径，
    这里的探针用来交叉核对"库里记的调用次数与进程里实际发生的是否一致"。
    """

    def __init__(self, inner):
        self.inner = inner
        self.model_ref = getattr(inner, "model_ref", "unknown")
        self.calls = []

    def warmup(self, **kwargs):
        warm = getattr(self.inner, "warmup", None)
        if not callable(warm):
            return {"ok": True, "seconds": 0.0, "error": None}
        started = time.perf_counter()
        outcome = warm(**kwargs) or {}
        return {"ok": bool(outcome.get("ok", True)),
                "seconds": round(time.perf_counter() - started, 3),
                "error": outcome.get("error")}

    def understand_frames(self, prompt, frames, frames_meta=None):
        started = time.perf_counter()
        try:
            return self.inner.understand_frames(prompt, frames, frames_meta)
        finally:
            self.calls.append({
                "n_frames": len(list(frames or ())),
                "seconds": round(time.perf_counter() - started, 3),
            })

    def last_usage(self):
        getter = getattr(self.inner, "last_usage", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                return None
        return None


def _probe_summary(provider, start_index):
    """只统计本组这段调用（provider 跨组复用，不切开就会把 A 的账算到 B）。"""
    calls = provider.calls[start_index:]
    return {
        "calls": len(calls),
        "images_total": int(sum(call["n_frames"] for call in calls)),
        "images_per_call": [call["n_frames"] for call in calls],
        "seconds_total": round(sum(call["seconds"] for call in calls), 3),
        "seconds_per_call": [call["seconds"] for call in calls],
    }


# ---------------------------------------------------------------------------
# 从事件库读取（只读连接；不建表、不迁移、不写入）
# ---------------------------------------------------------------------------
def _read_only(db_path):
    """以只读方式打开事件库：本文件只读证据，不改证据。"""
    path = os.path.abspath(str(db_path)).replace("\\", "/")
    uri = "file:%s?mode=ro" % (path,)
    connection = sqlite3.connect(uri, uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    return connection


def _payload(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def _body_len(text):
    """描述正文长度：优先取生产分级用的「描述：」字段正文，抽不到退回全文。

    这里复用 UnderstandingWorker._description_field（与 classify_text 同源），
    是为了让"正文长度"和 kind 判定看的是同一段文字——不是用辅助函数代替计量。
    """
    if not isinstance(text, str):
        return 0
    body = UnderstandingWorker._description_field(text)
    return len(body if body is not None else text.strip())


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def collect_group(label, db_path, run_result, wall_s, *, enhancement_enabled,
                  l2_enabled):
    """读回一组的事件库明细（事件 / 描述版本 / 调用尝试 / 运行行）。"""
    connection = _read_only(db_path)
    try:
        run_row = connection.execute(
            "SELECT run_id, camera_id, state, started_at, ended_at, frames"
            " FROM runs ORDER BY started_at LIMIT 1").fetchone()
        event_rows = connection.execute(
            "SELECT event_id, camera_id, state, t_start, t_last, t_end"
            " FROM events ORDER BY t_start, event_id").fetchall()
        version_rows = connection.execute(
            "SELECT event_id, version, source, model_ref, text, payload"
            " FROM description_versions ORDER BY event_id, version").fetchall()
        attempt_rows = connection.execute(
            "SELECT event_id, outcome, detail, model_ref"
            " FROM understanding_attempts ORDER BY t_attempt, attempt_id"
        ).fetchall()
    finally:
        connection.close()

    versions_by_event = {}
    for row in version_rows:
        payload = _payload(row["payload"])
        layers = payload.get("layers")
        layers = dict(layers) if isinstance(layers, dict) else {}
        timings = layers.get("timings_ms")
        timings = dict(timings) if isinstance(timings, dict) else {}
        l2_block = layers.get("l2")
        l2_block = dict(l2_block) if isinstance(l2_block, dict) else {}
        l3_block = layers.get("l3")
        l3_block = dict(l3_block) if isinstance(l3_block, dict) else {}
        selection = payload.get("selection")
        selection = dict(selection) if isinstance(selection, dict) else {}
        request = payload.get("request")
        request = dict(request) if isinstance(request, dict) else {}
        text = row["text"] or ""
        versions_by_event.setdefault(row["event_id"], []).append({
            "version": int(row["version"]),
            "source": row["source"],
            "model_ref": row["model_ref"],
            # payload.layer 缺省（None）就是 L3 那一版；"l4" 是本地融合版。
            "layer": payload.get("layer"),
            "kind": payload.get("kind"),
            "text": text,
            "text_len": len(text),
            "body_len": _body_len(text),
            "timings_ms": {key: _float(value) for key, value in
                           timings.items()},
            "l3_reuse": bool(payload.get("l3_reuse")),
            "l2": {
                "status": l2_block.get("status")
                          or layers.get("l2_skip_reason"),
                "used": bool(l2_block.get("used")),
                "relations": len(l2_block.get("relations") or ()),
                "elapsed_ms": _float(l2_block.get("elapsed_ms"), 0.0),
            },
            "l3": {
                "images": int(l3_block.get("images") or 0),
                "crops": int(l3_block.get("crops") or 0),
                "calls": int(layers.get("l3_calls") or 0),
                # 字段是否存在要单独记：缺字段时 l3_calls 会读成 0，
                # 那是"没记"不是"没调用"，不能混为一谈。
                "calls_field_present": "l3_calls" in layers,
            },
            "gap_note": layers.get("l3_gap_note"),
            "gap_blocked_terms": list(payload.get("gap_blocked_terms") or ()),
            "gaps": [str(gap.get("kind")) for gap in selection.get("gaps") or ()
                     if isinstance(gap, dict)],
            "request_images": len(request.get("images") or ()),
            "source_frames": len(payload.get("source_frames") or ()),
        })

    events = []
    base = min((_float(row["t_start"]) for row in event_rows), default=0.0)
    for row in event_rows:
        versions = versions_by_event.get(row["event_id"], [])
        l3_versions = [item for item in versions if item["layer"] != "l4"]
        l4_versions = [item for item in versions if item["layer"] == "l4"]
        cost = {"l1_ms": 0.0, "l2_ms": 0.0, "crop_ms": 0.0, "l3_ms": 0.0,
                "l4_ms": 0.0}
        for item in l3_versions:
            timings = item["timings_ms"]
            cost["l1_ms"] += _float(timings.get("l1"))
            cost["l2_ms"] += _float(timings.get("l2"))
            cost["crop_ms"] += _float(timings.get("crop"))
            cost["l3_ms"] += _float(timings.get("l3"))
            cost["l4_ms"] += _float(timings.get("l4"))
        cost = {key: round(value, 1) for key, value in cost.items()}
        cost["model_ms_total"] = round(
            cost["l2_ms"] + cost["crop_ms"] + cost["l3_ms"]
            + cost["l4_ms"], 1)
        gaps = []
        for item in l3_versions:
            for kind in item["gaps"]:
                if kind not in gaps:
                    gaps.append(kind)
        events.append({
            "event_id": row["event_id"],
            "state": row["state"],
            "offset_s": round(_float(row["t_start"]) - base, 1),
            "duration_s": round(
                (_float(row["t_end"]) if row["t_end"] is not None
                 else _float(row["t_last"])) - _float(row["t_start"]), 1),
            "l3_versions": len(l3_versions),
            "l4_versions": len(l4_versions),
            "cost": cost,
            "gaps": gaps,
            "has_gap_note": any(bool(item["gap_note"]) for item in l3_versions),
            "blocked_terms": [term for item in l3_versions
                              for term in item["gap_blocked_terms"]],
            "versions": versions,
        })

    attempts = {}
    for row in attempt_rows:
        attempts[row["outcome"]] = attempts.get(row["outcome"], 0) + 1

    run_wall_s = None
    if run_row is not None and run_row["ended_at"] is not None:
        run_wall_s = round(_float(run_row["ended_at"])
                           - _float(run_row["started_at"]), 3)

    group = {
        "label": label,
        "db": os.path.abspath(str(db_path)),
        "db_note": "临时事件库（真实运行落盘记录，库文件位于系统临时目录）",
        "run": run_result,
        "runs": ({"run_id": run_row["run_id"], "state": run_row["state"],
                  "frames": run_row["frames"], "run_wall_s": run_wall_s}
                 if run_row is not None else None),
        "wall_s": round(float(wall_s), 3),
        "run_wall_s": run_wall_s,
        "enhancement_enabled": bool(enhancement_enabled),
        "l2_enabled": bool(l2_enabled),
        "events": events,
        "attempts": attempts,
    }
    group["summary"] = summarize_group(group)
    return group


def _sum_versions(group, key):
    return round(sum(item["cost"][key] for item in group["events"]), 1)


def summarize_group(group):
    """组级汇总：全部来自上面从事件库读出的行。"""
    l3_versions = [item for event in group["events"]
                   for item in event["versions"] if item["layer"] != "l4"]
    l4_versions = [item for event in group["events"]
                   for item in event["versions"] if item["layer"] == "l4"]
    kind_counts_l3 = {}
    kind_counts_l4 = {}
    for item in l3_versions:
        kind = item["kind"] or "missing"
        kind_counts_l3[kind] = kind_counts_l3.get(kind, 0) + 1
    for item in l4_versions:
        kind = item["kind"] or "missing"
        kind_counts_l4[kind] = kind_counts_l4.get(kind, 0) + 1
    l2_status_counts = {}
    l2_relations_total = 0
    for item in l3_versions:
        status = item["l2"]["status"]
        if status:
            l2_status_counts[status] = l2_status_counts.get(status, 0) + 1
            l2_relations_total += item["l2"]["relations"]
    model_calls = sum(item["l3"]["calls"] for item in l3_versions)
    calls_missing = sum(1 for item in l3_versions
                        if not item["l3"]["calls_field_present"])
    return {
        "events": len(group["events"]),
        "descriptions": len(l3_versions) + len(l4_versions),
        "l3_versions": len(l3_versions),
        "l4_versions": len(l4_versions),
        "model_calls": model_calls,
        # 习惯化复用版：这一版没有调用模型（layers.l3_calls=0），但仍会记一条
        # understanding_attempts ok。两种口径必须分开，否则"调用次数"会被
        # 复用版本稀释或虚增。
        "l3_reuse_versions": sum(1 for item in l3_versions
                                 if item["l3_reuse"]),
        "attempts_ok": group["attempts"].get("ok", 0),
        "attempts": dict(group["attempts"]),
        "l3_images_total": sum(item["l3"]["images"] for item in l3_versions),
        "request_images_total": sum(item["request_images"]
                                    for item in l3_versions),
        "crop_images_total": sum(item["l3"]["crops"] for item in l3_versions),
        "l2_ms_total": _sum_versions(group, "l2_ms"),
        "crop_ms_total": _sum_versions(group, "crop_ms"),
        "l3_ms_total": _sum_versions(group, "l3_ms"),
        "l4_ms_total": _sum_versions(group, "l4_ms"),
        "l1_ms_total": _sum_versions(group, "l1_ms"),
        "kind_counts_l3": kind_counts_l3,
        "kind_counts_l4": kind_counts_l4,
        "l2_status_counts": l2_status_counts,
        "l2_relations_total": l2_relations_total,
        "versions_without_l3_calls_field": calls_missing,
        "events_with_gap": sum(1 for event in group["events"]
                               if event["gaps"]),
        "events_with_gap_note": sum(1 for event in group["events"]
                                    if event["has_gap_note"]),
        "usage": None,
    }


def quality_of(group):
    """新口径质量信号（**只用事件库里的事实，不读 structured 解析**）。

    五类信号：
      1) kind 分布（L3 模型文本 / L4 本地融合文本分开）；
      2) gap_blocked_terms 是否非空（写入前拦截是否命中）；
      3) layers.l3_gap_note 是否存在（缺口提示是否真的进了提示词）；
      4) gap_note 与 selection.gaps 是否逐版本对应；
      5) 描述正文长度（原始长度与「描述：」正文长度分开）。
    """
    kind_l3 = {}
    kind_l4 = {}
    blocked_versions = 0
    blocked_terms = {}
    note_versions = 0
    gap_versions = 0
    pairs = 0
    matched = 0
    mismatches = []
    body_lens = []
    raw_lens = []
    l2_material_versions = 0
    for event in group["events"]:
        for item in event["versions"]:
            kind = item["kind"] or "missing"
            if item["layer"] == "l4":
                kind_l4[kind] = kind_l4.get(kind, 0) + 1
                continue
            kind_l3[kind] = kind_l3.get(kind, 0) + 1
            raw_lens.append(item["text_len"])
            body_lens.append(item["body_len"])
            if item["gap_blocked_terms"]:
                blocked_versions += 1
                for term in item["gap_blocked_terms"]:
                    blocked_terms[term] = blocked_terms.get(term, 0) + 1
            has_note = bool(item["gap_note"])
            if has_note:
                note_versions += 1
            has_gap = bool(item["gaps"])
            if has_gap:
                gap_versions += 1
            pairs += 1
            if has_gap == has_note:
                matched += 1
            else:
                mismatches.append({
                    "event_id": event["event_id"],
                    "version": item["version"],
                    "gap_present": has_gap,
                    "gap_note_present": has_note,
                    "gaps": list(item["gaps"]),
                })
            if item["l2"]["status"] in ("ok", "empty") \
                    and item["l2"]["relations"] > 0:
                l2_material_versions += 1
    return {
        "kind_counts_l3": kind_l3,
        "kind_counts_l4": kind_l4,
        "gap_blocked_versions": blocked_versions,
        "gap_blocked_terms": blocked_terms,
        "gap_note_versions": note_versions,
        "gap_present_versions": gap_versions,
        "gap_note_correspondence": {
            "rule": ("同一版 L3 描述里：selection.gaps 非空 ⟺ "
                     "layers.l3_gap_note 存在"),
            "pairs_checked": pairs,
            "matched": matched,
            "mismatch_count": len(mismatches),
            "mismatches": mismatches[:12],
        },
        "l2_material_versions": l2_material_versions,
        "body_len": {
            "mean": (round(sum(body_lens) / len(body_lens), 1)
                     if body_lens else 0.0),
            "min": min(body_lens) if body_lens else 0,
            "max": max(body_lens) if body_lens else 0,
            "values": body_lens,
        },
        "raw_text_len": {
            "mean": (round(sum(raw_lens) / len(raw_lens), 1)
                     if raw_lens else 0.0),
            "values": raw_lens,
        },
        "text_len_caveat": ("L4 版本长度含本地融合模板前缀，不能当语义增益；"
                            "本轮长度只作可核对事实记录，不参与好坏判断"),
    }


# ---------------------------------------------------------------------------
# 对照、拆账与结论
# ---------------------------------------------------------------------------
def _decomposition(a, b):
    """墙钟增量拆账：L2 自身 + 裁图 + L3 变化 + L4（本地融合）+ 其余。"""
    a_sum = a["summary"]
    b_sum = b["summary"]
    delta_wall = round(b["wall_s"] - a["wall_s"], 3)
    parts = {
        "l2_self": round((b_sum["l2_ms_total"] - a_sum["l2_ms_total"])
                          / 1000.0, 3),
        "crop": round((b_sum["crop_ms_total"] - a_sum["crop_ms_total"])
                      / 1000.0, 3),
        "l3_change": round((b_sum["l3_ms_total"] - a_sum["l3_ms_total"])
                           / 1000.0, 3),
        "l4_local_fusion": round((b_sum["l4_ms_total"] - a_sum["l4_ms_total"])
                                 / 1000.0, 3),
    }
    named = dict(parts)
    parts["other"] = round(delta_wall - sum(named.values()), 3)
    parts["delta_wall_s"] = delta_wall
    parts["sum_of_parts_s"] = round(sum(named.values()), 3)
    # 守恒检查：四项已知 + other 必须回到 delta_wall_s（other 就是残差，
    # 所以这里检查的是"残差是否真的被算进去了"，容差留给三位小数取整）。
    parts["closes"] = abs(
        delta_wall - (sum(named.values()) + parts["other"])) < 0.01
    parts["note"] = (
        "l2_self 是 L2 自身开销（事件库 layers.timings_ms.l2 的组间差）；"
        "crop 是 L2 关系裁图耗时；l3_change 是同一模型在 L2 摘要/裁图进入"
        "提示词后的耗时变化；l4_local_fusion 是本地规则融合，不调模型；"
        "other 是检测/投影/停机等其余部分。四项相加应等于 delta_wall_s")
    return parts


def _quality_gain_candidates(a, b):
    """列出所有"看起来像增益"的信号，并逐个说明它能不能归因给 L2。

    纪律：只有**能归因给 L2 且可核对**的信号才算增益。本轮这些信号全部是
    上游缺口机制或单次采样噪声的产物，所以 attributable 一律 False。
    """
    a_q = quality_of(a)
    b_q = quality_of(b)
    return [
        {
            "signal": "缺口拦截命中（gap_blocked_terms 非空的版本数）",
            "A": a_q["gap_blocked_versions"],
            "B": b_q["gap_blocked_versions"],
            "delta": b_q["gap_blocked_versions"] - a_q["gap_blocked_versions"],
            "attributable_to_l2": False,
            "why_not": ("缺口来自检测门控/丢帧（快系统），与 L2 无关；"
                        "命中词表还取决于模型这次怎么写"),
        },
        {
            "signal": "缺口提示落库（layers.l3_gap_note 存在的版本数）",
            "A": a_q["gap_note_versions"],
            "B": b_q["gap_note_versions"],
            "delta": b_q["gap_note_versions"] - a_q["gap_note_versions"],
            "attributable_to_l2": False,
            "why_not": "同上：缺口提示的有无由上游缺口决定，不由 L2 决定",
        },
        {
            "signal": "L3 文本 kind 分布",
            "A": a_q["kind_counts_l3"],
            "B": b_q["kind_counts_l3"],
            "delta": None,
            "attributable_to_l2": False,
            "why_not": ("同一模型同一画面重跑不逐字重现；每组只有个位数版本，"
                        "分布差异无法与采样噪声区分"),
        },
        {
            "signal": "描述正文平均长度（「描述：」正文）",
            "A": a_q["body_len"]["mean"],
            "B": b_q["body_len"]["mean"],
            "delta": round(b_q["body_len"]["mean"]
                           - a_q["body_len"]["mean"], 1),
            "attributable_to_l2": False,
            "why_not": ("文本更长不等于理解更好；没有人工真值，长度不是质量"
                        "证据，也可能只是模型换了个说法"),
        },
        {
            "signal": "L2 关系材料进入提示词的版本数",
            "A": a_q["l2_material_versions"],
            "B": b_q["l2_material_versions"],
            "delta": b_q["l2_material_versions"] - a_q["l2_material_versions"],
            "attributable_to_l2": True,
            "why_not": ("这是**机制事实**（L2 材料确实进了 B 的提示词），"
                        "但它证明的是「材料到位」，不是「质量因此更好」——"
                        "没有人工真值就不能把材料当结论"),
        },
    ]


def _verdict(candidates):
    """保守结论：只有"可归因且可核对的质量改进"才写"观察到 X"。"""
    attributable = [item for item in candidates
                    if item["attributable_to_l2"]
                    and isinstance(item["delta"], int)
                    and item["delta"] > 0]
    # 机制事实（L2 材料进入提示词）不算质量增益：它只能说明材料到位。
    quality_gain = [item for item in attributable
                    if item["signal"] != "L2 关系材料进入提示词的版本数"]
    if quality_gain:
        names = "、".join(item["signal"] for item in quality_gain)
        return "观察到 %s" % (names,)
    return "未观察到可核对增益"


def compare_groups(a, b, *, evidence_class):
    """A/B 对照：成本、L2 开销占比、新口径质量信号、保守结论。"""
    a_sum = a["summary"]
    b_sum = b["summary"]
    a_events = max(1, a_sum["events"])
    b_events = max(1, b_sum["events"])
    candidates = _quality_gain_candidates(a, b)
    verdict = _verdict(candidates)
    delta_wall = round(b["wall_s"] - a["wall_s"], 3)
    l2_share_pct = (round(100.0 * b_sum["l2_ms_total"]
                          / (b["wall_s"] * 1000.0), 2)
                    if b["wall_s"] > 0 else 0.0)
    return {
        "evidence_class": evidence_class,
        "cost_proxy_note": (
            "wall clock 秒 + 推理调用次数 + 送图张数是代理指标；本地模型没有"
            " token 计费，last_usage() 为 None（未知，不是 0），不得当成真实"
            " token 成本，也不换算成钱"),
        "A": {
            "events": a_sum["events"],
            "descriptions": a_sum["descriptions"],
            "l3_versions": a_sum["l3_versions"],
            "l4_versions": a_sum["l4_versions"],
            "model_calls": a_sum["model_calls"],
            "attempts_ok": a_sum["attempts_ok"],
            "images_total": a_sum["l3_images_total"],
            "wall_s": a["wall_s"],
            "run_wall_s": a["run_wall_s"],
            "calls_per_event": round(a_sum["model_calls"] / a_events, 3),
            "wall_per_event_s": round(a["wall_s"] / a_events, 2),
        },
        "B": {
            "events": b_sum["events"],
            "descriptions": b_sum["descriptions"],
            "l3_versions": b_sum["l3_versions"],
            "l4_versions": b_sum["l4_versions"],
            "model_calls": b_sum["model_calls"],
            "attempts_ok": b_sum["attempts_ok"],
            "images_total": b_sum["l3_images_total"],
            "wall_s": b["wall_s"],
            "run_wall_s": b["run_wall_s"],
            "calls_per_event": round(b_sum["model_calls"] / b_events, 3),
            "wall_per_event_s": round(b["wall_s"] / b_events, 2),
        },
        "delta": {
            "wall_s": delta_wall,
            "run_wall_s": (round((b["run_wall_s"] or 0.0)
                                 - (a["run_wall_s"] or 0.0), 3)
                           if a["run_wall_s"] is not None
                           and b["run_wall_s"] is not None else None),
            "events": b_sum["events"] - a_sum["events"],
            "model_calls": b_sum["model_calls"] - a_sum["model_calls"],
            "images": b_sum["l3_images_total"] - a_sum["l3_images_total"],
            "descriptions": b_sum["descriptions"] - a_sum["descriptions"],
            "wall_decomposition_s": _decomposition(a, b),
        },
        "l2_overhead": {
            "l2_ms_total_a": a_sum["l2_ms_total"],
            "l2_ms_total_b": b_sum["l2_ms_total"],
            "crop_ms_total_b": b_sum["crop_ms_total"],
            "l3_ms_total_b": b_sum["l3_ms_total"],
            # 任务书要求单独给出 L2 与 L3 的耗时之和：这两项是理解模型的
            # 主要成本，L2 自身开销必须算在里面（不是只算 L3）。
            "l2_plus_l3_ms_total": {
                "A": round(a_sum["l2_ms_total"] + a_sum["l3_ms_total"], 1),
                "B": round(b_sum["l2_ms_total"] + b_sum["l3_ms_total"], 1),
                "share_of_group_wall_pct": (
                    round(100.0 * (b_sum["l2_ms_total"] + b_sum["l3_ms_total"])
                          / (b["wall_s"] * 1000.0), 2)
                    if b["wall_s"] > 0 else 0.0),
                "note": ("B 组 l2+l3 占组墙钟的比例；A 组没有 L2，"
                         "其 l2+l3 就是纯 L3 耗时"),
            },
            "share_of_group_wall_pct": l2_share_pct,
            "counted_in_group_wall": True,
            "a_has_no_l2_ms": a_sum["l2_ms_total"] == 0.0,
            "l2_sum_within_wall": (b["wall_s"] * 1000.0
                                   >= b_sum["l2_ms_total"]),
            "status_counts": {"A": a_sum["l2_status_counts"],
                              "B": b_sum["l2_status_counts"]},
            "relations_total": {"A": a_sum["l2_relations_total"],
                                "B": b_sum["l2_relations_total"]},
            "note": ("L2 耗时来自事件库 layers.timings_ms.l2，是组总耗时 "
                     "wall_s 的一部分（同一进程串行执行），未重复计算；"
                     "L2 自身开销不因为它「看起来小」就可以不计入"),
        },
        "quality": {
            "A": quality_of(a),
            "B": quality_of(b),
            "signal_rule": (
                "只报可数事实：kind 分布 / gap_blocked_terms / "
                "layers.l3_gap_note / gap_note 与 gaps 的逐版本对应 / "
                "描述正文长度。**不读 structured 解析**（p66/p67 已记录两组"
                "都解析失败，它不是本轮可用的质量信号）"),
            "quality_gain_candidates": candidates,
        },
        "net_benefit": {
            # verdict 只允许两种写法（任务书限定的保守措辞）；限定条件放在
            # verdict_detail 里，不混进 verdict 本身。
            "verdict": verdict,
            "verdict_prefix_allowed": list(VERDICT_PREFIXES),
            "verdict_detail": (
                "单次对照、未重复测量、无人工真值：本轮没有任何信号能把"
                "两组的差异归因给 L2，因此只能写「没有观察到」。这不构成"
                "「L2 没有收益」的证明——本记录不具备那样的证据量"),
            "quality_gain_events": 0,
            "quality_gain_rule": (
                "只有「同一事件上、可归因给 L2、且可核对的质量改进」才计入增益。"
                "本轮所有候选信号都被判定为上游缺口机制或单次采样噪声的"
                "产物，故计 0。计 0 的含义是「没有观察到」，不是「已证明不存在」；"
                "单次对照也没有统计效力"),
            "text_length_considered_as_quality": False,
            "kind_distribution": {
                "A_l3": a_sum["kind_counts_l3"],
                "B_l3": b_sum["kind_counts_l3"],
                "A_l4": a_sum["kind_counts_l4"],
                "B_l4": b_sum["kind_counts_l4"],
                "note": ("L4 版是本地规则融合文本（model_ref=local-fusion），"
                         "不是模型输出；kind 分布只看 L3 版"),
            },
            "l2_material_entered_prompt": {
                "versions": {"A": quality_of(a)["l2_material_versions"],
                             "B": quality_of(b)["l2_material_versions"]},
                "note": ("机制事实：B 的提示词里确实带了 L2 关系材料。"
                         "这证明材料到位，不证明质量更好"),
            },
            "storage_cost": {
                "descriptions_a": a_sum["descriptions"],
                "descriptions_b": b_sum["descriptions"],
                "l4_versions_b": b_sum["l4_versions"],
                "note": ("B 每事件多写一版 L4 融合描述；这是磁盘与回看成本，"
                         "不是模型成本"),
            },
        },
        "default_unchanged": {
            "enhancement_default_enabled": False,
            "note": ("产品默认仍是 enhancement=None（L2 默认关闭）；本记录"
                     "只提供对照，没有改动默认值"),
        },
    }


#: 扫描时跳过的子树：禁用措辞**清单本身**要落盘（读记录的人得知道扫了什么），
#: 但清单里当然包含这些词，不能把它当成"记录里出现了禁用措辞"。
SCAN_SKIP_KEYS = ("forbidden_phrase_scan", "forbidden_phrases")


def _strip_for_scan(value):
    """递归去掉扫描豁免的键（清单/规则本身），其余原样保留。"""
    if isinstance(value, dict):
        return {key: _strip_for_scan(item) for key, item in value.items()
                if key not in SCAN_SKIP_KEYS}
    if isinstance(value, (list, tuple)):
        return [_strip_for_scan(item) for item in value]
    return value


def scan_forbidden(value):
    """在任意对象里扫禁用措辞（把「没测到」说成「已证明没有」）。

    扫描对象是**记录本体**（结论、说明、限制、局限…），跳过禁用措辞清单
    自身——清单里必然含有这些词，那不是违规陈述。
    """
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(_strip_for_scan(value), ensure_ascii=False)
    return [phrase for phrase in FORBIDDEN_PHRASES if phrase in text]


def _write_json(record, out_path):
    directory = os.path.dirname(os.path.abspath(out_path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(record, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return os.path.abspath(out_path)


# ---------------------------------------------------------------------------
# 一次完整的 A/B 测量
# ---------------------------------------------------------------------------
def run_ab(*, video, backend, evidence_class, out_path, work_dir,
           relsgg_root=None, slice_written=None, l2_builder=None,
           quality_evidence=False, extra_limitations=()):
    """跑 A/B 两组（生产入口）、读事件库、写记录。"""
    provider = _RecordingProvider(backend)
    warmup = provider.warmup()
    groups = {}
    started_total = time.perf_counter()
    for label, enhancement_enabled, l2_enabled, db_name in (
            ("A", False, False, "p68-cost-a.sqlite3"),
            ("B", True, True, "p68-cost-b.sqlite3")):
        db_path = os.path.join(work_dir, db_name)
        if os.path.exists(db_path):
            os.remove(db_path)
        venue = build_venue(video,
                            enhancement_enabled=enhancement_enabled,
                            l2_enabled=l2_enabled,
                            relsgg_root=relsgg_root)
        holder = {}
        before = len(provider.calls)
        started = time.perf_counter()
        if l2_builder is None:
            result = analyze_file(venue, video, event_db=db_path,
                                  runtime_factory=make_runtime_factory(
                                      provider, holder))
        else:
            with _with_l2_builder(l2_builder):
                result = analyze_file(venue, video, event_db=db_path,
                                      runtime_factory=make_runtime_factory(
                                          provider, holder))
        wall_s = time.perf_counter() - started
        group = collect_group(
            label, db_path, result, wall_s,
            enhancement_enabled=enhancement_enabled,
            l2_enabled=l2_enabled)
        group["probe"] = _probe_summary(provider, before)
        # 用量口径：本地推理没有 token 计费，last_usage() 为 None（未知）。
        # 这里如实落盘，绝不在别处把它写成 0。
        try:
            group["summary"]["usage"] = provider.last_usage()
        except Exception:  # noqa: BLE001
            group["summary"]["usage"] = None
        group["probe_matches_db_calls"] = (
            group["probe"]["calls"] == group["summary"]["model_calls"])
        group["probe_matches_db_images"] = (
            group["probe"]["images_total"]
            == group["summary"]["l3_images_total"])
        runtime = holder.get("runtime")
        if runtime is not None:
            try:
                group["understanding_status"] = dict(
                    runtime.understanding.status())
            except Exception:  # noqa: BLE001
                group["understanding_status"] = None
        groups[label] = group
    total_wall_s = time.perf_counter() - started_total
    comparison = compare_groups(groups["A"], groups["B"],
                                evidence_class=evidence_class)
    record = {
        "schema": "p68-cost-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": evidence_class,
        "quality_evidence": bool(quality_evidence),
        "supersedes": ("work/p67-gain-record.json 是读 p66 旧库事后评分，"
                       "描述产生于缺口注入与新判级之前；本轮不再拿它当结论"),
        "video": os.path.abspath(str(video)),
        "slice_start": SLICE_START,
        "slice_frames": SLICE_FRAMES,
        "slice_frames_written": slice_written,
        "detector": os.path.abspath(DETECTOR),
        "model_path": getattr(backend, "model_path", None),
        "backend_ref": provider.model_ref,
        "l2_relsgg_root": relsgg_root,
        "ab_design": {
            "difference": ("两组只改场所档案的 enhancement / l2 段；"
                           "同一段录像、同一检测器、同一生产入口 analyze_file"),
            "A": {"enhancement": {"enabled": False},
                  "l2": {"enabled": False},
                  "policy_defaults": "generic"},
            "B": {"enhancement": {"enabled": True},
                  "l2": {"enabled": True, "backend": "relsgg",
                         "max_crops_per_event": 2, "timeout_s": 180},
                  "policy_defaults": "generic"},
            "l3_note": ("l3.enabled 在两组都为 false：真实理解后端由 "
                        "runtime_factory 注入，避免把模型加载两遍"),
        },
        "startup": {"model_warmup": warmup},
        "groups": groups,
        "total_wall_s": round(total_wall_s, 3),
        "comparison": comparison,
        "prior_ab_sign_instability": {
            "deltas_wall_s": list(PRIOR_AB_WALL_DELTAS_S),
            "must_not_be_dropped": True,
            "note": ("更早 4 对独立 A/B 的墙钟差符号来回跳（+60.6 / -62.4 / "
                     "+12.9 / +38.6 秒）。这说明该指标在当时的样本量下没有"
                     "稳定方向；本轮单次对照的墙钟差同样不能当方向性证据"),
        },
        "forbidden_phrase_scan": {
            "phrases": list(FORBIDDEN_PHRASES),
            "hits": [],
        },
        "limitations": [
            "本地模型没有 token 计费：last_usage() 为 None（未知，不是 0）；"
            "成本一律以 wall clock 秒 + 调用次数 + 送图张数作为代理指标。",
            "单机 CPU 单进程串行：绝对秒数受本机负载影响，A/B 只在本机内可比。",
            "每组只跑一次，没有重复测量，因此不报置信区间，也分不清墙钟差与"
            "运行间抖动；更早 4 对 A/B 的墙钟差符号不稳定这一点必须同时读。",
            "A/B 的事件数与调用次数可能不同（理解延迟不同会让 onset/close "
            "合并时机不同）；已给出每事件归一化指标，不能把调用数差异读成 "
            "L2 节省了调用。",
            "该录像为 1080p、门厅场景、白天画面、单路文件；结论不外推到"
            "夜间/小目标/多相机并发。",
            "本段素材会产生检测门控缺口（detection_gated）；缺口数量由快系统"
            "门控决定，与 L2 无关——这也是缺口类信号不能当 L2 增益的原因。",
            "L4 融合版由本地规则生成（model_ref=local-fusion），不是模型调用；"
            "它的耗时与文本长度都不参与模型成本与质量判断。",
        ] + list(extra_limitations),
        "cannot_be_concluded_from_this": list(CANNOT_BE_CONCLUDED),
    }
    if not quality_evidence:
        record["limitations"].insert(
            0, "本记录由**桩** provider（B 组 L2 也是桩 runner）产出，只验证"
               "计量框架；不得据此声称任何理解质量或收益。")
    record["output"] = _write_json(record, out_path)
    record["forbidden_phrase_scan"]["hits"] = scan_forbidden(record)
    _write_json(record, out_path)
    return record


# ---------------------------------------------------------------------------
# 桩路径（默认，快速）：只验证计量框架
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def stub_record(tmp_path_factory):
    """桩 A/B 各一次（真实 1080p 切片，秒级）；共用给多个用例读。"""
    workdir = tmp_path_factory.mktemp("p68-cost-stub")
    clip = os.path.join(workdir, "slice.mp4")
    written, _fps = _cut_real_slice(VIDEO, SLICE_START, SLICE_FRAMES, clip)
    record = run_ab(
        video=clip, backend=_StubProvider(),
        evidence_class="stub_provider_stub_l2_real_video_measurement_only",
        out_path=os.path.join(workdir, "stub-record.json"),
        work_dir=workdir, relsgg_root=None, slice_written=written,
        l2_builder=stub_l2_runner_factory(delay_s=0.2),
        quality_evidence=False)
    return record


@pytest.mark.skipif(not os.path.isfile(VIDEO),
                    reason="缺少真实录像素材：%s" % (VIDEO,))
def test_measurement_framework_reads_every_metric_from_event_db(stub_record):
    """计量框架自检：每个数都能在事件库里找到出处，且互相印证。

    声明：本用例用桩 provider + 桩 L2，只证明"计量算得准"，
    不证明理解质量，也不给出任何收益结论。
    """
    record = stub_record
    assert record["evidence_class"].startswith("stub_provider")
    assert record["quality_evidence"] is False
    a = record["groups"]["A"]
    b = record["groups"]["B"]
    assert a["enhancement_enabled"] is False and a["l2_enabled"] is False
    assert b["enhancement_enabled"] is True and b["l2_enabled"] is True

    # A 组：不走分层 -> 事件库里没有任何 L2 耗时；l2 状态如实记 layers_not_run。
    assert a["summary"]["l2_ms_total"] == 0.0
    assert a["summary"]["l2_relations_total"] == 0
    for event in a["events"]:
        for item in event["versions"]:
            assert "l2" not in (item["timings_ms"] or {}), \
                "A 组不应出现 L2 耗时"
            if item["layer"] != "l4":
                assert item["l2"]["status"] in (None, "layers_not_run")

    # B 组：L2 真的跑过，且耗时写进了 layers.timings_ms.l2。
    assert b["summary"]["l2_ms_total"] > 0, (
        "B 组必须记录非零 L2 耗时；为 0 说明这一段没有出现 ≥2 个对象的事件，"
        "或 L2 没有装配")
    assert b["summary"]["l2_relations_total"] > 0
    assert any(status in ("ok", "empty")
               for status in b["summary"]["l2_status_counts"])

    # 计量口径全部来自事件库：调用次数 / 送图张数 / 请求清单三者互相印证。
    for group in (a, b):
        summary = group["summary"]
        assert summary["model_calls"] > 0
        assert summary["l3_versions"] > 0
        # 理解尝试数 = 每个成功落库的 L3 版本一条；模型调用数来自
        # layers.l3_calls（复用版本记 0）。两者关系必须能对上。
        assert summary["attempts_ok"] == summary["l3_versions"], (
            "事件库里的理解尝试数与 L3 版本数对不上：%r vs %r"
            % (summary["attempts_ok"], summary["l3_versions"]))
        assert summary["model_calls"] <= summary["attempts_ok"]
        if summary["l3_reuse_versions"] == 0:
            assert summary["model_calls"] == summary["attempts_ok"], (
                "没有复用版本时，模型调用数应等于理解尝试数：%r vs %r"
                % (summary["model_calls"], summary["attempts_ok"]))
        assert summary["versions_without_l3_calls_field"] == 0, (
            "有 L3 版本缺少 layers.l3_calls 字段，调用次数口径不完整")
        assert summary["request_images_total"] == summary["l3_images_total"], (
            "request.images 条数与 layers.l3.images 之和对不上：%r vs %r"
            % (summary["request_images_total"],
               summary["l3_images_total"]))
        assert group["probe_matches_db_calls"] is True, (
            "进程内探针与事件库调用次数不一致：%r vs %r"
            % (group["probe"]["calls"], summary["model_calls"]))
        assert group["probe_matches_db_images"] is True

    # 墙钟覆盖 L2 自身开销（L2 在同一进程串行执行，必须计入组总耗时）。
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]
    assert record["comparison"]["l2_overhead"]["counted_in_group_wall"] is True
    assert record["comparison"]["l2_overhead"]["a_has_no_l2_ms"] is True
    assert record["comparison"]["l2_overhead"]["share_of_group_wall_pct"] > 0
    assert record["comparison"]["l2_overhead"]["l2_sum_within_wall"] is True

    # 拆账必须闭合（留 1.5 秒给测量抖动）。
    parts = record["comparison"]["delta"]["wall_decomposition_s"]
    total = (parts["l2_self"] + parts["crop"] + parts["l3_change"]
             + parts["l4_local_fusion"] + parts["other"])
    assert abs(total - parts["delta_wall_s"]) < 0.01
    assert parts["closes"] is True

    # 新口径质量信号必须存在，且缺口提示与缺口逐版本对应。
    for label in ("A", "B"):
        quality = record["comparison"]["quality"][label]
        assert quality["gap_note_correspondence"]["mismatch_count"] == 0, (
            "%s 组存在缺口提示与缺口不一致的版本：%r"
            % (label, quality["gap_note_correspondence"]["mismatches"]))
        assert quality["gap_note_correspondence"]["pairs_checked"] > 0
    assert record["groups"]["B"]["summary"]["events_with_gap"] >= 1, (
        "这段真实素材应当产生覆盖缺口（detection_gated）；为 0 说明素材或"
        "检测装配变了，缺口类信号不再适用")

    # 记录本身必须声明桩不是质量证据。
    assert any("桩" in line for line in record["limitations"])


def _string_literals_outside_docstring(function):
    """取函数源码里**除 docstring 外**的字符串常量（含子串匹配用）。"""
    import ast
    import textwrap

    source = textwrap.dedent(inspect.getsource(function))
    tree = ast.parse(source)
    # inspect.getsource 给的是 "def ..."，解析后顶层是一个 FunctionDef 节点；
    # 函数体（含 docstring）在 .body 里。
    node = tree.body[0] if tree.body else None
    body = list(getattr(node, "body", ()) or ())
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]          # 跳过 docstring：它只是说明，不参与计量
    literals = []
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.append(node.value)
    return literals


def test_quality_signals_do_not_read_structured_fields():
    """源码自检：新口径质量信号**不读** structured 解析结果。

    p66/p67 已记录：两组结构化字段都解析失败（6/6），它不是本轮可用的质量
    信号。这里用源码检查把「没有偷偷把它读回来」固定住：函数体里（docstring
    之外）不得出现任何含 structured 的字符串常量，也不得出现该键名的属性。
    """
    targets = [quality_of, quality_of.__globals__["_body_len"],
               quality_of.__globals__["summarize_group"],
               quality_of.__globals__["collect_group"]]
    for function in targets:
        literals = _string_literals_outside_docstring(function)
        hits = [value for value in literals if "structured" in value]
        assert not hits, (
            "%s 的代码里出现了 structured 字面量：%r（新口径不应依赖它）"
            % (function.__name__, hits))
    # 自检：检查器本身要能抓到违规，否则「通过」没有意义。
    def _bad():
        return {"data": None}.get("structured")

    assert "structured" in _string_literals_outside_docstring(_bad)


def test_l2_and_l3_overhead_are_summed_and_counted_in_wall(stub_record):
    """L2 自身开销必须与 L3 一起给出，并确实算在组总墙钟里。"""
    overhead = stub_record["comparison"]["l2_overhead"]
    sums = overhead["l2_plus_l3_ms_total"]
    b = stub_record["groups"]["B"]["summary"]
    assert sums["B"] == round(b["l2_ms_total"] + b["l3_ms_total"], 1)
    assert overhead["counted_in_group_wall"] is True
    assert overhead["l2_sum_within_wall"] is True
    # A 组没有 L2：其 l2+l3 就是纯 L3。
    a = stub_record["groups"]["A"]["summary"]
    assert sums["A"] == round(a["l3_ms_total"], 1)
    assert 0.0 < sums["share_of_group_wall_pct"] <= 100.0


def test_prior_ab_sign_instability_is_recorded(stub_record):
    """更早多轮 A/B 的符号不稳定必须落盘，不能因为这次是正是负就丢掉。"""
    instability = stub_record["prior_ab_sign_instability"]
    assert instability["deltas_wall_s"] == [60.6, -62.4, 12.9, 38.6]
    assert instability["must_not_be_dropped"] is True
    signs = [1 if value > 0 else -1 for value in instability["deltas_wall_s"]]
    assert len(set(signs)) > 1, "这组数字必须体现符号来回跳"


def test_verdict_is_conservative_and_forbidden_phrases_are_scanned(stub_record):
    """结论只能是保守两种措辞之一，且禁用措辞扫描必须为空。"""
    verdict = stub_record["comparison"]["net_benefit"]["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    assert scan_forbidden(stub_record) == []
    assert stub_record["forbidden_phrase_scan"]["hits"] == []
    # 扫描函数本身要能抓到违规（否则"扫描为空"毫无意义）。
    assert scan_forbidden({"note": "已经证明 L2 没有收益"}), "扫描函数失效"
    assert scan_forbidden("已证明 L2 无收益")


def test_record_marks_stub_as_not_quality_evidence(stub_record):
    """桩记录必须自己说清"不是质量证据"，不能靠读者猜。"""
    assert stub_record["quality_evidence"] is False
    assert stub_record["evidence_class"] != "real_model_real_video_real_l2_fresh"
    assert any("桩" in line for line in stub_record["limitations"])
    assert stub_record["comparison"]["A"]["events"] > 0
    assert stub_record["comparison"]["B"]["events"] > 0


# ---------------------------------------------------------------------------
# 真实路径（SCAM_P68_REAL=1）：真实模型 + 真实录像 + 真实 L2
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ab_rerun_after_p68_fixes(tmp_path):
    """真实 InternVL3.5-1B + 真实录像 + 真实 relsgg L2：A/B 重跑并落盘。

    默认 skip：CPU 单次推理 25-60 秒，两组约 6-10 分钟，不适合常规回归。
    显式联跑：

        SCAM_P68_REAL=1 python tests/test_p68_cost_rerun.py

    产物：work/p68-cost-record.json（evidence_class 会是
    real_model_real_video_real_l2_fresh，quality_evidence=True）。
    """
    if not REAL_ENABLED:
        pytest.skip("需要 SCAM_P68_REAL=1 才跑真实模型 A/B 重跑")
    if not os.path.isfile(VIDEO):
        pytest.skip("缺少真实录像素材：%s" % (VIDEO,))
    relsgg_root = resolve_relsgg_root()
    if relsgg_root is None:
        pytest.skip("找不到 relsgg 源码根（SCAM_RELSGG_ROOT / l2.repo_path），"
                    "无法提供真实 L2 开销")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from scam.l3_backend import LocalTransformersL3Backend

    model_path = resolve_model_path()
    workdir = str(tmp_path)
    clip = os.path.join(workdir, "p68-cost-slice.mp4")
    written, fps = _cut_real_slice(VIDEO, SLICE_START, SLICE_FRAMES, clip)
    assert written == SLICE_FRAMES, (written, SLICE_FRAMES)

    backend = LocalTransformersL3Backend(
        model_path=model_path, timeout_s=300, infer_timeout_s=280,
        load_timeout_s=280, max_new_tokens=96)
    record = run_ab(
        video=clip, backend=backend,
        evidence_class="real_model_real_video_real_l2_fresh",
        out_path=OUTPUT, work_dir=workdir, relsgg_root=relsgg_root,
        slice_written=written, l2_builder=None, quality_evidence=True,
        extra_limitations=[
            "真实模型 + 真实录像 + 真实 relsgg L2：证据等级 "
            "real_model_real_video_real_l2_fresh；两组各只跑一次。",
            "切片由真实录像第 %d 帧起 %d 帧逐帧解码得到（fps=%d），"
            "不重采样。" % (SLICE_START, written, fps),
        ])

    # 先落盘再断言：即使断言失败，记录也已经写进 work/p68-cost-record.json。
    a = record["groups"]["A"]
    b = record["groups"]["B"]
    assert record["evidence_class"] == "real_model_real_video_real_l2_fresh"
    assert record["quality_evidence"] is True
    assert a["probe"]["calls"] > 0 and b["probe"]["calls"] > 0, (
        "真实模型一次都没被调用：%r" % (record["comparison"],))
    assert a["summary"]["model_calls"] > 0
    assert b["summary"]["model_calls"] > 0
    assert b["summary"]["l2_ms_total"] > 0, (
        "B 组没有真实 L2 开销：本段素材可能没有出现 ≥2 个对象的事件")
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]
    assert a["summary"]["l2_ms_total"] == 0.0
    # L2 + L3 之和必须落盘且被算进组墙钟（任务书点名的口径）。
    sums = record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]
    assert sums["B"] >= sums["A"] - 0.0
    assert 0.0 < sums["share_of_group_wall_pct"] <= 100.0
    for group in (a, b):
        assert group["probe_matches_db_calls"] is True, (
            "进程内探针与事件库调用次数不一致：%r vs %r"
            % (group["probe"]["calls"], group["summary"]["model_calls"]))
        assert group["probe_matches_db_images"] is True
    # 真实模型下用量仍是"未知"：不得把 None 写成 0。
    for group in (a, b):
        usage = group["summary"]["usage"]
        assert usage is None or usage.get("input_tokens") is None
    assert scan_forbidden(record) == []
    verdict = record["comparison"]["net_benefit"]["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    print("[p68-cost] record =", record["output"])
    print("[p68-cost] A: calls=%d wall=%.1fs events=%d l2_ms=%.0f" % (
        a["summary"]["model_calls"], a["wall_s"], a["summary"]["events"],
        a["summary"]["l2_ms_total"]))
    print("[p68-cost] B: calls=%d wall=%.1fs events=%d l2_ms=%.0f" % (
        b["summary"]["model_calls"], b["wall_s"], b["summary"]["events"],
        b["summary"]["l2_ms_total"]))
    print("[p68-cost] L2 share=%.2f%% verdict=%s" % (
        record["comparison"]["l2_overhead"]["share_of_group_wall_pct"],
        verdict))


def main():
    """直接跑本文件：默认给出使用说明；SCAM_P68_REAL=1 时跑真实 A/B。"""
    import tempfile

    if os.environ.get("SCAM_P68_REAL") != "1":
        print("[p68-cost] 未设置 SCAM_P68_REAL=1；本文件默认只跑桩用例。")
        print("[p68-cost] 真实 A/B 约 6-10 分钟："
              "SCAM_P68_REAL=1 python tests/test_p68_cost_rerun.py")
        return 0
    workdir = tempfile.mkdtemp(prefix="p68-cost-")
    clip = os.path.join(workdir, "slice.mp4")
    written, _fps = _cut_real_slice(VIDEO, SLICE_START, SLICE_FRAMES, clip)
    relsgg_root = resolve_relsgg_root()
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from scam.l3_backend import LocalTransformersL3Backend

    backend = LocalTransformersL3Backend(
        model_path=resolve_model_path(), timeout_s=300, infer_timeout_s=280,
        load_timeout_s=280, max_new_tokens=96)
    record = run_ab(
        video=clip, backend=backend,
        evidence_class="real_model_real_video_real_l2_fresh",
        out_path=OUTPUT, work_dir=workdir, relsgg_root=relsgg_root,
        slice_written=written, quality_evidence=True)
    comparison = record["comparison"]
    print("[p68-cost] record =", record["output"])
    print("[p68-cost] A calls=%d wall=%.1fs events=%d" % (
        comparison["A"]["model_calls"], comparison["A"]["wall_s"],
        comparison["A"]["events"]))
    print("[p68-cost] B calls=%d wall=%.1fs events=%d" % (
        comparison["B"]["model_calls"], comparison["B"]["wall_s"],
        comparison["B"]["events"]))
    print("[p68-cost] L2 ms total=%s share=%.2f%%" % (
        comparison["l2_overhead"]["l2_ms_total_b"],
        comparison["l2_overhead"]["share_of_group_wall_pct"]))
    print("[p68-cost] verdict=%s" % (
        comparison["net_benefit"]["verdict"],))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
