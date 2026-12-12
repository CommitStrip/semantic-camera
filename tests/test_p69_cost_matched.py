# -*- coding: utf-8 -*-
"""第 69 轮 · 成本线（条线 C）：用**与质量终盘相同的检测配置**重跑 A/B 收益对照。

为什么必须重跑
--------------
work/p68-cost-record.json（2026-11-27 23:36:53）用的是 rtmdet-tiny-coco，
而质量终盘 work/p68-quality-record.json 用的是 rtmdet-m-person + classes=
["person"]。同一段素材上两种权重的命中率差一个量级（tiny-coco 0.275 /
m-person 1.000，证据 work/p68-detector-capability.json），检测能力的缺口会
污染下游 L2 的输入，进而污染"质量/成本"的证据语义。所以 p68 的成本记录
**只作历史对照，不能当终局**；本轮用同一套检测配置重跑。

A/B 设计（只改场所档案的一段）
------------------------------
同一段真实录像切片（Burglary033-1080p.mp4 第 155 帧起 40 帧，与质量终盘
同一段），同一生产入口 scam.nvr_runtime.analyze_file，同一检测器
（rtmdet-m-person，engine="rtmdet"，classes=["person"]，置信度用生产默认值，
不额外覆盖——覆盖了就不是"同一检测配置"了）：

  A 组：enhancement={"enabled": False} + l2={"enabled": False}
        + policy_defaults="generic"
  B 组：enhancement={"enabled": True}
        + l2={"enabled": True, "backend": "relsgg"} + policy_defaults="generic"

真实 / 桩的边界（不许拿桩当证据）
---------------------------------
* test_real_ab_with_quality_terminal_detector（需 SCAM_P69_REAL=1）用**真实
  InternVL3_5-1B-Instruct**（本机 HF 快照，离线）+ **真实录像** + **真实
  relsgg L2**。产物即 work/p69-cost-record.json，证据等级
  real_model_real_video_real_l2_fresh。
* 其余用例用**桩 provider**（固定文本，不加载理解模型）；B 组的 L2 runner
  也被换成**桩 runner**。它们只验证"计量框架能不能把事件库里的数读准"，
  **不构成任何理解质量或收益证据**；记录的 evidence_class 与
  quality_evidence 会写明 stub / False。

计量口径（全部从**事件库**的原始行读，不经辅助函数自证）
---------------------------------------------------------
- 事件数：events 表行数；描述版本数 / L3 版本数 / L4 版本数：
  description_versions 按 payload.layer 划分（layer 缺省 = L3；"l4" = 本地
  规则融合版）；
- 模型调用次数：L3 版本 payload.layers.l3_calls 求和，并与
  understanding_attempts 里 outcome='ok' 的行数交叉核对；进程内探针只作
  旁证，不作计量来源；
- 送图总张数：L3 版本 payload.layers.l3.images 求和，并与
  payload.request.images 条数交叉核对；
- 墙钟：analyze_file 外层计时 + runs.started_at/ended_at 的库内时长双记；
- 分层耗时：payload.layers.timings_ms 的 l1/l2/crop/l3/l4。L4 版本与它对应
  的 L3 版本带的是**同一份** timings_ms（同一次 pipeline.run 的产物），
  因此成本只对 L3 版本求和，重复版本不重复计账；
- 保留库：运行库复制到 work/p69-cost-a.sqlite3 / work/p69-cost-b.sqlite3，
  记录复制后的路径 + sha256 + 字节数，并从**复制件**重新读一遍核对。

本轮必须写清的一个结构事实
--------------------------
L2 关系推理要求 ≥2 个对象框（p3_pipeline: fewer_than_two_boxes →
skipped_insufficient_input）。这段素材里只有一个行人，m-person 逐帧能出框
（1.000 命中率），但每个送审帧最多 1 个已确认目标，因此 B 组的 L2 全部落在
skipped_no_boxes / skipped_insufficient_input，**L2 自身开销实测为 0 ms**。
这必须如实记成"输入不适用"，不能读成"L2 很快"，更不能读成"L2 没有收益"。
记录里 l2_exercise 段把这条结构事实用的原始计数钉住，测试逐条核对。

结论纪律
--------
verdict 只能是"未观察到可核对增益"或"观察到 X"，并写明单次对照、未重复
测量。**绝不写"已经证明 L2 没有收益"**——本文件自带禁用措辞扫描，扫到就让
用例失败。更早 4 对独立 A/B 的墙钟差符号不稳定（+60.6 / -62.4 / +12.9 /
+38.6 秒），这组数字必须随记录落盘（prior_ab_sign_instability），不能因为
"这次是正/负"就把它丢掉。

直接联跑（真实模型，约 6-10 分钟）：

    SCAM_P69_REAL=1 python tests/test_p69_cost_matched.py
"""

from __future__ import annotations

import hashlib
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

#: 真实录像（1080p）。320x240 的 slow1fps 会被 MIN_FRAME_PIXELS 拒收。
VIDEO = os.path.join(REPO, "work", "bench-material", "Burglary033-1080p.mp4")

#: 与质量终盘同一个检测权重：人物专用单类权重。换权重会让 n_boxes 大面积 0，
#: 质量/成本证据语义被检测能力污染（证据 work/p68-detector-capability.json）。
DETECTOR = os.path.join(REPO, "work", "detector-candidates",
                        "rtmdet-m-person.onnx")
DETECTOR_CLASSES = ["person"]

#: 真实理解模型（本机 HF 缓存快照，离线加载，绝不下载）。
DEFAULT_MODEL_SNAPSHOT = (
    "C:/Users/Mr.X/.cache/huggingface/hub/"
    "models--OpenGVLab--InternVL3_5-1B-Instruct/snapshots/"
    "5648fa26ff23acaba53588936d9f1dfaf305f522")

#: L2（relsgg）源码根：上游不是 PyPI 包，只能从源码目录导入。
DEFAULT_RELSGG_ROOTS = ("D:/Program/Zcode/RelateAnything",)

#: 切片：第 155 帧起 40 帧（与质量终盘同一段）。
SLICE_START = 155
SLICE_FRAMES = 40

#: 真实门禁。默认 skip：CPU 单次推理 25-60 秒，两组约 6-10 分钟。
REAL_ENABLED = os.environ.get("SCAM_P69_REAL") == "1"

#: 记录产物（只有真实用例写这里；桩用例写到临时目录）。
OUTPUT = os.path.join(REPO, "work", "p69-cost-record.json")

#: 可保留的隔离库（**本轮新增的交付物**：上一轮的库已被系统临时目录清掉，
#: 数字只剩 JSON——那是缺陷，不可重复）。
PRESERVED_DB = {
    "A": os.path.join(REPO, "work", "p69-cost-a.sqlite3"),
    "B": os.path.join(REPO, "work", "p69-cost-b.sqlite3"),
}

#: 本轮真实运行的证据日志（**由本文件确定性写出**，UTF-8/LF）。
#: 记录里引用数字时必须能从这里再读到；sha256 写在记录里可核对。
RUN_LOG = os.path.join(REPO, "work", "p69-cost-run.log")
#: 每次真实运行的日志归档目录：连续重跑时**不覆盖**上一轮的日志，
#: 否则记录里引用的数字就再也读不到（正是"数字只剩 JSON"那类缺陷）。
RUN_LOG_ARCHIVE = os.path.join(REPO, "work", "p69-cost-runs")
#: 本轮连续重跑的墙钟差累计（每跑一次真实门禁追加一条）。
#: 它存在的理由：墙钟差符号在**本轮**就来回跳了，这个事实必须落盘，
#: 不能只写在对话里（更不能因为"这次是负的"就把上一轮的正值丢掉）。
RUN_REPEATS = os.path.join(REPO, "work", "p69-cost-repeats.json")

#: 质量终盘记录（只读；用于核对"检测配置是否同一套"）。
QUALITY_RECORD = os.path.join(REPO, "work", "p68-quality-record.json")

#: 历史成本记录（tiny-coco，只作对照；不得当终局）。
HISTORICAL_COST_RECORD = os.path.join(REPO, "work", "p68-cost-record.json")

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
    "不能把本轮的「L2 自身开销 = 0 ms」读成「L2 很快」或「L2 没有收益」："
    "它是输入不适用（每个送审帧最多 1 个已确认目标，不足两个对象框），"
    "L2 在这段材料上根本没有被执行的条件。",
    "不能把墙钟差归因给 L2：本轮 L2 未执行，墙钟差里 L2 自身开销恒为 0；"
    "剩下的差异只能落在启动装配、L4 本地融合与推理间抖动上。同一轮多次"
    "重复的墙钟差（same_round_repeats）幅度从 +0.3s 到 +24.1s，"
    "这种离散本身就说明单次差值没有方向意义。",
    "不能把 kind 分布或文本长度当成质量结论：同一模型同一画面重跑并不逐字"
    "重现，本轮每组的版本数只有个位数。",
    "不能外推到夜间、小目标、多相机并发或其它场景：本段素材是 1080p 门厅、"
    "单路文件、白天画面，且画面里只有一个行人。",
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
    if os.environ.get("SCAM_P69_MODEL_PATH"):
        return os.environ["SCAM_P69_MODEL_PATH"]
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
                onset_frames=3, detector_conf=None):
    """构造场所档案：A/B 两组只在 enhancement / l2 段上不同。

    检测段**显式**写成质量终盘那一套（rtmdet + person 单类）。detector_conf
    保持 None 时用生产默认置信度——与质量终盘一致；显式覆盖就改变了检测配置，
    那就不再是"同一套检测配置"，所以默认不覆盖。

    l3.enabled 保持关闭：真实后端由 runtime_factory 注入，不让 build_runtime
    再建一个（那会把模型加载两遍）。
    """
    detector = {"engine": "rtmdet", "model": DETECTOR,
                "classes": list(DETECTOR_CLASSES)}
    if detector_conf is not None:
        detector["conf"] = float(detector_conf)
    venue = {
        "version": "0.4",
        # 新配置标记：新配置默认装配增强链，策略层走中性档位。
        "policy_defaults": "generic",
        "cameras": [{
            "id": "c1",
            "enabled": True,
            "source_kind": "file",
            "source": video,
            "detector": detector,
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

    model_ref = "stub:p69-cost-not-quality-evidence"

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
    事件库里留下**非零耗时与关系条数**（如果这段材料给得出两个对象框）：
    本轮素材只有一个行人，L2 会被下游以 skipped_insufficient_input 短路，
    桩 runner 因此不会被调用——这本身就是要被计量框架如实记录的事实，
    不是桩失效。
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

    它是**旁证**，不是计量来源：事件库里的 l3_calls / l3.images 才是计量口径。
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
# 只读读取与文件散列
# ---------------------------------------------------------------------------
def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_only(db_path):
    """以只读方式打开事件库：本文件只读证据，不改证据。"""
    path = os.path.abspath(str(db_path)).replace("\\", "/")
    uri = "file:%s?mode=ro" % (path,)
    connection = sqlite3.connect(uri, uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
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
    """描述正文长度：取生产分级用的「描述：」字段正文，抽不到退回全文。"""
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
        # 原始对象观察（快系统那一层，未经 L1 选材）：同一采样时刻最多几个
        # 目标。这是"L2 有没有条件跑"的**独立**交叉证据——handoff 帧框数是
        # 选材后的结果，这一条是选材前的原始计数。
        object_rows = connection.execute(
            "SELECT observed_at FROM observations WHERE kind='object'"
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
        sources = payload.get("source_frames") or ()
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
                "calls_field_present": "l3_calls" in layers,
            },
            "gap_note": layers.get("l3_gap_note"),
            "gap_blocked_terms": list(payload.get("gap_blocked_terms") or ()),
            "gaps": [str(gap.get("kind")) for gap in selection.get("gaps") or ()
                     if isinstance(gap, dict)],
            "request_images": len(request.get("images") or ()),
            "source_frames": len(sources),
            # 每个送审帧的**框数**（真实检测结果，噪声与单目标都看得见）。
            "source_frame_boxes": [int(frame.get("n_boxes") or 0)
                                   for frame in sources
                                   if isinstance(frame, dict)],
        })

    events = []
    base = min((_float(row["t_start"]) for row in event_rows), default=0.0)
    for row in event_rows:
        versions = versions_by_event.get(row["event_id"], [])
        l3_versions = [item for item in versions if item["layer"] != "l4"]
        l4_versions = [item for item in versions if item["layer"] == "l4"]
        cost = {"l1_ms": 0.0, "l2_ms": 0.0, "crop_ms": 0.0, "l3_ms": 0.0,
                "l4_ms": 0.0}
        # 只对 L3 版本求和：L4 版本带的是同一次 pipeline.run 的同一份
        # timings_ms，两边都算会把同一段耗时就记两遍。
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
        "db_note": "本轮运行库（真实运行落盘记录）",
        "run": run_result,
        "runs": ({"run_id": run_row["run_id"], "state": run_row["state"],
                  "frames": run_row["frames"], "run_wall_s": run_wall_s}
                 if run_row is not None else None),
        "wall_s": round(float(wall_s), 3),
        "run_wall_s": run_wall_s,
        "enhancement_enabled": bool(enhancement_enabled),
        "l2_enabled": bool(l2_enabled),
        "detector": {"engine": "rtmdet", "model": os.path.abspath(DETECTOR),
                     "classes": list(DETECTOR_CLASSES)},
        "events": events,
        "attempts": attempts,
        # 选材前的原始对象观察峰值（独立于 handoff 帧框数）。
        "object_observations": {
            "total": len(object_rows),
            "timestamps": len(peak_by_time),
            "peak_per_timestamp": max(peak_by_time.values())
            if peak_by_time else 0,
            "timestamps_with_two_or_more": sum(
                1 for count in peak_by_time.values() if count >= 2),
        },
    }
    group["summary"] = summarize_group(group)
    return group


def _sum_versions(group, key):
    return round(sum(item["cost"][key] for item in group["events"]), 1)


def _l3_versions_of(group):
    return [item for event in group["events"]
            for item in event["versions"] if item["layer"] != "l4"]


def _l4_versions_of(group):
    return [item for event in group["events"]
            for item in event["versions"] if item["layer"] == "l4"]


def summarize_group(group):
    """组级汇总：全部来自上面从事件库读出的行。"""
    l3_versions = _l3_versions_of(group)
    l4_versions = _l4_versions_of(group)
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
    model_calls = sum(item["l3"]["calls"] for item in l3_versions)
    calls_missing = sum(1 for item in l3_versions
                        if not item["l3"]["calls_field_present"])
    boxes_seen = [n for item in l3_versions
                  for n in item["source_frame_boxes"]]
    raw_obs = group.get("object_observations") or {}
    return {
        "events": len(group["events"]),
        "descriptions": len(l3_versions) + len(l4_versions),
        "l3_versions": len(l3_versions),
        "l4_versions": len(l4_versions),
        "model_calls": model_calls,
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
        "l2_applicable_versions": l2_applicable,
        "l2_skipped_versions": l2_skipped,
        "l2_ran": l2_applicable > 0,
        "kind_counts_l3": kind_counts_l3,
        "kind_counts_l4": kind_counts_l4,
        "l2_status_counts": l2_status_counts,
        "l2_relations_total": l2_relations_total,
        "versions_without_l3_calls_field": calls_missing,
        # 送审帧的框数分布：L2 能不能跑取决于这里（≥2 才可能跑）。
        "handoff_frame_boxes": {
            "count": len(boxes_seen),
            "max": max(boxes_seen) if boxes_seen else 0,
            "frames_with_two_or_more": sum(1 for n in boxes_seen if n >= 2),
            "values": boxes_seen,
        },
        # 选材前的原始对象观察峰值：与 handoff 帧框数互为独立旁证。
        "object_observation_peak": {
            "total": raw_obs.get("total", 0),
            "timestamps": raw_obs.get("timestamps", 0),
            "peak_per_timestamp": raw_obs.get("peak_per_timestamp", 0),
            "timestamps_with_two_or_more": raw_obs.get(
                "timestamps_with_two_or_more", 0),
        },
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
# 保留库复制（本轮新增：库必须能再读）
# ---------------------------------------------------------------------------
def preserve_db(db_path, target):
    """把运行库**复制**到可保留位置（WAL 内容一起落盘），返回路径与散列。

    为什么用 sqlite backup 而不是 shutil.copy：运行库是 WAL 模式，直接拷主
    文件可能丢掉尚未 checkpoint 的页。backup 走 SQLite 自己的快照语义。
    """
    target = os.path.abspath(str(target))
    directory = os.path.dirname(target)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    if os.path.exists(target):
        os.remove(target)
    source = sqlite3.connect(os.path.abspath(str(db_path)), timeout=30.0)
    try:
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()
    return {
        "path": target,
        "sha256": _sha256_file(target),
        "bytes": os.path.getsize(target),
        "source_db": os.path.abspath(str(db_path)),
        "note": ("用 sqlite3 backup 复制（WAL 模式下直接拷主文件可能丢页）；"
                 "sha256 是复制件的散列，可据此核对这份证据没被改写"),
    }


def verify_preserved_db(preserved, expected):
    """从**复制件**只读重读关键计数，与记录里的期望值核对（返回差异列表）。"""
    path = preserved["path"]
    if not os.path.isfile(path):
        return ["复制件不存在：%s" % (path,)]
    connection = _read_only(path)
    try:
        counts = {
            "events": connection.execute(
                "SELECT COUNT(*) FROM events").fetchone()[0],
            "versions": connection.execute(
                "SELECT COUNT(*) FROM description_versions").fetchone()[0],
            "runs": connection.execute(
                "SELECT COUNT(*) FROM runs").fetchone()[0],
            "attempts": connection.execute(
                "SELECT COUNT(*) FROM understanding_attempts").fetchone()[0],
        }
    finally:
        connection.close()
    problems = []
    for key, want in (expected or {}).items():
        if counts.get(key) != want:
            problems.append("%s：复制件 %r，记录 %r"
                            % (key, counts.get(key), want))
    return problems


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
    parts["closes"] = abs(
        delta_wall - (sum(named.values()) + parts["other"])) < 0.01
    parts["note"] = (
        "l2_self 是 L2 自身开销（事件库 layers.timings_ms.l2 的组间差）；"
        "crop 是 L2 关系裁图耗时；l3_change 是同一模型在 L2 摘要/裁图进入"
        "提示词后的耗时变化；l4_local_fusion 是本地规则融合，不调模型；"
        "other 是检测/投影/停机等其余部分。四项相加应等于 delta_wall_s。"
        "本轮 l2_self 恒为 0 是输入不适用（见 l2_exercise），不是 L2 很快")
    return parts


def l2_exercise_of(a, b):
    """L2 到底有没有被执行：用**框数分布 + L2 状态计数**给出可核对的答案。

    这是本轮最容易被误读的一处：L2 自身开销 0 ms 有两种完全不同的成因——
    「L2 很快」和「L2 根本没跑」。这里把判据钉死：只有出现 ok/empty 状态，
    才说明 L2 被真正执行过；否则一律写成输入不适用。
    """
    b_sum = b["summary"]
    a_sum = a["summary"]
    executed = bool(b_sum["l2_ran"])
    block = {
        "b_l2_executed": executed,
        "a_l2_executed": bool(a_sum["l2_ran"]),
        "b_l2_status_counts": dict(b_sum["l2_status_counts"]),
        "a_l2_status_counts": dict(a_sum["l2_status_counts"]),
        "b_l2_relations_total": b_sum["l2_relations_total"],
        "b_handoff_frame_boxes": b_sum["handoff_frame_boxes"],
        # 两条互相独立的旁证：handoff 帧框数（选材后）与原始对象观察峰值
        # （选材前）。两者都 <2 才谈得上"这段材料没有关系对"。
        "b_object_observation_peak": b_sum["object_observation_peak"],
        "a_object_observation_peak": a_sum["object_observation_peak"],
        "requirement": ("L2 关系推理要求 ≥2 个对象框；不足两个时下游按 "
                        "skipped_no_boxes / skipped_insufficient_input 短路，"
                        "模型不会被调用（p3_pipeline._run_l2）"),
    }
    # 前提是否满足：送审帧里真的出现过 ≥2 个框（或者原始观察里同一时刻
    # 出现过 ≥2 个目标）。这是**数据给的**，不是我们假定的。
    boxes = b_sum["handoff_frame_boxes"]
    peak = b_sum["object_observation_peak"]
    premise = (boxes["max"] >= 2) or (peak["peak_per_timestamp"] >= 2)
    block["premise_two_or_more_boxes_observed"] = bool(premise)
    if executed:
        block["reading"] = ("B 组确实执行过 L2（存在 ok/empty 版本），"
                            "l2_ms_total 是实测的 L2 自身开销")
        if not premise:
            block["reading"] += ("；注意送审帧里没记到 ≥2 个框，"
                                 "说明关系对来自别处，读成本时要对照状态行")
    elif premise:
        # 有 ≥2 个框却仍未执行：这是矛盾，必须标出来而不是硬说"输入不适用"。
        block["reading"] = (
            "B 组没有任何 ok/empty 版本，但材料里**出现过 ≥2 个框**："
            "L2 未执行的原因不是输入不适用，需要复核（可能是状态记错、"
            "预算短路或装配未生效）。本轮不据此下任何成本/收益结论")
    else:
        block["reading"] = (
            "B 组没有任何 ok/empty 版本：L2 在本次材料上**没有被执行**。"
            "因此 l2_ms_total=0 是「输入不适用」，不是「L2 很快」；"
            "本轮也就**测不到** L2 的成本，更不能推出它的收益")
        block["why"] = (
            "本段素材画面里只有一个行人：m-person 能逐帧出框（命中率 1.000），"
            "但每个送审帧最多 1 个已确认目标（见 b_handoff_frame_boxes），"
            "选材前的原始对象观察峰值同为 1（见 b_object_observation_peak），"
            "凑不出关系对")
    return block


def _quality_gain_candidates(a, b):
    """列出所有"看起来像增益"的信号，并逐个说明它能不能归因给 L2。"""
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
                        "但它证明的是「材料到位」，不是「质量因此更好」；"
                        "本轮 B 组的关系材料版本为 0（L2 未执行），"
                        "连材料到位都没发生"),
        },
    ]


def _verdict(candidates):
    """保守结论：只有"可归因且可核对的质量改进"才写"观察到 X"。"""
    attributable = [item for item in candidates
                    if item["attributable_to_l2"]
                    and isinstance(item["delta"], int)
                    and item["delta"] > 0]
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
    exercise = l2_exercise_of(a, b)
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
            # 任务书要求单独给出 L2 与 L3 的耗时：这两项是理解模型的主要成本，
            # L2 自身开销必须算在里面（不是只算 L3）。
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
            "l2_share_meaningful": bool(exercise["b_l2_executed"]),
            "l2_share_note": (
                "share_of_group_wall_pct 是 L2 自身开销 / B 组墙钟。"
                "本轮 B 组的 L2 没有被执行（见 l2_exercise），这个 0.00% 的"
                "含义是「L2 没有占用时间」，**不是**「L2 开销很小」"),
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
        "l2_exercise": exercise,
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
            "verdict": verdict,
            "verdict_prefix_allowed": list(VERDICT_PREFIXES),
            "verdict_detail": (
                "无人工真值；本轮 B 组的 L2 未被执行（每个送审帧最多 1 个"
                "已确认目标，不足两个对象框），因此既测不到 L2 的成本，也测"
                "不到它的收益：只能写「没有观察到」。关于重复：本记录对应的"
                "那一次对照本身是单次的，但同一轮里还有其它已归档的重复"
                "（见 same_round_repeats，每条的日志正文与散列都在），它们的"
                "墙钟差符号并不稳定——所以更不能用墙钟差方向说话。"
                "以上都不构成「L2 没有收益」的证明：本记录不具备那样的证据量"),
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
                "note": ("机制事实：B 的提示词里是否真的带了 L2 关系材料。"
                         "本轮 B 组为 0——因为 L2 未执行，材料无从产生"),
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


#: 扫描时跳过的键：禁用措辞**清单本身**要落盘，但清单里当然包含这些词，
#: 不能把它当成"记录里出现了禁用措辞"。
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
    """在任意对象里扫禁用措辞（把「没测到」说成「已证明没有」）。"""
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


def _load_json(path):
    """读一份 JSON（缺文件返回 None：缺证据不该伪造）。"""
    if not os.path.isfile(str(path)):
        return None
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_run_log(lines, path, archive_path=None):
    """把本次运行的正文写进**专门的证据日志**（UTF-8、LF），返回状态块。

    为什么自己写、而不是抓 pytest 的 stdout：pytest 会在用例返回**之后**
    才打印 "N passed..." 结尾行，所以任何"在用例里算 stdout 文件散列"的做法
    都必然对不上最终字节（实测踩到）。这里改成由本文件确定性地写出这份
    正文——内容固定、可重算散列、UTF-8 直读，证据里的数字就能被再读到。

    archive_path 给定时**再存一份带时间戳的副本**：连续重跑真实门禁时，
    上一轮的日志不能被覆盖，否则那份记录引用的数字就再也读不到了。
    """
    path = os.path.abspath(str(path))
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    text = "".join(line.rstrip("\n") + "\n" for line in lines)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    block = {
        "path": path,
        "available": True,
        "bytes": os.path.getsize(path),
        "sha256": _sha256_file(path),
        "encoding": "utf-8",
        "line_count": len(text.splitlines()),
        "note": ("本文件是本次运行的证据日志正文（UTF-8/LF，由用例确定性写出）；"
                 "sha256 可核对它没有被改写。记录里引用的数字都能在这里读到。"
                 "pytest 自己的 stdout（含结尾汇总行）不在这份文件里"),
    }
    if archive_path:
        archive_path = os.path.abspath(str(archive_path))
        archive_dir = os.path.dirname(archive_path)
        if archive_dir and not os.path.isdir(archive_dir):
            os.makedirs(archive_dir, exist_ok=True)
        with open(archive_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        block["archive_path"] = archive_path
        block["archive_sha256"] = _sha256_file(archive_path)
        block["archive_note"] = ("同一份正文的归档副本；连续重跑不覆盖，"
                                 "旧记录的日志因此仍可再读")
    return block


def record_repeat(record, path=RUN_REPEATS):
    """把本次真实运行的墙钟差追加进本轮重复对照清单，返回累计列表。

    每一条都带归档日志路径与散列，所以清单里的每个数都能再读到——
    不能出现"只有数字没有日志"的条目。
    """
    path = os.path.abspath(str(path))
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    existing = _load_json(path) or {"schema": "p69-cost-repeats/1",
                                    "runs": []}
    if not isinstance(existing.get("runs"), list):
        existing = {"schema": "p69-cost-repeats/1", "runs": []}
    comparison = record["comparison"]
    entry = {
        "created_at": record["created_at"],
        "evidence_class": record["evidence_class"],
        "detector_basename": os.path.basename(
            str((record.get("detector") or {}).get("model", ""))
            .replace("\\", "/")),
        "wall_s": {"A": comparison["A"]["wall_s"],
                   "B": comparison["B"]["wall_s"]},
        "delta_wall_s": comparison["delta"]["wall_s"],
        "model_calls": {"A": comparison["A"]["model_calls"],
                        "B": comparison["B"]["model_calls"]},
        "images": {"A": comparison["A"]["images_total"],
                   "B": comparison["B"]["images_total"]},
        "l2_ms_total": {
            "A": comparison["l2_overhead"]["l2_ms_total_a"],
            "B": comparison["l2_overhead"]["l2_ms_total_b"]},
        "l2_executed": comparison["l2_exercise"]["b_l2_executed"],
        "decomposition_closes": comparison["delta"][
            "wall_decomposition_s"]["closes"],
        "log": {"path": (record.get("run_log") or {}).get("path"),
                "sha256": (record.get("run_log") or {}).get("sha256"),
                "archive_path": (record.get("run_log") or {}).get(
                    "archive_path")},
    }
    existing["runs"].append(entry)
    existing["schema"] = "p69-cost-repeats/1"
    existing["count"] = len(existing["runs"])
    deltas = [item.get("delta_wall_s") for item in existing["runs"]
              if item.get("delta_wall_s") is not None]
    existing["delta_wall_s_sequence"] = deltas
    existing["signs_vary"] = (len({1 if value > 0 else -1
                                   for value in deltas}) > 1)
    existing["note"] = (
        "本轮每跑一次真实门禁就追加一条（同一切片、同一检测配置、只改 "
        "enhancement/l2 段）。墙钟差**符号会来回跳**，所以单次差值不能当"
        "方向性证据；这里把全部重复都留着，不挑结果、不删负值")
    _write_json(existing, path)
    return existing


def verify_run_log(block):
    """核对证据日志（含归档副本）与记录里的散列/字节数一致（返回差异列表）。"""
    if not isinstance(block, dict) or not block.get("available"):
        return ["记录里没有可用的运行日志"]
    path = block.get("path")
    if not path or not os.path.isfile(path):
        return ["日志文件不存在：%r" % (path,)]
    problems = []
    if block.get("sha256") != _sha256_file(path):
        problems.append("日志 sha256 与记录不一致（文件被改写过）")
    if block.get("bytes") != os.path.getsize(path):
        problems.append("日志字节数与记录不一致")
    archive = block.get("archive_path")
    if archive:
        if not os.path.isfile(archive):
            problems.append("归档副本不存在：%r" % (archive,))
        elif block.get("archive_sha256") != _sha256_file(archive):
            problems.append("归档副本 sha256 与记录不一致")
    return problems


# ---------------------------------------------------------------------------
# 与质量终盘 / 历史记录的对照（只读）
# ---------------------------------------------------------------------------
def detector_alignment():
    """核对本轮检测配置是否与质量终盘同一套（模型文件名 + 类别列表）。"""
    quality = _load_json(QUALITY_RECORD)
    mine = {
        "engine": "rtmdet",
        "model_basename": os.path.basename(DETECTOR),
        "classes": list(DETECTOR_CLASSES),
        # 生产默认置信度：显式不覆盖，与质量终盘的场所档案一致。
        "conf_override": None,
    }
    if quality is None:
        return {"quality_record": QUALITY_RECORD, "available": False,
                "mine": mine, "matches": None,
                "note": "质量终盘记录不在本机，无法核对；不据此断言一致"}
    theirs = quality.get("detector") or {}
    model = theirs.get("model") or ""
    block = {
        "quality_record": QUALITY_RECORD,
        "available": True,
        "mine": mine,
        "quality_terminal": {
            "engine": theirs.get("engine"),
            "model_basename": os.path.basename(
                str(model).replace("\\", "/")),
            "classes": list(theirs.get("classes") or ()),
            "capability": theirs.get("capability"),
        },
    }
    block["matches"] = (
        block["quality_terminal"]["model_basename"] == mine["model_basename"]
        and [str(item) for item in block["quality_terminal"]["classes"]]
        == mine["classes"])
    block["note"] = (
        "上一轮的成本记录 work/p68-cost-record.json 用的是 rtmdet-tiny-coco，"
        "与质量终盘不一致，因此只作历史对照；本轮换成同一套检测配置重跑")
    return block


def historical_contrast():
    """历史成本记录（tiny-coco）的可比部分，只作对照，不作终局。"""
    data = _load_json(HISTORICAL_COST_RECORD)
    if data is None:
        return {"available": False, "path": HISTORICAL_COST_RECORD,
                "note": "历史记录不在本机"}
    comparison = data.get("comparison") or {}
    overhead = comparison.get("l2_overhead") or {}
    return {
        "available": True,
        "path": HISTORICAL_COST_RECORD,
        "created_at": data.get("created_at"),
        "detector_basename": os.path.basename(
            str(data.get("detector") or "").replace("\\", "/")),
        "wall_s": {"A": (comparison.get("A") or {}).get("wall_s"),
                   "B": (comparison.get("B") or {}).get("wall_s")},
        "l2_ms_total_b": overhead.get("l2_ms_total_b"),
        "l2_share_pct": overhead.get("share_of_group_wall_pct"),
        "l2_status_counts_b": (overhead.get("status_counts") or {}).get("B"),
        "comparable": False,
        "note": ("历史记录用 rtmdet-tiny-coco（命中率 0.275），检测能力与本轮"
                 "不同，绝对秒数不可直接比较；它的 L2 非零开销只能说明"
                 "「换一个检测器时 L2 可能会被执行」，不能作为本轮的 L2 成本"),
    }


# ---------------------------------------------------------------------------
# 一次完整的 A/B 测量
# ---------------------------------------------------------------------------
def run_ab(*, video, backend, evidence_class, out_path, work_dir,
           relsgg_root=None, slice_written=None, l2_builder=None,
           quality_evidence=False, preserve_targets=None, extra_limitations=()):
    """跑 A/B 两组（生产入口）、读事件库、复制保留库、写记录。"""
    provider = _RecordingProvider(backend)
    warmup = provider.warmup()
    groups = {}
    started_total = time.perf_counter()
    for label, enhancement_enabled, l2_enabled, db_name in (
            ("A", False, False, "p69-cost-a.sqlite3"),
            ("B", True, True, "p69-cost-b.sqlite3")):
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
        target = (preserve_targets or {}).get(label)
        if target:
            preserved = preserve_db(db_path, target)
            group["preserved_db"] = preserved
            group["preserved_check"] = verify_preserved_db(preserved, {
                "events": group["summary"]["events"],
                "versions": group["summary"]["descriptions"],
                "attempts": sum(group["attempts"].values()),
                "runs": 1 if group["runs"] is not None else 0,
            })
        groups[label] = group
    total_wall_s = time.perf_counter() - started_total
    comparison = compare_groups(groups["A"], groups["B"],
                                evidence_class=evidence_class)
    record = {
        "schema": "p69-cost-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": evidence_class,
        "quality_evidence": bool(quality_evidence),
        "supersedes": ("work/p68-cost-record.json 用 rtmdet-tiny-coco，与质量"
                       "终盘的检测配置不同；本轮换成同一套检测配置重跑，"
                       "旧记录只作历史对照，不作终局"),
        # 运行实际吃的是临时目录里的切片（生产入口只认这个路径）；
        # **素材身份**必须同时写清是原片第几帧起多少帧，否则读记录的人
        # 无法把这份证据对回 work/bench-material 里的原片。
        "video": os.path.abspath(str(video)),
        "source_video": os.path.abspath(VIDEO),
        "source_video_sha256": (_sha256_file(VIDEO)
                                if os.path.isfile(VIDEO) else None),
        "slice_start": SLICE_START,
        "slice_frames": SLICE_FRAMES,
        "slice_frames_written": slice_written,
        "slice_identity_note": (
            "video 是本次运行实际读的切片文件（位于隔离临时目录，可能被系统"
            "清理）；source_video 是它逐帧解码的来源原片（1080p），"
            "slice_start/slice_frames 给出帧范围，三者合起来才能把证据对回"
            "原素材"),
        "detector": {"engine": "rtmdet",
                     "model": os.path.abspath(DETECTOR),
                     "classes": list(DETECTOR_CLASSES),
                     "conf": None,
                     "conf_note": ("不覆盖置信度：生产默认值，与质量终盘同一套"
                                   "检测配置；显式改 conf 就不是同一套了")},
        "detector_alignment": detector_alignment(),
        "model_path": getattr(backend, "model_path", None),
        "backend_ref": provider.model_ref,
        "l2_relsgg_root": relsgg_root,
        "ab_design": {
            "difference": ("两组只改场所档案的 enhancement / l2 段；"
                           "同一段录像、同一检测器（rtmdet-m-person + "
                           "classes=['person']）、同一生产入口 analyze_file"),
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
        "historical_contrast": historical_contrast(),
        "preserved_databases": {
            label: groups[label].get("preserved_db")
            for label in ("A", "B") if groups[label].get("preserved_db")},
        "run_log": ({"available": False,
                     "note": ("运行日志正文在两组都跑完、所有数字打印完之后由"
                              "真实用例写出并回填散列；此处先占位")}
                    if quality_evidence else {
                        "available": False,
                        "note": ("**桩**路径不写真实运行日志：本记录的 run_log "
                                 "只在真实门禁（SCAM_P69_REAL=1）下有意义")}),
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
            "合并时机不同）；已给出每事件归一化指标。",
            "该录像为 1080p、门厅场景、白天画面、单路文件，且画面里只有一个"
            "行人；结论不外推到夜间/小目标/多相机并发。",
            "本轮 L2 在这段材料上没有执行条件（每个送审帧最多 1 个已确认目标，"
            "不足两个对象框），因此 L2 自身开销实测为 0；这是输入不适用，"
            "既不能读成「L2 很快」，也不能读成「L2 没有收益」。",
            "保留库是运行库的复制件（sqlite3 backup），sha256 已在记录里；"
            "系统临时目录里的原始运行库可能被清理，届时以复制件为准。",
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
    workdir = tmp_path_factory.mktemp("p69-cost-stub")
    clip = os.path.join(str(workdir), "slice.mp4")
    written, _fps = _cut_real_slice(VIDEO, SLICE_START, SLICE_FRAMES, clip)
    record = run_ab(
        video=clip, backend=_StubProvider(),
        evidence_class="stub_provider_stub_l2_real_video_measurement_only",
        out_path=os.path.join(str(workdir), "stub-record.json"),
        work_dir=str(workdir), relsgg_root=None, slice_written=written,
        l2_builder=stub_l2_runner_factory(delay_s=0.2),
        quality_evidence=False,
        preserve_targets={
            "A": os.path.join(str(workdir), "preserved-a.sqlite3"),
            "B": os.path.join(str(workdir), "preserved-b.sqlite3"),
        })
    return record


@pytest.mark.skipif(not os.path.isfile(VIDEO),
                    reason="缺少真实录像素材：%s" % (VIDEO,))
@pytest.mark.skipif(not os.path.isfile(DETECTOR),
                    reason="缺少检测权重：%s" % (DETECTOR,))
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

    # 组级口径必须自洽：调用数 / 送图数 / 版本数互相印证。
    for group in (a, b):
        summary = group["summary"]
        assert summary["model_calls"] > 0
        assert summary["l3_versions"] > 0
        assert summary["attempts_ok"] == summary["l3_versions"], (
            "事件库里的理解尝试数与 L3 版本数对不上：%r vs %r"
            % (summary["attempts_ok"], summary["l3_versions"]))
        assert summary["model_calls"] <= summary["attempts_ok"]
        if summary["l3_reuse_versions"] == 0:
            assert summary["model_calls"] == summary["attempts_ok"]
        assert summary["versions_without_l3_calls_field"] == 0
        assert summary["request_images_total"] == summary["l3_images_total"], (
            "request.images 条数与 layers.l3.images 之和对不上：%r vs %r"
            % (summary["request_images_total"],
               summary["l3_images_total"]))
        assert group["probe_matches_db_calls"] is True, (
            "进程内探针与事件库调用次数不一致：%r vs %r"
            % (group["probe"]["calls"], summary["model_calls"]))
        assert group["probe_matches_db_images"] is True

    # 送审帧框数与原始对象观察峰值必须都落盘（两条独立旁证）。
    for label, group in (("A", a), ("B", b)):
        boxes = group["summary"]["handoff_frame_boxes"]
        assert boxes["count"] > 0, "%s 组没有任何送审帧记录" % (label,)
        peak = group["summary"]["object_observation_peak"]
        assert peak["total"] > 0, "%s 组没有原始对象观察" % (label,)

    # B 组的 L2 结论必须与**数据**一致，而不是与"我们以为这段素材只有一个人"
    # 一致：有 ≥2 个框 → 状态必须是跑过（ok/empty）；没有 → 状态必须全是
    # skipped_*，且 l2_ms_total 为 0（是"输入不适用"，不是"没记"）。
    exercise = record["comparison"]["l2_exercise"]
    premise = exercise["premise_two_or_more_boxes_observed"]
    assert premise is (
        b["summary"]["handoff_frame_boxes"]["max"] >= 2
        or b["summary"]["object_observation_peak"]["peak_per_timestamp"] >= 2), (
        "确立的'是否具备关系对'前提与原始计数不一致")
    assert exercise["b_l2_executed"] is b["summary"]["l2_ran"]
    if premise and not exercise["b_l2_executed"]:
        assert "需要复核" in exercise["reading"], (
            "有 ≥2 个框却没执行 L2：必须标成需要复核，不能硬说输入不适用")
    elif not premise and not exercise["b_l2_executed"]:
        assert b["summary"]["l2_ms_total"] == 0.0
        assert b["summary"]["l2_status_counts"], "B 组必须留下 L2 状态"
        assert all(str(status).startswith("skipped_")
                   for status in b["summary"]["l2_status_counts"]), (
            "没有关系对时 L2 状态应全是 skipped_*：%r"
            % (b["summary"]["l2_status_counts"],))
        assert "输入不适用" in exercise["reading"]

    # 墙钟覆盖 L2 自身开销（L2 在同一进程串行执行，必须计入组总耗时）。
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]
    assert record["comparison"]["l2_overhead"]["counted_in_group_wall"] is True
    assert record["comparison"]["l2_overhead"]["a_has_no_l2_ms"] is True
    assert record["comparison"]["l2_overhead"]["l2_sum_within_wall"] is True

    # 新口径质量信号必须存在，且缺口提示与缺口逐版本对应。
    for label in ("A", "B"):
        quality = record["comparison"]["quality"][label]
        assert quality["gap_note_correspondence"]["mismatch_count"] == 0, (
            "%s 组存在缺口提示与缺口不一致的版本：%r"
            % (label, quality["gap_note_correspondence"]["mismatches"]))
        assert quality["gap_note_correspondence"]["pairs_checked"] > 0

    # 记录本身必须声明桩不是质量证据。
    assert any("桩" in line for line in record["limitations"])


@pytest.mark.skipif(not os.path.isfile(VIDEO),
                    reason="缺少真实录像素材：%s" % (VIDEO,))
@pytest.mark.skipif(not os.path.isfile(DETECTOR),
                    reason="缺少检测权重：%s" % (DETECTOR,))
def test_source_video_identity_is_recorded(stub_record):
    """素材身份必须可对回原片：原片路径 + 散列 + 帧范围三件齐。"""
    record = stub_record
    assert record.get("source_video"), "记录缺少来源原片路径"
    assert sqlite3 and record["source_video"].replace("\\", "/").lower().endswith(
        "work/bench-material/burglary033-1080p.mp4".lower()), (
        "来源原片不是约定的 1080p 素材：%r" % (record["source_video"],))
    if os.path.isfile(VIDEO):
        assert record["source_video_sha256"] == _sha256_file(VIDEO), (
            "来源原片散列与记录不一致（素材被换过？）")
        assert len(record["source_video_sha256"]) == 64
    assert record["slice_start"] == SLICE_START
    assert record["slice_frames"] == SLICE_FRAMES
    # 实际喂给生产入口的切片与来源原片必须是两个不同的路径：
    # 前者在隔离临时目录（可被清理），后者是仓库里的原片。
    assert os.path.abspath(record["video"]) != os.path.abspath(
        record["source_video"]), (
        "记录的 video 就是原片本身：切片身份没写清楚")
    assert "slice_identity_note" in record


def test_detector_is_the_same_as_the_quality_terminal(stub_record):
    """检测配置必须是质量终盘那一套（否则成本/质量语义被检测能力污染）。"""
    record = stub_record
    detector = record["detector"]
    assert detector["engine"] == "rtmdet", detector
    assert os.path.basename(detector["model"]) == "rtmdet-m-person.onnx", (
        "本轮检测权重必须是 rtmdet-m-person：%r" % (detector["model"],))
    assert "rtmdet-m-person.onnx" in detector["model"]
    assert detector["classes"] == ["person"], detector
    assert detector["conf"] is None, "不得覆盖置信度（要与质量终盘同一套）"

    # 与质量终盘记录逐字段核对（记录不在本机时如实标不可核，不伪造一致）。
    alignment = record["detector_alignment"]
    if alignment["available"]:
        assert alignment["matches"] is True, (
            "检测配置与质量终盘不一致：%r" % (alignment,))
        assert alignment["quality_terminal"]["model_basename"] == (
            "rtmdet-m-person.onnx")
        assert alignment["quality_terminal"]["classes"] == ["person"]
    else:
        assert alignment["matches"] is None

    # 历史记录必须是 tiny-coco：本轮记录要写明它只作对照。
    history = record["historical_contrast"]
    if history["available"]:
        assert history["detector_basename"] == "rtmdet-tiny-coco.onnx", history
        assert history["comparable"] is False
    assert "历史对照" in record["supersedes"]


def test_l2_overhead_is_reported_including_the_zero_case(stub_record):
    """L2 开销必须显式报告，且 0 值必须带「输入不适用」的解释。"""
    overhead = stub_record["comparison"]["l2_overhead"]
    b = stub_record["groups"]["B"]["summary"]

    assert overhead["l2_ms_total_a"] == stub_record["groups"]["A"][
        "summary"]["l2_ms_total"]
    assert overhead["l2_ms_total_b"] == b["l2_ms_total"]
    # L2 + L3 之和必须落盘（任务书点名的口径），且被算进组墙钟。
    sums = overhead["l2_plus_l3_ms_total"]
    assert sums["B"] == round(b["l2_ms_total"] + b["l3_ms_total"], 1)
    a_sum = stub_record["groups"]["A"]["summary"]
    assert sums["A"] == round(a_sum["l2_ms_total"] + a_sum["l3_ms_total"], 1)
    assert 0.0 < sums["share_of_group_wall_pct"] <= 100.0
    # 0 ms 的 L2 开销必须同时给出含义，不能只留一个 0 让人自由解读。
    assert overhead["l2_share_meaningful"] is False
    assert "L2 没有占用时间" in overhead["l2_share_note"]
    assert "不是" in overhead["l2_share_note"]
    assert overhead["share_of_group_wall_pct"] == 0.0


def test_decomposition_closes_and_is_labelled(stub_record):
    """差分拆账必须闭合，且每项都写明口径。"""
    parts = stub_record["comparison"]["delta"]["wall_decomposition_s"]
    total = (parts["l2_self"] + parts["crop"] + parts["l3_change"]
             + parts["l4_local_fusion"] + parts["other"])
    assert abs(total - parts["delta_wall_s"]) < 0.01
    assert parts["closes"] is True
    assert "l2_self" in parts["note"] and "other" in parts["note"]
    # 两组墙钟差必须与组墙钟本身自洽（不允许事后改数）。
    a = stub_record["groups"]["A"]["wall_s"]
    b = stub_record["groups"]["B"]["wall_s"]
    assert abs(parts["delta_wall_s"] - (b - a)) < 1e-6


def test_preserved_databases_are_copies_with_sha256(stub_record):
    """A/B 隔离库必须复制到可保留位置，带 sha256，且能只读重读。"""
    preserved = stub_record["preserved_databases"]
    assert set(preserved) == {"A", "B"}, preserved
    for label in ("A", "B"):
        item = preserved[label]
        assert os.path.isfile(item["path"]), item
        assert len(item["sha256"]) == 64, item
        assert item["sha256"] == _sha256_file(item["path"]), (
            "%s 组复制件的 sha256 与记录不一致" % (label,))
        assert item["bytes"] > 0
        assert item["path"] != item["source_db"]
        # 复制件必须能只读打开，且关键计数与记录一致。
        assert stub_record["groups"][label]["preserved_check"] == [], (
            "%s 组复制件与记录不一致：%r"
            % (label, stub_record["groups"][label]["preserved_check"]))
        connection = _read_only(item["path"])
        try:
            run = connection.execute("SELECT run_id, frames, state FROM runs"
                                     ).fetchone()
        finally:
            connection.close()
        assert run is not None and run["state"] == "completed"
        assert int(run["frames"]) == SLICE_FRAMES
        assert stub_record["groups"][label]["runs"]["run_id"] == run["run_id"]


def test_prior_ab_sign_instability_is_recorded(stub_record):
    """更早多轮 A/B 的符号不稳定必须落盘，不能因为这次是正是负就丢掉。"""
    instability = stub_record["prior_ab_sign_instability"]
    assert instability["deltas_wall_s"] == [60.6, -62.4, 12.9, 38.6]
    assert instability["must_not_be_dropped"] is True
    signs = [1 if value > 0 else -1 for value in instability["deltas_wall_s"]]
    assert len(set(signs)) > 1, "这组数字必须体现符号来回跳"


def test_verdict_is_conservative_and_forbidden_phrases_are_scanned(stub_record):
    """结论只能是保守两种措辞之一，且禁用措辞扫描必须为空。"""
    net = stub_record["comparison"]["net_benefit"]
    verdict = net["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    assert "测不到" in net["verdict_detail"] or "没有观察到" in (
        net["verdict_detail"])
    assert scan_forbidden(stub_record) == []
    assert stub_record["forbidden_phrase_scan"]["hits"] == []
    # 扫描函数本身要能抓到违规（否则"扫描为空"毫无意义）。
    assert scan_forbidden({"note": "已经证明 L2 没有收益"}), "扫描函数失效"
    assert scan_forbidden("已证明 L2 无收益")
    # 禁用语里必须包含这几条（清单被删空就等于没扫描）。
    assert "已经证明 L2 没有收益" in FORBIDDEN_PHRASES
    assert "proves L2 has no benefit" in FORBIDDEN_PHRASES


def test_record_marks_stub_as_not_quality_evidence(stub_record):
    """桩记录必须自己说清"不是质量证据"，不能靠读者猜。"""
    assert stub_record["quality_evidence"] is False
    assert stub_record["evidence_class"] != "real_model_real_video_real_l2_fresh"
    assert any("桩" in line for line in stub_record["limitations"])
    assert stub_record["comparison"]["A"]["events"] > 0
    assert stub_record["comparison"]["B"]["events"] > 0
    # 记录必须写明它在取代哪份历史记录、为什么。
    assert "p68-cost-record.json" in stub_record["supersedes"]


def test_default_unchanged_is_recorded(stub_record):
    """默认增强必须保持关闭，并把这个事实写进记录。"""
    block = stub_record["comparison"]["default_unchanged"]
    assert block["enhancement_default_enabled"] is False
    assert "增强" in block["note"] or "L2" in block["note"]
    # A/B 的配置差异只在场所档案里；默认值没有被这段测量改动。
    assert stub_record["ab_design"]["A"]["enhancement"] == {"enabled": False}
    assert stub_record["ab_design"]["B"]["enhancement"] == {"enabled": True}


def test_run_log_is_referenced_honestly(stub_record, tmp_path):
    """桩记录不得冒充"有真实运行日志"；日志写出工具本身要能自证散列。"""
    block = stub_record["run_log"]
    assert block["available"] is False, (
        "桩记录引用了真实运行日志：%r" % (block,))
    assert "桩" in block["note"]

    # 写出工具自检：UTF-8/LF、行数可数、散列可核对、改一个字节就对不上。
    sample = tmp_path / "run.log"
    written = write_run_log(["a = 1", "verdict = 未观察到可核对增益"], str(sample))
    assert written["available"] is True
    assert written["encoding"] == "utf-8"
    assert written["line_count"] == 2
    assert written["sha256"] == _sha256_file(str(sample))
    assert verify_run_log(written) == []
    raw = sample.read_bytes()
    assert b"\r\n" not in raw, "证据日志必须是 LF 行尾"
    assert raw.decode("utf-8").endswith("\n")
    with open(str(sample), "a", encoding="utf-8") as handle:
        handle.write("tampered\n")
    assert verify_run_log(written), "日志被追加后核对必须失败（否则散列形同虚设）"


def test_real_record_run_log_can_be_cross_checked():
    """真实记录（缺就 skip）：证据日志与两库散列都必须能再核对一遍。"""
    record = _load_json(OUTPUT)
    if record is None or not record.get("quality_evidence"):
        pytest.skip("还没有真实运行的记录（默认 skip 的真实门禁没跑过）")
    block = record["run_log"]
    assert block["available"] is True, block
    assert verify_run_log(block) == [], block
    assert block["path"] == RUN_LOG
    with open(RUN_LOG, "r", encoding="utf-8") as handle:
        text = handle.read()
    for marker in ("[p69-cost] wall_s A=", "[p69-cost] l2_share_of_wall=",
                   "[p69-cost] l2_executed A=", "[p69-cost] verdict =",
                   "[p69-cost] preserved A ="):
        assert marker in text, "证据日志里缺少 %r" % (marker,)
    # 记录里引用的两库 sha256 也必须与磁盘一致。
    for label, item in record["preserved_databases"].items():
        assert os.path.isfile(item["path"]), item
        assert item["sha256"] == _sha256_file(item["path"]), (
            "%s 组保留库在记录写完之后被改动了" % (label,))


def test_same_round_repeats_keep_every_sign():
    """真实记录（缺就 skip）：本轮重复对照必须保留全部墙钟差，含负值。"""
    record = _load_json(OUTPUT)
    if record is None or not record.get("quality_evidence"):
        pytest.skip("还没有真实运行的记录（默认 skip 的真实门禁没跑过）")
    repeats = _load_json(RUN_REPEATS)
    assert repeats is not None, "缺少本轮重复对照清单：%r" % (RUN_REPEATS,)
    assert repeats["count"] == len(repeats["runs"]) >= 1
    deltas = repeats["delta_wall_s_sequence"]
    assert len(deltas) == repeats["count"]
    # 每条都必须带可核对的日志，不能只有数字。
    for item in repeats["runs"]:
        log = item.get("log") or {}
        assert log.get("sha256") and len(log["sha256"]) == 64, item
        archive = log.get("archive_path")
        assert archive and os.path.isfile(archive), (
            "重复对照条目引用的归档日志不存在：%r" % (item,))
        assert log["sha256"] == _sha256_file(archive), (
            "重复对照条目的日志散列与归档件不一致：%r" % (item,))
        assert item["decomposition_closes"] is True
    # 清单自身的记账必须与"符号是否来回跳"一致。
    signs = {1 if value > 0 else -1 for value in deltas}
    assert repeats["signs_vary"] is (len(signs) > 1)
    # 记录里必须引用这份清单，否则读记录的人不知道还有别的重复。
    block = record.get("same_round_repeats") or {}
    assert block.get("path") == RUN_REPEATS
    assert block.get("delta_wall_s_sequence") == deltas
    # 没有归档日志的早先观察必须显式标成不可引用，不能混进证据。
    earlier = record.get("unarchived_earlier_observations") or {}
    assert earlier.get("cited_as_evidence") is False, (
        "没有日志的数字不得作为证据引用：%r" % (earlier,))
    assert earlier.get("delta_wall_s_seen")
    assert "不得被引用" in earlier.get("why_not_citable", "")


def test_l2_zero_overhead_branch_does_not_hide_a_nonzero_l2(stub_record):
    """框架自检：若 L2 真的执行了，l2_self/占比必须算得出非零（算术分支）。

    声明：本用例用手工构造的组记录验证**算术**，不是运行证据；
    它只回答"0 结果是不是因为代码根本不会算 L2 成本"。
    """
    def _group(wall_s, l2_ms, l3_ms):
        event = {"event_id": "synthetic", "state": "closed", "offset_s": 0.0,
                 "duration_s": 1.0, "l3_versions": 1, "l4_versions": 0,
                 "cost": {"l1_ms": 0.0, "l2_ms": l2_ms, "crop_ms": 0.0,
                          "l3_ms": l3_ms, "l4_ms": 0.0,
                          "model_ms_total": l2_ms + l3_ms},
                 "gaps": [], "has_gap_note": False, "blocked_terms": [],
                 "versions": []}
        return {"label": "X", "db": "synthetic", "run": {}, "runs": None,
                "wall_s": wall_s, "run_wall_s": None,
                "enhancement_enabled": True, "l2_enabled": True,
                "events": [event], "attempts": {"ok": 1},
                "summary": None}

    a = _group(10.0, 0.0, 8000.0)
    b = _group(12.0, 1500.0, 9000.0)
    a["summary"] = summarize_group(a)
    b["summary"] = summarize_group(b)
    parts = _decomposition(a, b)
    assert parts["l2_self"] == 1.5, parts
    assert parts["l3_change"] == 1.0, parts
    assert parts["closes"] is True
    comparison = compare_groups(a, b, evidence_class="synthetic_framework_selfcheck")
    overhead = comparison["l2_overhead"]
    assert overhead["l2_ms_total_b"] == 1500.0
    assert overhead["share_of_group_wall_pct"] == 12.5, overhead
    assert overhead["l2_share_meaningful"] is False  # 没有 L2 状态就不算"执行过"
    assert comparison["l2_exercise"]["b_l2_executed"] is False


def _string_literals_outside_docstring(function):
    """取函数源码里**除 docstring 外**的字符串常量（含子串匹配用）。"""
    import ast
    import textwrap

    source = textwrap.dedent(inspect.getsource(function))
    tree = ast.parse(source)
    node = tree.body[0] if tree.body else None
    body = list(getattr(node, "body", ()) or ())
    if (body and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)):
        body = body[1:]
    literals = []
    for statement in body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.append(node.value)
    return literals


def test_quality_signals_do_not_read_structured_fields():
    """源码自检：新口径质量信号**不读** structured 解析结果。"""
    targets = [quality_of, summarize_group, collect_group]
    for function in targets:
        literals = _string_literals_outside_docstring(function)
        hits = [value for value in literals if "structured" in value]
        assert not hits, (
            "%s 的代码里出现了 structured 字面量：%r（新口径不应依赖它）"
            % (function.__name__, hits))

    def _bad():
        return {"data": None}.get("structured")

    assert "structured" in _string_literals_outside_docstring(_bad)


# ---------------------------------------------------------------------------
# 真实路径（SCAM_P69_REAL=1）：真实模型 + 真实录像 + 真实 L2
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ab_with_quality_terminal_detector(tmp_path):
    """真实 InternVL3.5-1B + 真实录像 + 真实 relsgg L2：A/B 重跑并落盘。

    默认 skip：CPU 单次推理 25-60 秒，两组约 6-10 分钟。
    显式联跑：

        SCAM_P69_REAL=1 python tests/test_p69_cost_matched.py

    产物：work/p69-cost-record.json（evidence_class 会是
    real_model_real_video_real_l2_fresh，quality_evidence=True）+ 两个可保留
    的隔离库 work/p69-cost-a.sqlite3 / work/p69-cost-b.sqlite3。
    """
    if not REAL_ENABLED:
        pytest.skip("需要 SCAM_P69_REAL=1 才跑真实模型 A/B 重跑")
    if not os.path.isfile(VIDEO):
        pytest.skip("缺少真实录像素材：%s" % (VIDEO,))
    if not os.path.isfile(DETECTOR):
        pytest.skip("缺少检测权重：%s" % (DETECTOR,))
    relsgg_root = resolve_relsgg_root()
    if relsgg_root is None:
        pytest.skip("找不到 relsgg 源码根（SCAM_RELSGG_ROOT / l2.repo_path），"
                    "无法提供真实 L2")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from scam.l3_backend import LocalTransformersL3Backend

    model_path = resolve_model_path()
    workdir = str(tmp_path)
    clip = os.path.join(workdir, "p69-cost-slice.mp4")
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
        preserve_targets=dict(PRESERVED_DB),
        extra_limitations=[
            "真实模型 + 真实录像 + 真实 relsgg L2：证据等级 "
            "real_model_real_video_real_l2_fresh；两组各只跑一次。",
            "切片由真实录像第 %d 帧起 %d 帧逐帧解码得到（fps=%d），"
            "不重采样。" % (SLICE_START, written, fps),
            "A/B 隔离库已复制到 work/p69-cost-a.sqlite3 与 "
            "work/p69-cost-b.sqlite3（sha256 见 preserved_databases），"
            "系统临时目录被清理后仍可核对。",
            "原始运行日志：work/p69-cost-run.log（pytest 正文）。",
        ])

    # 先落盘再断言：即使断言失败，记录也已经写进 work/p69-cost-record.json。
    a = record["groups"]["A"]
    b = record["groups"]["B"]
    assert record["evidence_class"] == "real_model_real_video_real_l2_fresh"
    assert record["quality_evidence"] is True
    assert a["probe"]["calls"] > 0 and b["probe"]["calls"] > 0, (
        "真实模型一次都没被调用：%r" % (record["comparison"],))
    assert a["summary"]["model_calls"] > 0
    assert b["summary"]["model_calls"] > 0
    assert a["summary"]["l2_ms_total"] == 0.0
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]
    # L2 + L3 之和必须落盘且被算进组墙钟（任务书点名的口径）。
    # 只核对"这个和确实等于两分量之和、且占比在同一组墙钟内"——
    # **不**断言 B >= A：那是把"CPU 推理耗时会波动"当成必然事实，
    # 实测就会反过来（B 的 L3 总耗时可能比 A 低）。这类方向性断言
    # 同一个坏毛病：把单次采样当规律。
    sums = record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]
    a_sum = a["summary"]
    b_sum = b["summary"]
    assert sums["A"] == round(a_sum["l2_ms_total"] + a_sum["l3_ms_total"], 1)
    assert sums["B"] == round(b_sum["l2_ms_total"] + b_sum["l3_ms_total"], 1)
    assert 0.0 < sums["share_of_group_wall_pct"] <= 100.0
    assert sums["share_of_group_wall_pct"] == round(
        100.0 * sums["B"] / (b["wall_s"] * 1000.0), 2)
    for group in (a, b):
        assert group["probe_matches_db_calls"] is True, (
            "进程内探针与事件库调用次数不一致：%r vs %r"
            % (group["probe"]["calls"], group["summary"]["model_calls"]))
        assert group["probe_matches_db_images"] is True
        # 真实模型下用量仍是"未知"：不得把 None 写成 0。
        usage = group["summary"]["usage"]
        assert usage is None or usage.get("input_tokens") is None
    # 保留库必须真的落盘且 sha256 对得上。
    for label in ("A", "B"):
        item = record["preserved_databases"][label]
        assert os.path.isfile(item["path"]), item
        assert item["sha256"] == _sha256_file(item["path"])
        assert os.path.abspath(item["path"]) == os.path.abspath(
            PRESERVED_DB[label])
        assert record["groups"][label]["preserved_check"] == []
    assert scan_forbidden(record) == []
    verdict = record["comparison"]["net_benefit"]["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    # 检测配置必须与质量终盘同一套，否则本记录不能当"同配置"证据。
    alignment = record["detector_alignment"]
    if alignment["available"]:
        assert alignment["matches"] is True, alignment
    print("[p69-cost] record =", record["output"])
    print("[p69-cost] preserved A =", PRESERVED_DB["A"])
    print("[p69-cost] preserved B =", PRESERVED_DB["B"])
    print("[p69-cost] A: calls=%d wall=%.1fs events=%d l2_ms=%.0f images=%d" % (
        a["summary"]["model_calls"], a["wall_s"], a["summary"]["events"],
        a["summary"]["l2_ms_total"], a["summary"]["l3_images_total"]))
    print("[p69-cost] B: calls=%d wall=%.1fs events=%d l2_ms=%.0f images=%d"
          % (b["summary"]["model_calls"], b["wall_s"],
             b["summary"]["events"], b["summary"]["l2_ms_total"],
             b["summary"]["l3_images_total"]))
    print("[p69-cost] L2 share=%.2f%% l2_executed=%r verdict=%s" % (
        record["comparison"]["l2_overhead"]["share_of_group_wall_pct"],
        record["comparison"]["l2_exercise"]["b_l2_executed"], verdict))
    # 证据日志正文由本文件确定性写出（UTF-8/LF），再回写记录里的散列。
    # 不抓 pytest 的 stdout：它会在用例返回后才打印结尾汇总行，散列必对不上。
    log_lines = [
        "[p69-cost] evidence_class = %s" % (record["evidence_class"],),
        "[p69-cost] created_at = %s" % (record["created_at"],),
        "[p69-cost] detector = rtmdet-m-person classes=['person'] conf=default",
        "[p69-cost] detector_alignment_matches = %r"
        % (record["detector_alignment"]["matches"],),
        "[p69-cost] slice = start=%d frames=%d written=%s fps=%s"
        % (SLICE_START, SLICE_FRAMES, written, fps),
        "[p69-cost] wall_s A=%.3f B=%.3f delta=%.3f"
        % (a["wall_s"], b["wall_s"],
           record["comparison"]["delta"]["wall_s"]),
        "[p69-cost] run_wall_s A=%.3f B=%.3f"
        % (a["run_wall_s"] or 0.0, b["run_wall_s"] or 0.0),
        "[p69-cost] calls A=%d B=%d"
        % (a["summary"]["model_calls"], b["summary"]["model_calls"]),
        "[p69-cost] images A=%d B=%d"
        % (a["summary"]["l3_images_total"],
           b["summary"]["l3_images_total"]),
        "[p69-cost] events A=%d B=%d"
        % (a["summary"]["events"], b["summary"]["events"]),
        "[p69-cost] descriptions A=%d B=%d"
        % (a["summary"]["descriptions"], b["summary"]["descriptions"]),
        "[p69-cost] l2_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l2_ms_total"], b["summary"]["l2_ms_total"]),
        "[p69-cost] l3_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l3_ms_total"], b["summary"]["l3_ms_total"]),
        "[p69-cost] l4_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l4_ms_total"], b["summary"]["l4_ms_total"]),
        "[p69-cost] l2_plus_l3_ms_total A=%.1f B=%.1f share_of_wall=%.2f%%"
        % (record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]["A"],
           record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]["B"],
           record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"][
               "share_of_group_wall_pct"]),
        "[p69-cost] l2_share_of_wall=%.2f%% meaningful=%r"
        % (record["comparison"]["l2_overhead"]["share_of_group_wall_pct"],
           record["comparison"]["l2_overhead"]["l2_share_meaningful"]),
        "[p69-cost] l2_executed A=%r B=%r"
        % (record["comparison"]["l2_exercise"]["a_l2_executed"],
           record["comparison"]["l2_exercise"]["b_l2_executed"]),
        "[p69-cost] l2_status A=%r" % (
            record["comparison"]["l2_exercise"]["a_l2_status_counts"],),
        "[p69-cost] l2_status B=%r" % (
            record["comparison"]["l2_exercise"]["b_l2_status_counts"],),
        "[p69-cost] handoff_boxes B=%r" % (
            record["comparison"]["l2_exercise"]["b_handoff_frame_boxes"],),
        "[p69-cost] object_obs_peak B=%r" % (
            record["comparison"]["l2_exercise"][
                "b_object_observation_peak"],),
        "[p69-cost] decomposition_s = %r"
        % (record["comparison"]["delta"]["wall_decomposition_s"],),
        "[p69-cost] verdict = %s"
        % (record["comparison"]["net_benefit"]["verdict"],),
        "[p69-cost] preserved A = %s sha256=%s"
        % (PRESERVED_DB["A"],
           record["preserved_databases"]["A"]["sha256"]),
        "[p69-cost] preserved B = %s sha256=%s"
        % (PRESERVED_DB["B"],
           record["preserved_databases"]["B"]["sha256"]),
    ]
    stamp = record["created_at"].replace(":", "").replace("+", "p")
    record["run_log"] = write_run_log(
        log_lines, RUN_LOG,
        archive_path=os.path.join(RUN_LOG_ARCHIVE,
                                  "p69-cost-run-%s.log" % (stamp,)))
    _write_json(record, OUTPUT)
    assert verify_run_log(record["run_log"]) == []
    assert record["run_log"]["archive_sha256"] == (
        record["run_log"]["sha256"]), "归档副本与主日志必须逐字节相同"
    # 本次会话内**更早**跑过、但其日志没有归档的 A/B 对：只作为"机器负载
    # 波动很大"的迹象记下来，**明确标注不可引用**——纪律是数字必须能从留在
    # 证据目录里的日志正文再读到。没有日志的数字只配出现在这一条里。
    record["unarchived_earlier_observations"] = {
        "cited_as_evidence": False,
        "why_not_citable": (
            "这几次运行发生在日志归档机制加上之前，日志正文没有留在证据目录里，"
            "所以它们的墙钟差**不得被引用**为任何证据（包括不得写成"
            "「本轮墙钟差是 X」）。它们只说明一件事的迹象：同一台机器、同一段"
            "切片，A/B 的绝对墙钟差异很大"),
        "delta_wall_s_seen": [10.4, 0.3, 4.1, -8.6],
        "signs_seen": "+ + + -",
        "note": ("如果后续要引用墙钟差，只能用 same_round_repeats 里那几条——"
                 "它们的日志正文与散列都在 work/p69-cost-runs/ 下"),
    }
    # 本轮的重复对照清单：每跑一次就追加一条（不挑结果、不删负值）。
    repeats = record_repeat(record)
    record["same_round_repeats"] = {
        "path": RUN_REPEATS,
        "count": repeats["count"],
        "delta_wall_s_sequence": repeats["delta_wall_s_sequence"],
        "signs_vary": repeats["signs_vary"],
        "note": repeats["note"],
    }
    _write_json(record, OUTPUT)
    with open(RUN_LOG, "r", encoding="utf-8") as handle:
        text = handle.read()
    # 记录里引用的数字必须能在这份日志里再读到。
    assert "[p69-cost] wall_s A=" in text
    assert "[p69-cost] l2_share_of_wall=" in text
    assert "[p69-cost] verdict =" in text


def main():
    """直接跑本文件：默认给出使用说明；SCAM_P69_REAL=1 时跑真实 A/B。"""
    import tempfile

    if os.environ.get("SCAM_P69_REAL") != "1":
        print("[p69-cost] 未设置 SCAM_P69_REAL=1；本文件默认只跑桩用例。")
        print("[p69-cost] 真实 A/B 约 6-10 分钟："
              "SCAM_P69_REAL=1 python tests/test_p69_cost_matched.py")
        return 0
    workdir = tempfile.mkdtemp(prefix="p69-cost-")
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
        slice_written=written, quality_evidence=True,
        preserve_targets=dict(PRESERVED_DB))
    comparison = record["comparison"]
    print("[p69-cost] record =", record["output"])
    print("[p69-cost] preserved A =", PRESERVED_DB["A"])
    print("[p69-cost] preserved B =", PRESERVED_DB["B"])
    print("[p69-cost] A calls=%d wall=%.1fs events=%d l2_ms=%.0f" % (
        comparison["A"]["model_calls"], comparison["A"]["wall_s"],
        comparison["A"]["events"], comparison["l2_overhead"]["l2_ms_total_a"]))
    print("[p69-cost] B calls=%d wall=%.1fs events=%d l2_ms=%.0f" % (
        comparison["B"]["model_calls"], comparison["B"]["wall_s"],
        comparison["B"]["events"], comparison["l2_overhead"]["l2_ms_total_b"]))
    print("[p69-cost] L2 share=%.2f%% l2_executed=%r" % (
        comparison["l2_overhead"]["share_of_group_wall_pct"],
        comparison["l2_exercise"]["b_l2_executed"]))
    print("[p69-cost] verdict=%s" % (comparison["net_benefit"]["verdict"],))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
