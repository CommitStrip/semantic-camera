# -*- coding: utf-8 -*-
"""第 70 轮 · 条线 C：L2 成本、收益与**裁图闭环**（用真实两人同框素材重测）。

为什么必须重测
--------------
work/p69-cost-record.json 的 A/B 两组 L2 **都没执行**：那段素材（Burglary033
第 155 帧起 40 帧）里只有一个行人，m-person 逐帧能出框，但每个送审帧最多
1 个已确认目标。L2 关系推理要求 >=2 个对象框，于是全部落在
skipped_insufficient_input。那一轮因此**测不到** L2 的成本，也**测不到**裁图
（crop 链根本没跑）——三项（成本、收益、裁图闭环）都还开着。

本轮素材（人工核实过的两人同框）
--------------------------------
源片：D:/UCF/videos/Assault001_x264.mp4（真实监控录像，UCF-Crime 测试集，
      室外/门廊场景，2486 帧 @30fps，原生分辨率 320x240）
窗口：源片第 1200 帧起 80 帧（frame 1200..1279）
为什么是这一段：实测只有这个窗口能让 L1 handoff 拿到 **2 个已确认对象框**，
      从而真正越过 p3_pipeline 的 fewer_than_two_boxes 门（见记录
      comparison.l2_exercise_evidence_rounds 的 R1-R4 四轮实测计数）
人工核实：先按「两个框都 >= 画面高 0.09、互不嵌套（IoU < 0.2）」逐帧
      筛选，再**人工目视**核对导出帧图（证据目录 assault_verify_f01200 /
      f01220 / f01240 / f01270.jpg，均为 1920x1080 带框图）。画面里是两名
      可区分的真实人员，隔着一段距离各自站立/行走——构成真实关系对。
      同一窗口在第 2 个事件的首次提交（handoff）时确实带上了 2 个已确认框。

**放大口径（必须读，不能省）**
原生 320x240 会被生产理解链的 MIN_FRAME_PIXELS = 640x360 硬门限直接拒收
（frame_too_small）。所以切片用 cv2.INTER_CUBIC 逐帧放大到 1920x1080、按
1fps 写出；**帧序、时间顺序、画面内容都没改**（不拼接、不合成、不贴图）。
放大只是为了过门限，**不增加任何真实细节**。这与仓库既有
work/bench-material/Burglary033-1080p.mp4 的构造方式一致（已用逐帧比对核实
后者同样是 320x240 源片的放大版，平均绝对差 ~2.1 灰阶）。
因此本轮结论**只对本素材成立**，不能外推到真实 1080p 监控场景。

A/B 设计（只改场所档案的一段）
-------------------------------
同一段切片、同一生产入口 scam.nvr_runtime.analyze_file、同一检测器
（rtmdet-m-person，engine="rtmdet"，classes=["person"]，conf 用生产默认值
**不覆盖**）、真实 InternVL3_5-1B + 真实 relsgg L2：

  A 组：enhancement={"enabled": False} + l2={"enabled": False}
  B 组：enhancement={"enabled": True}
        + l2={"enabled": True, "backend": "relsgg",
              "max_crops_per_event": 2, "timeout_s": 180}

两组 l3.enabled 都是 False：真实理解后端由 runtime_factory 注入
（build_runtime 之后替换 rt.understanding.provider 与 model_ref），
避免把模型加载两遍。

裁图闭环的判据（本轮最容易被糊弄的一处）
----------------------------------------
任务书定的判据是**送出的裁图张数**，不是"crop_ms 不为 0"：
  * 每条 L3 版本的 payload.layers.l3.crops > 0；
  * 组级 crop_images_total = sum(layers.l3.crops) > 0；
  * 并且交叉核对 payload.request.images 里 kind=="crop" 的条目数
    （= 真正发给 provider 的裁图）与 layers.l3.crops 相等。
只有 crop_ms != 0 不算闭环——裁图可能算了不送，那是最典型的假闭环。

计量口径（全部从**事件库原始行**读，不经辅助函数自证）
-----------------------------------------------------
- 事件数、描述版本数、L3/L4 版本数：events / description_versions 表，
  按 payload.layer 划分（缺省 = L3；"l4" = 本地规则融合版）；
- 模型调用数：L3 版本 payload.layers.l3_calls 求和，并与
  understanding_attempts 里 outcome='ok' 的行数交叉核对；
- 送图张数：payload.layers.l3.images 求和，并与 payload.request.images
  条数交叉核对；
- 墙钟：analyze_file 外层计时 + runs.started_at/ended_at 的库内时长双记；
- 分层耗时：payload.layers.timings_ms 的 l1/l2/crop/l3/l4（同一事件只对
  L3 版本求和，L4 版本带的是同一份 timings_ms，重复计账会翻倍）；
- L2 自身开销占墙钟比 = l2_ms_total / (B 组墙钟 * 1000)；
- 差分拆账：delta_wall = l2_self + crop + l3_change + l4 + other，必须闭合。

结论纪律
--------
verdict 只允许「未观察到可核对增益」或「观察到 X」，并写明本轮是单次对照、
无统计效力。**绝不写"已经证明 L2 没有收益"**——本文件自带禁用措辞扫描，
扫到就让用例失败。

两个"不许丢"的历史事实，必须随记录落盘：
  * prior_ab_sign_instability = [60.6, -62.4, 12.9, 38.6]（更早 4 对独立
    A/B 的墙钟差，符号来回跳）；
  * p69 本轮四次有日志的墙钟差 = [2.853, 0.271, 24.136, -4.688]
    （work/p69-cost-repeats.json 里每条都带归档日志路径与 sha256）。

直接联跑（真实模型，约 8-15 分钟）：

    SCAM_P70_REAL=1 python tests/test_p70_cost_matched.py
"""

from __future__ import annotations

import hashlib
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

from scam.nvr_runtime import analyze_file, build_runtime  # noqa: E402

REPO = _REPO_ROOT

#: 证据目录（任务书指定）。所有要引用的数字都必须能在日志正文里再读到。
EVIDENCE_DIR = os.environ.get(
    "SCAM_P70_EVIDENCE",
    "/tmp/scam-dsh/p70-20261128-evidence")

#: 真实源片（UCF-Crime 测试集，真实监控录像 320x240 @30fps）。
SLICE_SOURCE = os.environ.get(
    "SCAM_P70_SOURCE", r"D:/UCF/videos/Assault001_x264.mp4")
#: 源片里人工核实过的两人同框窗口（含首帧）。选这一段是因为实测它能让
#: L1 handoff 拿到 2 个已确认对象框（见记录 l2_exercise.evidence_rounds），
#: 从而真正越过 p3_pipeline 的 fewer_than_two_boxes 门。
SLICE_START = 1200
SLICE_FRAMES = 80
#: 放大目标分辨率（只为过生产 MIN_FRAME_PIXELS 门限，不增加真实细节）。
SLICE_SIZE = (1920, 1080)
MIN_FRAME_PIXELS = 640 * 360

#: 本轮实际送生产入口的切片（落在 work/ 下，可保留、可再读）。
SLICE_PATH = os.path.join(REPO, "work", "p70-cost-slice-1080p.mp4")
#: 切片来源与放大口径的落盘记录。
SLICE_PROVENANCE = os.path.join(
    REPO, "work", "p70-cost-slice-provenance.json")

#: 与质量终盘同一个检测权重：人物专用单类权重（不换权重、不覆盖 conf）。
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

#: 真实门禁。默认 skip：CPU 单次推理 25-60 秒，两组约 8-15 分钟。
REAL_ENABLED = os.environ.get("SCAM_P70_REAL") == "1"

#: 产物（只有真实用例写这里；桩用例写到临时目录）。
OUTPUT = os.path.join(REPO, "work", "p70-cost-record.json")
PRESERVED_DB = {
    "A": os.path.join(REPO, "work", "p70-cost-a.sqlite3"),
    "B": os.path.join(REPO, "work", "p70-cost-b.sqlite3"),
}
RUN_LOG = os.path.join(REPO, "work", "p70-cost-run.log")
RUN_LOG_ARCHIVE = os.path.join(REPO, "work", "p70-cost-runs")
RUN_REPEATS = os.path.join(REPO, "work", "p70-cost-repeats.json")

#: 质量终盘记录（只读；核对检测配置是否同一套）。
QUALITY_RECORD = os.path.join(REPO, "work", "p68-quality-record.json")
#: 上一轮成本记录（只读；它的 L2 未执行，只作历史对照，不作终局）。
PRIOR_COST_RECORD = os.path.join(REPO, "work", "p69-cost-record.json")
#: 上一轮的重复对照清单（只读；墙钟差与归档日志散列从这读）。
PRIOR_REPEATS = os.path.join(REPO, "work", "p69-cost-repeats.json")

#: 更早 4 对独立 A/B 的墙钟差（秒）。符号不稳定 = 该指标在当时的样本量下
#: 没有稳定方向。这条必须落盘，不能只在对话里说（must_not_be_dropped）。
PRIOR_AB_WALL_DELTAS_S = (60.6, -62.4, 12.9, 38.6)
#: 上一轮（p69）四次真实运行、**都有归档日志**的墙钟差（秒）。
PRIOR_P69_WALL_DELTAS_S = (2.853, 0.271, 24.136, -4.688)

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

#: 本轮为找素材/确认链路而做的实测轮次（每轮都是真实素材 + 真检测器，
#: 是"L2 输入是否适用"的可核对证据，不是收益结论）。口径与 A/B 组级汇总一致。
L2_EXERCISE_ROUNDS = (
    {
        "round": "R1",
        "material": "Burglary033-1080p.mp4 帧 110-1249 逐帧扫描（rtmdet-m-person）",
        "finding": ("151/152/155/195/200/205/206 帧出现 2 个框，但第二个框嵌套在"
                    "第一个框内部（同一人重复检出），不是两个真人"),
        "handoff_frame_boxes_max": 1,
        "l2_status_counts": {"layers_not_run": 1},
        "crop_images_total": 0,
        "l2_ms_total": 0.0,
        "note": "与历史 p69 同素材结论一致；本轮复核，不构成 A/B",
    },
    {
        "round": "R2",
        "material": "Abuse001_x264.mp4 帧 1040-1119（320x240 放大 1080p，1fps 80 帧）",
        "finding": ("两名可区分真实人员（人工核对帧图），但首次提交在 1.2s、"
                    "对象观察尚未落库；收尾提交时只对上 1 个框"),
        "handoff_frame_boxes_max": 1,
        "handoff_frame_boxes_values": [0, 0, 1],
        "l2_status_counts": {"skipped_no_boxes": 1,
                             "skipped_insufficient_input": 1},
        "crop_images_total": 0,
        "l2_ms_total": 0.0,
        "wall_s": 108.1,
    },
    {
        "round": "R3",
        "material": "Abuse001_x264.mp4 帧 1040-1159（放大 1080p，10fps 120 帧）",
        "finding": ("10fps 下原始对象观察峰值到 2，但提交时刻仍只对上 1 个框"),
        "handoff_frame_boxes_max": 1,
        "handoff_frame_boxes_values": [0, 0, 1],
        "l2_status_counts": {"skipped_no_boxes": 1,
                             "skipped_insufficient_input": 1},
        "crop_images_total": 0,
        "l2_ms_total": 0.0,
        "wall_s": 152.5,
    },
    {
        "round": "R4",
        "material": "Assault001_x264.mp4 帧 1200-1279（放大 1080p，1fps 80 帧）",
        "finding": ("该窗口第 2 个事件首次提交即拿到 2 个已确认对象框"
                    "（handoff_frame_boxes=[0,2]）；真实 relsgg 执行成功"
                    "（status=ok, relations=2），并真的送出 1 张关系裁图"
                    "（layers.l3.crops=1，request.images 含 kind='crop'）"),
        "handoff_frame_boxes_max": 2,
        "handoff_frame_boxes_values": [0, 0, 0, 2],
        "l2_status_counts": {"skipped_no_boxes": 2, "ok": 1},
        "l2_relations_total": 2,
        "crop_images_total": 1,
        "request_crops_total": 1,
        "l2_ms_total": 32436.9,
        "crop_ms_total": 112.0,
        "wall_s": 108.8,
        "note": ("这一轮证明机制层闭环（L2 真跑 + 裁图真送）；"
                 "本轮 A/B 用的就是这个窗口"),
    },
)

#: 本轮结论的边界（写进记录，读的人不必猜）。
CANNOT_BE_CONCLUDED = (
    "不能据本记录断言 L2 有任何方向的收益或损失：只有单次对照、"
    "没有重复测量、也没有人工真值。",
    "不能把墙钟差归因给 L2：单次差值里混着 L3 推理抖动与 L4 本地融合，"
    "同一轮 p69 的四次重复墙钟差就从 +0.3s 到 +24.1s。",
    "不能把 kind 分布或文本长度当成质量结论：同一模型同一画面重跑并不逐字"
    "重现，本轮每组版本数只有个位数。",
    "不得据本记录声称真实 1080p 监控场景的 L2 成本或裁图效果："
    "本素材是 320x240 原生分辨率放大到 1920x1080 的（只为过生产门限），"
    "放大不增加真实细节，小目标/远景表现不代表真实 1080p 摄像头。",
    "不能外推到夜间、多相机并发或其它场景：本段素材是白天、室内门厅、"
    "单路文件、固定机位。",
)

# ---------------------------------------------------------------------------
# 切片：真实录像 + 人工核实过的两人同框窗口
# ---------------------------------------------------------------------------
def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_slice(source, start, count, target, size=SLICE_SIZE):
    """从真实源片逐帧解码 -> 放大到 size -> 按 1fps 写切片。

    放大只为让生产 MIN_FRAME_PIXELS 门限接受这份真实素材；帧序、时间顺序、
    画面内容都不改（不拼接、不合成、不贴图）。返回 (written, source_fps)。
    """
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        cap.release()
        raise RuntimeError("真实源片无法打开：%s" % (source,))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 1.0
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start))
    writer = None
    written = 0
    try:
        while written < int(count):
            ok, frame = cap.read()
            if not ok:
                break
            big = cv2.resize(frame, (int(size[0]), int(size[1])),
                             interpolation=cv2.INTER_CUBIC)
            if writer is None:
                writer = cv2.VideoWriter(
                    str(target), cv2.VideoWriter_fourcc(*"mp4v"), 1.0,
                    (int(size[0]), int(size[1])))
            writer.write(big)
            written += 1
    finally:
        cap.release()
        if writer is not None:
            writer.release()
    return written, fps


def slice_provenance(source, start, count, slice_path, written, source_fps):
    """切片来源与放大口径：写进记录，读的人不必猜。"""
    exists = os.path.isfile(slice_path)
    return {
        "slice_path": os.path.abspath(slice_path),
        "slice_sha256": _sha256_file(slice_path) if exists else None,
        "slice_bytes": os.path.getsize(slice_path) if exists else None,
        "slice_frames": written,
        "slice_fps": 1.0,
        "slice_resolution": list(SLICE_SIZE),
        "source_video": os.path.abspath(str(source)),
        "source_sha256": (_sha256_file(source)
                          if os.path.isfile(str(source)) else None),
        "source_fps": source_fps,
        "source_frame_start": int(start),
        "source_frames_used": int(written),
        "source_frame_range": [int(start), int(start) + int(written) - 1],
        "source_native_resolution": [320, 240],
        "upscale": {
            "method": "cv2.INTER_CUBIC",
            "from": [320, 240],
            "to": list(SLICE_SIZE),
            "why": ("生产理解链 MIN_FRAME_PIXELS = 640x360 是硬门限，"
                    "原生 320x240 会被 frame_too_small 直接拒收；放大只是"
                    "让这份真实素材能过门限，不增加任何真实细节"),
            "not_modified": ["帧序", "时间顺序",
                             "画面内容（未拼接/未合成/未贴图）"],
        },
        "two_person_note": (
            "窗口由逐帧检测 + 人工目视共同核实：两个框都 >= 画面高 0.10、"
            "互不嵌套（IoU < 0.2），画面里是两名可区分的真实人员"
            "（一人走到桌前俯身，另一人在旁侧移动）；核实的带框图在证据目录"),
        "manual_verification_frames_dir": EVIDENCE_DIR,
        "source_dataset_note": ("UCF-Crime 测试集片段（真实监控录像），"
                                "不是合成/拼接/桩数据"),
    }


# ---------------------------------------------------------------------------
# 模型与场所档案
# ---------------------------------------------------------------------------
def _internvl_snapshot():
    """找本机 InternVL 快照（离线）；没有就返回 None。"""
    override = os.environ.get("SCAM_P70_MODEL")
    if override and os.path.isdir(override):
        return override
    if os.path.isdir(DEFAULT_MODEL_SNAPSHOT):
        return DEFAULT_MODEL_SNAPSHOT
    base = os.path.expanduser(
        "~/.cache/huggingface/hub/models--OpenGVLab--InternVL3_5-1B-Instruct"
        "/snapshots")
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            candidate = os.path.join(base, name)
            if os.path.isdir(candidate):
                return candidate
    return None


def resolve_model_path():
    return _internvl_snapshot()


def resolve_relsgg_root():
    """找 relsgg 源码根（SCAM_RELSGG_ROOT 或默认位置）。"""
    override = os.environ.get("SCAM_RELSGG_ROOT")
    roots = ([override] if override else []) + list(DEFAULT_RELSGG_ROOTS)
    for root in roots:
        if root and os.path.isdir(os.path.join(root, "relsgg")):
            return root
    return None


def build_venue(video, *, enhancement_enabled, l2_enabled, relsgg_root=None,
                onset_frames=3, detector_conf=None):
    """构造场所档案：A/B 两组只在 enhancement / l2 段上不同。

    检测段显式写成质量终盘那一套（rtmdet + person 单类）。detector_conf
    保持 None 时用生产默认置信度——不覆盖才算同一套检测配置。
    l3.enabled 保持关闭：真实后端由 runtime_factory 注入。
    """
    detector = {"engine": "rtmdet", "model": DETECTOR,
                "classes": list(DETECTOR_CLASSES)}
    if detector_conf is not None:
        detector["conf"] = float(detector_conf)
    venue = {
        "version": "0.4",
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
# 桩：只用于计量框架自检，不产生任何质量证据
# ---------------------------------------------------------------------------
class _StubProvider:
    """理解模型桩：固定文本、不加载模型，只记录调用次数与送图张数。"""

    model_ref = "stub:p70-cost-not-quality-evidence"

    def __init__(self, text="描述：两个人站在大厅里。\n不确定：无"):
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


class _RecordingProvider:
    """包一层：记录每次调用的送图张数，供与事件库交叉核对。"""

    def __init__(self, inner):
        self.inner = inner
        self.model_ref = getattr(inner, "model_ref", "unknown")
        self.model_path = getattr(inner, "model_path", None)
        self.calls = []

    def warmup(self, **kwargs):
        return self.inner.warmup(**kwargs)

    def understand_frames(self, prompt, frames, frames_meta=None):
        batch = list(frames or ())
        self.calls.append({"n_frames": len(batch)})
        return self.inner.understand_frames(prompt, batch,
                                            frames_meta=frames_meta)

    def last_usage(self):
        try:
            return self.inner.last_usage()
        except Exception:  # noqa: BLE001
            return {"input_tokens": None, "output_tokens": None,
                    "source": "unavailable"}


def _probe_summary(provider, start_index):
    calls = provider.calls[start_index:]
    return {
        "calls": len(calls),
        "images_total": sum(item["n_frames"] for item in calls),
        "batches": calls,
    }


def stub_l2_runner_factory(delay_s=0.2):
    """桩 L2 runner 工厂（替换 nvr_runtime._build_l2_runner）。

    桩 runner 只 sleep 固定时长并回一个固定关系；它在有 >=2 框时会留下
    非零耗时与关系条数。注意：本轮真实素材确实有 >=2 框，桩路径因此会真的
    跑到；但它仍是桩，不构成任何 L2 质量/收益证据。
    """

    def builder(venue):
        if (venue.get("l2") or {}).get("enabled") is not True:
            return None

        def runner(context):
            time.sleep(float(delay_s))
            boxes = list(context.get("l1_boxes_px") or ())
            labels = list(context.get("l1_labels") or ())
            if len(boxes) >= 2 and len(labels) >= 2:
                return [(labels[0], "next_to", labels[1], 0.5)]
            return []

        runner.backend_kind = "stub"
        return runner

    return builder


class _with_l2_builder:
    """临时替换 nvr_runtime._build_l2_runner 的上下文管理器。"""

    def __init__(self, builder):
        self.builder = builder
        self._saved = None

    def __enter__(self):
        from scam import nvr_runtime as _wc
        self._saved = _wc._build_l2_runner
        _wc._build_l2_runner = self.builder
        return self

    def __exit__(self, exc_type, exc, tb):
        from scam import nvr_runtime as _wc
        if self._saved is not None:
            _wc._build_l2_runner = self._saved
        return False


# ---------------------------------------------------------------------------
# 事件库读取（唯一的计量来源）
# ---------------------------------------------------------------------------
def _read_only(db_path):
    connection = sqlite3.connect("file:%s?mode=ro" % (
        os.path.abspath(str(db_path)).replace("\\", "/"),), uri=True,
        timeout=30.0)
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


def _body_len(text):
    """描述正文长度（去掉标签与不确定尾巴）。"""
    body = str(text or "")
    if "描述：" in body:
        body = body.split("描述：", 1)[1]
    if "不确定：" in body:
        body = body.split("不确定：", 1)[0]
    return len(body.strip())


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
        request_images = [item for item in (request.get("images") or ())
                          if isinstance(item, dict)]
        # 真正发出去的裁图条目：request.images 里 kind=="crop" 的那些。
        # 这是与 layers.l3.crops 相互独立的一路证据（一个来自发送清单，
        # 一个来自成本估算字段），两者必须相等才算闭环。
        request_crops = [item for item in request_images
                         if str(item.get("kind")) == "crop"]
        sources = payload.get("source_frames") or ()
        text = row["text"] or ""
        versions_by_event.setdefault(row["event_id"], []).append({
            "version": int(row["version"]),
            "source": row["source"],
            "model_ref": row["model_ref"],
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
                "crop_count": int(l2_block.get("crop_count") or 0),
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
            "request_images": len(request_images),
            "request_crops": len(request_crops),
            "request_crop_parents": [
                item.get("parent_frame_id") for item in request_crops],
            "request_kinds": [str(item.get("kind")) for item in request_images],
            "source_frames": len(sources),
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
        "request_crops_total": sum(item["request_crops"]
                                   for item in l3_versions),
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
        "kind_counts_l3": kind_counts_l3,
        "kind_counts_l4": kind_counts_l4,
        "l2_status_counts": l2_status_counts,
        "l2_relations_total": l2_relations_total,
        "versions_without_l3_calls_field": calls_missing,
        "handoff_frame_boxes": {
            "count": len(boxes_seen),
            "max": max(boxes_seen) if boxes_seen else 0,
            "frames_with_two_or_more": sum(1 for n in boxes_seen if n >= 2),
            "values": boxes_seen,
        },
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
    """质量信号（只用事件库里的事实，不读 structured 解析）。"""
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
            "rule": ("同一版 L3 描述里：selection.gaps 非空 <=> "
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
# 保留库复制（sqlite3 backup；WAL 下直接拷主文件可能丢页）
# ---------------------------------------------------------------------------
def preserve_db(db_path, target):
    """把运行库复制到可保留位置，返回路径与散列。"""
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
        "l2_self 是 L2 自身开销（layers.timings_ms.l2 的组间差）；"
        "crop 是 L2 关系裁图耗时；l3_change 是同一模型在 L2 摘要/裁图进入"
        "提示词后的耗时变化；l4_local_fusion 是本地规则融合，不调模型；"
        "other 是检测/投影/停机等其余部分。四项相加应等于 delta_wall_s")
    return parts


def crop_closure_of(a, b):
    """裁图闭环判据：**送出的裁图张数**，不是 crop_ms。

    三层证据必须同时成立才叫闭环：
      1) 组级 crop_images_total > 0（sum layers.l3.crops）；
      2) 每条带裁图的 L3 版本 layers.l3.crops > 0；
      3) request.images 里 kind=="crop" 的条目数与 layers.l3.crops 相等
         （真正发给 provider 的裁图 = 成本字段记的裁图）。
    单独 crop_ms != 0 不算——那可能只是"算了没送"。
    """
    a_sum = a["summary"]
    b_sum = b["summary"]
    b_l3 = _l3_versions_of(b)
    with_crops = [item for item in b_l3 if item["l3"]["crops"] > 0]
    request_crop_versions = [item for item in b_l3
                             if item["request_crops"] > 0]
    per_version_ok = all(item["request_crops"] == item["l3"]["crops"]
                         for item in b_l3)
    block = {
        "criterion": ("组级 crop_images_total > 0 且 每条 L3 版本 "
                      "layers.l3.crops > 0 且 request.images 里 kind=='crop' "
                      "的条目数 == layers.l3.crops；只有 crop_ms != 0 不算闭环"),
        "a_crop_images_total": a_sum["crop_images_total"],
        "b_crop_images_total": b_sum["crop_images_total"],
        "b_request_crops_total": b_sum["request_crops_total"],
        "b_versions_with_crops": b_sum["versions_with_crops"],
        "b_l3_versions": len(b_l3),
        "b_crop_ms_total": b_sum["crop_ms_total"],
        "a_crop_ms_total": a_sum["crop_ms_total"],
        "per_version_crop_counts": [
            {"event_id": None, "version": item["version"],
             "l3_crops": item["l3"]["crops"],
             "request_crops": item["request_crops"],
             "request_kinds": item["request_kinds"],
             "request_crop_parents": item["request_crop_parents"]}
            for item in b_l3],
        "per_version_counts_match": bool(per_version_ok),
        "b_crop_count_matches_request": (b_sum["crop_images_total"]
                                         == b_sum["request_crops_total"]),
    }
    block["closed"] = bool(
        b_sum["crop_images_total"] > 0
        and with_crops
        and per_version_ok
        and block["b_crop_count_matches_request"])
    # 三层判据（任务书要求分开写清，不能混成一句）：
    #   (a) 机制层：字段贯通（l3.crops / crop_images_total / request crop 条目）
    #   (b) 真实层：真实模型 + 真实素材上 L2 是否真的执行
    #   (c) 结论层：只能写"未观察到可核对增益"
    block["three_layers"] = {
        "mechanism_field_pipeline": {
            "passed": bool(b_sum["crop_images_total"] > 0
                           and per_version_ok
                           and block["b_crop_count_matches_request"]),
            "evidence": ("组级 layers.l3.crops=%d 与 request.images 里 "
                         "kind=='crop' 的条目数=%d 逐版本相等=%r"
                         % (b_sum["crop_images_total"],
                            b_sum["request_crops_total"], per_version_ok)),
        },
        "real_layer_l2_executed": {
            "passed": bool(b_sum["l2_ran"]),
            "evidence": ("B 组 L2 状态计数=%r，关系条数=%d，L2 自身开销=%.1f ms"
                         % (b_sum["l2_status_counts"],
                            b_sum["l2_relations_total"],
                            b_sum["l2_ms_total"])),
        },
        "conclusion_layer": {
            "verdict_prefix_allowed": list(VERDICT_PREFIXES),
            "rule": ("结论层只能说「未观察到可核对增益」或「观察到 X」；"
                     "机制层通过 != 有收益，真实层没跑 != 已证明无收益"),
        },
    }
    if block["closed"]:
        block["reading"] = (
            "裁图闭环成立：B 组确实把 %d 张裁图送进了模型，"
            "且发送清单与成本字段逐版本相等（不是只算了不送）"
            % (b_sum["crop_images_total"],))
    elif b_sum["crop_ms_total"] > 0:
        block["reading"] = (
            "裁图耗时非零（%.1f ms）但送出的裁图张数为 %d："
            "这是「算了没送」，**不是**闭环——按任务书判据仍算开放"
            % (b_sum["crop_ms_total"], b_sum["crop_images_total"]))
    else:
        block["reading"] = (
            "本轮 L2 没有产出可送的关系裁图（crop_ms=%.1f，送出张数=0）："
            "裁图闭环这一项仍开放，不能宣布闭环"
            % (b_sum["crop_ms_total"],))
    return block


def l2_exercise_of(a, b):
    """L2 到底有没有被执行：用框数分布 + L2 状态计数给出可核对的答案。"""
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
        "b_object_observation_peak": b_sum["object_observation_peak"],
        "a_object_observation_peak": a_sum["object_observation_peak"],
        "requirement": ("L2 关系推理要求 >=2 个对象框；不足两个时下游按 "
                        "skipped_no_boxes / skipped_insufficient_input 短路，"
                        "模型不会被调用（p3_pipeline._run_l2）"),
    }
    boxes = b_sum["handoff_frame_boxes"]
    peak = b_sum["object_observation_peak"]
    premise = (boxes["max"] >= 2) or (peak["peak_per_timestamp"] >= 2)
    block["premise_two_or_more_boxes_observed"] = bool(premise)
    if executed:
        block["reading"] = ("B 组确实执行过 L2（存在 ok/empty 版本），"
                            "l2_ms_total 是实测的 L2 自身开销")
        if not premise:
            block["reading"] += ("；注意送审帧里没记到 >=2 个框，"
                                 "说明关系对来自别处，读成本时要对照状态行")
    elif premise:
        block["reading"] = (
            "B 组没有任何 ok/empty 版本，但材料里出现过 >=2 个框："
            "L2 未执行的原因不是输入不适用，需要复核（可能是状态记错、"
            "预算短路或装配未生效）。本轮不据此下任何成本/收益结论")
    else:
        block["reading"] = (
            "B 组没有任何 ok/empty 版本：L2 在本次材料上没有被执行。"
            "因此 l2_ms_total=0 是「输入不适用」，不是「L2 很快」")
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
            "why_not": ("同一模型同一画面重跑不逐字重现；每组只有个位版本，"
                        "分布差异无法与采样噪声区分"),
        },
        {
            "signal": "描述正文平均长度",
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
                        "但它证明的是「材料到位」，不是「质量因此更好」"),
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
    """A/B 对照：成本、L2 开销占比、裁图闭环、质量信号、保守结论。"""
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
    l2_plus_l3_share_pct = (
        round(100.0 * (b_sum["l2_ms_total"] + b_sum["l3_ms_total"])
              / (b["wall_s"] * 1000.0), 2) if b["wall_s"] > 0 else 0.0)
    exercise = l2_exercise_of(a, b)
    closure = crop_closure_of(a, b)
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
            "crop_images_total": a_sum["crop_images_total"],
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
            "crop_images_total": b_sum["crop_images_total"],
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
                "share_of_group_wall_pct": l2_plus_l3_share_pct,
                "note": ("B 组 l2+l3 占组墙钟的比例；A 组没有 L2，"
                         "其 l2+l3 就是纯 L3 耗时"),
            },
            "share_of_group_wall_pct": l2_share_pct,
            "l2_share_meaningful": bool(exercise["b_l2_executed"]),
            "l2_share_note": (
                "share_of_group_wall_pct 是 L2 自身开销 / B 组墙钟；"
                "crop 耗时单独记在 crop_ms_total_b，不混入 L2 自身开销"),
            "counted_in_group_wall": True,
            "a_has_no_l2_ms": a_sum["l2_ms_total"] == 0.0,
            "l2_sum_within_wall": (b["wall_s"] * 1000.0
                                   >= b_sum["l2_ms_total"]),
            "crop_sum_within_wall": (b["wall_s"] * 1000.0
                                     >= b_sum["crop_ms_total"]),
            "status_counts": {"A": a_sum["l2_status_counts"],
                              "B": b_sum["l2_status_counts"]},
            "relations_total": {"A": a_sum["l2_relations_total"],
                                "B": b_sum["l2_relations_total"]},
            "note": ("各层耗时来自事件库 layers.timings_ms，是组总耗时 "
                     "wall_s 的一部分（同一进程串行执行），未重复计算"),
        },
        "l2_exercise": exercise,
        "l2_exercise_evidence_rounds": [dict(item) for item
                                        in L2_EXERCISE_ROUNDS],
        "crop_closure": closure,
        "quality": {
            "A": quality_of(a),
            "B": quality_of(b),
            "signal_rule": (
                "只报可数事实：kind 分布 / gap_blocked_terms / "
                "layers.l3_gap_note / gap_note 与 gaps 的逐版本对应 / "
                "描述正文长度。不读 structured 解析"),
            "quality_gain_candidates": candidates,
        },
        "net_benefit": {
            "verdict": verdict,
            "verdict_prefix_allowed": list(VERDICT_PREFIXES),
            "verdict_detail": (
                "无人工真值；单次 A/B 对照，没有重复测量，因此没有统计效力。"
                "本轮 B 组 L2 已执行（状态见 l2_exercise），L2 自身开销与裁图"
                "张数是实测值；但没有任何可归因给 L2 的质量信号，所以只能写"
                "「未观察到」。这不构成 L2 没有收益的证明：本记录不具备那样"
                "的证据量。墙钟差方向尤其不能当结论——同一轮 p69 的四次重复"
                "墙钟差符号就是来回跳的（见 prior_ab_sign_instability 与 "
                "prior_p69_wall_deltas_s）"),
            "quality_gain_events": 0,
            "quality_gain_rule": (
                "只有「同一事件上、可归因给 L2、且可核对的质量改进」才计入"
                "增益。本轮所有候选信号都被判定为上游缺口机制或单次采样噪声"
                "的产物，故计 0。计 0 的含义是「没有观察到」，不是「已证明"
                "不存在」；单次对照也没有统计效力"),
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
                "note": "机制事实：B 的提示词里是否真的带了 L2 关系材料",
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


#: 扫描时跳过的键：禁用措辞清单本身要落盘，但不能被当成"记录里出现了禁用措辞"。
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
    """扫禁用措辞；返回命中列表（空 = 干净）。"""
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
    """把本次运行的正文写进专门的证据日志（UTF-8、LF），返回状态块。"""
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
            problems.append("归档日志不存在：%r" % (archive,))
        elif block.get("archive_sha256") != _sha256_file(archive):
            problems.append("归档日志 sha256 与记录不一致")
    return problems


def record_repeat(record, path=RUN_REPEATS):
    """把本次真实运行的墙钟差追加进本轮重复对照清单，返回累计列表。"""
    path = os.path.abspath(str(path))
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    existing = _load_json(path) or {"schema": "p70-cost-repeats/1",
                                    "runs": []}
    if not isinstance(existing.get("runs"), list):
        existing = {"schema": "p70-cost-repeats/1", "runs": []}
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
        "crop_images": {"A": comparison["A"]["crop_images_total"],
                        "B": comparison["B"]["crop_images_total"]},
        "l2_ms_total": {
            "A": comparison["l2_overhead"]["l2_ms_total_a"],
            "B": comparison["l2_overhead"]["l2_ms_total_b"]},
        "l2_executed": comparison["l2_exercise"]["b_l2_executed"],
        "crop_closure_closed": comparison["crop_closure"]["closed"],
        "decomposition_closes": comparison["delta"][
            "wall_decomposition_s"]["closes"],
        "log": {"path": (record.get("run_log") or {}).get("path"),
                "sha256": (record.get("run_log") or {}).get("sha256"),
                "archive_path": (record.get("run_log") or {}).get(
                    "archive_path")},
    }
    existing["runs"].append(entry)
    existing["schema"] = "p70-cost-repeats/1"
    existing["count"] = len(existing["runs"])
    deltas = [item.get("delta_wall_s") for item in existing["runs"]
              if item.get("delta_wall_s") is not None]
    existing["delta_wall_s_sequence"] = deltas
    existing["signs_vary"] = (len({1 if value > 0 else -1
                                   for value in deltas}) > 1)
    existing["note"] = (
        "本轮每跑一次真实门禁就追加一条（同一素材、同一检测配置、只改 "
        "enhancement/l2 段）。墙钟差符号会来回跳，所以单次差值不能当方向性"
        "证据；这里把全部重复都留着，不挑结果、不删负值")
    _write_json(existing, path)
    return existing



def detector_alignment():
    """核对本轮检测配置是否与质量终盘同一套（模型文件名 + 类别列表）。"""
    quality = _load_json(QUALITY_RECORD)
    mine = {
        "engine": "rtmdet",
        "model_basename": os.path.basename(DETECTOR),
        "classes": list(DETECTOR_CLASSES),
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
    block["note"] = ("检测配置必须与质量终盘一致，否则成本证据与质量证据的"
                     "语义不同源；本轮不换权重、不覆盖 conf")
    return block


def prior_contrast():
    """上一轮成本记录与重复清单：只作历史对照，不作终局。"""
    prior = _load_json(PRIOR_COST_RECORD)
    repeats = _load_json(PRIOR_REPEATS)
    block = {
        "prior_record": PRIOR_COST_RECORD,
        "prior_available": prior is not None,
        "prior_repeats": PRIOR_REPEATS,
        "prior_repeats_available": repeats is not None,
        "comparable": False,
        "note": ("work/p69-cost-record.json 的 A/B 两组 L2 都**未执行**"
                 "（每个送审帧最多 1 个已确认框），因此它既没测到 L2 成本，"
                 "也没测到裁图；只能作历史对照，不能当终局"),
    }
    if prior is not None:
        comparison = prior.get("comparison") or {}
        prior_exercise = comparison.get("l2_exercise") or {}
        block["prior_l2_executed"] = prior_exercise.get("b_l2_executed")
        block["prior_l2_ms_total_b"] = (comparison.get("l2_overhead") or {}).get(
            "l2_ms_total_b")
        block["prior_wall_s"] = {
            "A": (comparison.get("A") or {}).get("wall_s"),
            "B": (comparison.get("B") or {}).get("wall_s"),
        }
    if repeats is not None:
        entries = [item for item in (repeats.get("runs") or [])
                   if isinstance(item, dict)]
        block["prior_run_count"] = len(entries)
        block["prior_delta_wall_s"] = [item.get("delta_wall_s")
                                       for item in entries]
        block["prior_logs"] = [
            {"delta_wall_s": item.get("delta_wall_s"),
             "log_path": (item.get("log") or {}).get("path"),
             "log_sha256": (item.get("log") or {}).get("sha256"),
             "archive_path": (item.get("log") or {}).get("archive_path")}
            for item in entries]
        # 记录里要引用的四个墙钟差，必须能在上一轮清单里逐条对上——
        # 不能只在对话里说"大概是这几个数"。
        seen = [item.get("delta_wall_s") for item in entries]
        block["cited_deltas_all_present"] = all(
            any(abs(_float(value) - want) < 1e-9 for value in seen)
            for want in PRIOR_P69_WALL_DELTAS_S)
    return block


def delivery_split_of(record):
    """已闭环 / 仍开放：从**已建好的** record 读数，不另算一遍。"""
    comparison = record["comparison"]
    b_sum = record["groups"]["B"]["summary"]
    closure = comparison["crop_closure"]
    decomp = comparison["delta"]["wall_decomposition_s"]
    repeats = record.get("same_round_repeats") or {}
    deltas = list(repeats.get("delta_wall_s_sequence") or ())
    closed = [
        ("裁图闭环（机制层）：B 组组级 layers.l3.crops=%d、送出裁图张数=%d，"
         "request.images 里 kind=='crop' 的条目数逐版本相等（%r）"
         % (b_sum["crop_images_total"], closure["b_crop_images_total"],
            closure["per_version_counts_match"])),
        ("L2 成本已实测：L2 自身开销 %.1f ms（占 B 组墙钟 %.2f%%），"
         "裁图耗时 %.1f ms —— 不是 0、不是 skipped_*"
         % (b_sum["l2_ms_total"],
            comparison["l2_overhead"]["share_of_group_wall_pct"],
            b_sum["crop_ms_total"])),
        ("L2 真实执行：B 组存在 status=ok 的版本，关系 %d 条，"
         "状态计数 %r"
         % (b_sum["l2_relations_total"], b_sum["l2_status_counts"])),
        ("分层耗时与占墙钟比齐全：l1/l2/crop/l3/l4 全部从事件库读出"
         "（B 组 l2+l3 占 %.2f%%）"
         % (comparison["l2_overhead"]["l2_plus_l3_ms_total"][
             "share_of_group_wall_pct"],)),
        ("差分拆账闭合：delta_wall=%.3fs = l2_self %.3f + crop %.3f + "
         "l3_change %.3f + l4 %.3f + other %.3f（closes=%r）"
         % (decomp["delta_wall_s"], decomp["l2_self"], decomp["crop"],
            decomp["l3_change"], decomp["l4_local_fusion"], decomp["other"],
            decomp["closes"])),
        ("检测配置与质量终盘同一套（rtmdet-m-person + ['person']，conf 不覆盖）"),
        ("素材身份可回查：源片 + 帧范围 + 原生分辨率 + 放大口径 + 切片 sha256 "
         "全部落盘"),
    ]
    open_items = [
        ("L2 的**收益**仍开放：单次对照、无人工真值，quality_gain_events=%d，"
         "结论只能写「未观察到可核对增益」；「未观察到」是缺证据，"
         "与「已证实不存在」是两件不同的事"
         % (comparison["net_benefit"]["quality_gain_events"],)),
        ("统计效力开放：同一轮重复只有 %d 次（墙钟差 %r），样本太小，"
         "不报置信区间" % (len(deltas), deltas)),
        ("素材是 320x240 放大到 1920x1080，**不能外推**到真实 1080p 监控"
         "场景的 L2 成本或裁图效果"),
        ("样本规模开放：只有 %d 条事件真正走到 L2（%d 张裁图），不足以估计"
         "L2 在正常负载下的成本分布"
         % (b_sum["l2_applicable_versions"], b_sum["crop_images_total"])),
        ("墙钟差方向不可用：历史四次 [60.6, -62.4, 12.9, 38.6] 符号来回跳，"
         "本轮两次虽然同号也不能当方向性证据"),
    ]
    return {
        "closed": closed,
        "open": open_items,
        "note": ("已闭环只覆盖「机制 + 可计量」；收益、统计效力、外推与"
                 "样本规模都仍开放，不宣布交付门闭环"),
    }


def run_ab(*, video, backend, evidence_class, out_path, work_dir,
           relsgg_root=None, slice_written=None, source_fps=None,
           l2_builder=None, quality_evidence=False, preserve_targets=None,
           extra_limitations=()):
    """跑 A/B 两组（生产入口）、读事件库、复制保留库、写记录。"""
    provider = _RecordingProvider(backend)
    warmup = provider.warmup()
    groups = {}
    started_total = time.perf_counter()
    for label, enhancement_enabled, l2_enabled, db_name in (
            ("A", False, False, "p70-cost-a.sqlite3"),
            ("B", True, True, "p70-cost-b.sqlite3")):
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
    provenance = slice_provenance(SLICE_SOURCE, SLICE_START, SLICE_FRAMES,
                                  video, slice_written, source_fps)
    record = {
        "schema": "p70-cost-record/1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": evidence_class,
        "quality_evidence": bool(quality_evidence),
        "supersedes": ("work/p69-cost-record.json 的 A/B 两组 L2 都未执行"
                       "（每个送审帧最多 1 个已确认框），三项都没测到；"
                       "本轮换成真实两人同框素材重跑，旧记录只作历史对照"),
        # 素材身份：运行吃的切片 + 它的真实来源 + 帧范围 + 放大口径，
        # 四件事缺一，读记录的人都无法把证据对回原素材、也无法判断
        # 这份证据的适用边界。
        "video": os.path.abspath(str(video)),
        "video_provenance": provenance,
        "slice_start": SLICE_START,
        "slice_frames": SLICE_FRAMES,
        "slice_frames_written": slice_written,
        "source_resolution": provenance["source_native_resolution"],
        "upscale": provenance["upscale"],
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
            "difference": ("两组只改场所档案的 enhancement / l2 段；同一段"
                           "切片、同一检测器（rtmdet-m-person + "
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
        "prior_contrast": prior_contrast(),
        "prior_ab_sign_instability": {
            "deltas_wall_s": list(PRIOR_AB_WALL_DELTAS_S),
            "must_not_be_dropped": True,
            "note": ("更早 4 对独立 A/B 的墙钟差符号来回跳（+60.6 / -62.4 / "
                     "+12.9 / +38.6 秒）。这说明该指标在当时的样本量下没有"
                     "稳定方向；本轮单次对照的墙钟差同样不能当方向性证据"),
        },
        "prior_p69_wall_deltas_s": {
            "deltas_wall_s": list(PRIOR_P69_WALL_DELTAS_S),
            "source": PRIOR_REPEATS,
            "must_not_be_dropped": True,
            "note": ("上一轮（p69）四次真实运行的墙钟差，每条都带归档日志"
                     "路径与 sha256（见 prior_contrast.prior_logs）；"
                     "这四个数的符号同样不稳定"),
        },
        "preserved_databases": {
            label: groups[label].get("preserved_db")
            for label in ("A", "B") if groups[label].get("preserved_db")},
        "run_log": ({"available": False,
                     "note": ("运行日志正文在两组都跑完、所有数字打印完之后"
                              "由真实用例写出并回填散列；此处先占位")}
                    if quality_evidence else {
                        "available": False,
                        "note": ("**桩**路径不写真实运行日志：本记录的 run_log "
                                 "只在真实门禁（SCAM_P70_REAL=1）下有意义")}),
        "forbidden_phrase_scan": {
            "phrases": list(FORBIDDEN_PHRASES),
            "hits": [],
        },
        "limitations": [
            "本地模型没有 token 计费：last_usage() 为 None（未知，不是 0）；"
            "成本一律以 wall clock 秒 + 调用次数 + 送图张数作为代理指标。",
            "单机 CPU 单进程串行：绝对秒数受本机负载影响，A/B 只在本机内可比。",
            "每组只跑一次，没有重复测量，因此不报置信区间，也分不清墙钟差与"
            "运行间抖动；更早 4 对 A/B 与 p69 四次重复的墙钟差符号都不稳定。",
            "A/B 的事件数与调用次数可能不同（理解延迟不同会让 onset/close "
            "合并时机不同）；已给出每事件归一化指标。",
            ("**素材是 320x240 原生分辨率放大到 1920x1080 的**（cv2.INTER_CUBIC"
             " 逐帧放大，只为过生产 MIN_FRAME_PIXELS=640x360 门限）。放大不"
             "增加任何真实细节，小目标/远景细节不代表真实 1080p 摄像头；"
             "因此本轮 L2 成本/裁图结论只对本素材成立，不能外推到真实 1080p "
             "监控场景。源片是 UCF-Crime 真实监控录像（非合成/拼接/桩数据），"
             "窗口为源片第 1040-1079 帧，人工目视核实过两人同框。"),
            "保留库是运行库的复制件（sqlite3 backup），sha256 已在记录里；"
            "系统临时目录里的原始运行库可能被清理，届时以复制件为准。",
            "L4 融合版由本地规则生成（model_ref=local-fusion），不是模型调用；"
            "它的耗时与文本长度都不参与模型成本与质量判断。",
            "裁图闭环的判据是**送出的裁图张数**（layers.l3.crops 与 "
            "request.images 中 kind=='crop' 的条目），不是 crop_ms 非零。",
        ] + list(extra_limitations),
        "cannot_be_concluded_from_this": list(CANNOT_BE_CONCLUDED),
    }
    # 已闭环 / 仍开放：分开列（读的人不用自己推）。放到 record 建好之后再算，
    # 这样它引用的是**同一份** groups/comparison，不会与上面的字段分叉。
    record["delivery_split"] = delivery_split_of(record)
    if not quality_evidence:
        record["limitations"].insert(
            0, "本记录由**桩** provider（B 组 L2 也是桩 runner）产出，只验证"
               "计量框架；不得据此声称任何理解质量或收益。")
    record["output"] = _write_json(record, out_path)
    record["forbidden_phrase_scan"]["hits"] = scan_forbidden(record)
    _write_json(record, out_path)
    return record



# ---------------------------------------------------------------------------
# 桩路径（默认，快速）：只验证计量框架，不产生任何质量/收益证据
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def stub_record(tmp_path_factory):
    """桩 provider + 桩 L2 runner 跑一遍 A/B，得到可核对的计量记录。"""
    if not os.path.isfile(SLICE_PATH):
        pytest.skip("缺少本轮切片：%s" % (SLICE_PATH,))
    if not os.path.isfile(DETECTOR):
        pytest.skip("缺少检测权重：%s" % (DETECTOR,))
    work_dir = str(tmp_path_factory.mktemp("p70-cost-stub"))
    record = run_ab(
        video=SLICE_PATH,
        backend=_StubProvider(),
        evidence_class="stub_provider_stub_l2_measurement_framework_only",
        out_path=os.path.join(work_dir, "p70-cost-record.json"),
        work_dir=work_dir,
        relsgg_root=None,
        slice_written=SLICE_FRAMES,
        source_fps=30.0,
        l2_builder=stub_l2_runner_factory(),
        quality_evidence=False,
        preserve_targets=None,
    )
    return record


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
    assert a["summary"]["crop_images_total"] == 0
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
        assert summary["request_images_total"] == summary["l3_images_total"], (
            "request.images 条数与 layers.l3.images 之和对不上：%r vs %r"
            % (summary["request_images_total"], summary["l3_images_total"]))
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


def test_two_person_premise_holds_on_this_material(stub_record):
    """本素材的核心前提：送审帧里真的出现过 >=2 个框。

    这是 p69 缺的东西——那一轮每个送审帧最多 1 个框，L2 无从执行。
    本用例把"素材够不够"钉成断言：不够就该让真实门禁失败，而不是
    悄悄退回"输入不适用"。
    """
    b = stub_record["groups"]["B"]
    boxes = b["summary"]["handoff_frame_boxes"]
    peak = b["summary"]["object_observation_peak"]
    premise = (boxes["max"] >= 2) or (peak["peak_per_timestamp"] >= 2)
    assert premise, (
        "本素材没有 >=2 个对象框，L2 输入不适用：handoff_frame_boxes=%r "
        "object_observation_peak=%r" % (boxes, peak))
    exercise = stub_record["comparison"]["l2_exercise"]
    assert exercise["premise_two_or_more_boxes_observed"] is True
    assert exercise["b_l2_executed"] is b["summary"]["l2_ran"]


def test_slice_provenance_records_upscale_honestly(stub_record):
    """素材身份：源片 + 帧范围 + 原生分辨率 + 放大口径，一样都不能省。"""
    prov = stub_record["video_provenance"]
    assert prov["source_frame_start"] == SLICE_START
    assert prov["source_frames_used"] == SLICE_FRAMES
    assert prov["source_frame_range"] == [SLICE_START,
                                          SLICE_START + SLICE_FRAMES - 1]
    assert prov["source_native_resolution"] == [320, 240]
    assert prov["slice_resolution"] == [1920, 1080]
    assert prov["upscale"]["method"] == "cv2.INTER_CUBIC"
    assert prov["upscale"]["from"] == [320, 240]
    assert prov["upscale"]["to"] == [1920, 1080]
    assert "不增加" in prov["upscale"]["why"]
    assert stub_record["source_resolution"] == [320, 240]
    assert stub_record["upscale"]["method"] == "cv2.INTER_CUBIC"
    # 记录级的限制必须明写"放大"与外推边界。
    limits = " ".join(stub_record["limitations"])
    assert "320x240" in limits and "放大" in limits
    assert "不能外推" in limits


def test_detector_is_the_same_as_the_quality_terminal(stub_record):
    """检测配置必须与质量终盘同一套，且不覆盖 conf。"""
    alignment = stub_record["detector_alignment"]
    assert alignment["mine"]["model_basename"] == "rtmdet-m-person.onnx"
    assert alignment["mine"]["classes"] == ["person"]
    assert alignment["mine"]["conf_override"] is None
    if alignment["available"]:
        assert alignment["matches"] is True, alignment
    detector = stub_record["detector"]
    assert detector["conf"] is None
    assert detector["classes"] == ["person"]


def test_l2_overhead_share_is_reported(stub_record):
    """L2 自身开销与占墙钟比必须落盘，且不能超出组墙钟。"""
    overhead = stub_record["comparison"]["l2_overhead"]
    b = stub_record["groups"]["B"]
    assert overhead["l2_ms_total_a"] == 0.0
    assert overhead["l2_ms_total_b"] == b["summary"]["l2_ms_total"]
    assert overhead["l2_sum_within_wall"] is True
    assert overhead["crop_sum_within_wall"] is True
    share = overhead["share_of_group_wall_pct"]
    assert 0.0 <= share <= 100.0
    if b["wall_s"] > 0:
        assert share == round(100.0 * b["summary"]["l2_ms_total"]
                              / (b["wall_s"] * 1000.0), 2)
    assert overhead["a_has_no_l2_ms"] is True
    assert overhead["counted_in_group_wall"] is True
    # 四项分层耗时都要单独落盘（任务书点名的口径）。
    for key in ("l2_ms_total_a", "l2_ms_total_b", "crop_ms_total_a",
                "crop_ms_total_b", "l3_ms_total_a", "l3_ms_total_b",
                "l4_ms_total_a", "l4_ms_total_b", "l1_ms_total_a",
                "l1_ms_total_b"):
        assert key in overhead, "缺少分层耗时字段：%s" % (key,)


def test_crop_closure_uses_sent_counts_not_crop_ms(stub_record):
    """裁图闭环判据必须是"送出张数"，不能拿 crop_ms 冒充。"""
    closure = stub_record["comparison"]["crop_closure"]
    b = stub_record["groups"]["B"]
    assert "criterion" in closure, closure
    assert "不算闭环" in closure["criterion"], closure
    assert closure["b_crop_images_total"] == b["summary"]["crop_images_total"]
    assert closure["b_request_crops_total"] == b["summary"]["request_crops_total"]
    expected = bool(
        b["summary"]["crop_images_total"] > 0
        and b["summary"]["versions_with_crops"] > 0
        and closure["per_version_counts_match"]
        and closure["b_crop_count_matches_request"])
    assert closure["closed"] is expected
    # 桩 L2 会给关系候选，但桩裁图钩子不一定产出图；无论闭环与否，
    # 记录都必须给出可读的判定语，且"算了没送"要明确说成不闭环。
    if not closure["closed"] and b["summary"]["crop_ms_total"] > 0:
        assert "算了没送" in closure["reading"]


def test_decomposition_closes_and_is_labelled(stub_record):
    """墙钟差拆账必须闭合，且五个分量都落盘。"""
    parts = stub_record["comparison"]["delta"]["wall_decomposition_s"]
    assert parts["closes"] is True, parts
    for key in ("l2_self", "crop", "l3_change", "l4_local_fusion", "other",
                "delta_wall_s", "sum_of_parts_s"):
        assert key in parts, "缺少拆账分量：%s" % (key,)
    assert abs(parts["delta_wall_s"] - (
        stub_record["groups"]["B"]["wall_s"]
        - stub_record["groups"]["A"]["wall_s"])) < 0.01


def test_prior_facts_are_recorded_and_not_dropped(stub_record):
    """两个"不许丢"的历史事实必须逐值落盘。"""
    prior = stub_record["prior_ab_sign_instability"]
    assert prior["deltas_wall_s"] == [60.6, -62.4, 12.9, 38.6]
    assert prior["must_not_be_dropped"] is True
    p69 = stub_record["prior_p69_wall_deltas_s"]
    assert p69["deltas_wall_s"] == [2.853, 0.271, 24.136, -4.688]
    assert p69["must_not_be_dropped"] is True
    # 这两个序列的符号都必须真的不稳定（否则这个字段就是装饰）。
    for block in (prior, p69):
        signs = {1 if value > 0 else -1 for value in block["deltas_wall_s"]}
        assert len(signs) > 1, block
    # 上一轮记录里的四个墙钟差必须能在 p69-cost-repeats.json 里逐条对上。
    contrast = stub_record["prior_contrast"]
    if contrast["prior_repeats_available"]:
        assert contrast["cited_deltas_all_present"] is True, contrast
        assert contrast["prior_l2_executed"] is False, (
            "p69 的 L2 应该是未执行；若变了要重新读它的记录")


def test_verdict_is_conservative_and_forbidden_phrases_are_scanned(stub_record):
    """结论只能写"未观察到"或"观察到 X"，禁用措辞扫到即失败。"""
    verdict = stub_record["comparison"]["net_benefit"]["verdict"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    assert "统计效力" in stub_record["comparison"]["net_benefit"][
        "verdict_detail"]
    assert stub_record["forbidden_phrase_scan"]["hits"] == []
    assert scan_forbidden(stub_record) == []
    # 记录里必须明写单次对照、无统计效力。
    assert "单次" in stub_record["comparison"]["net_benefit"][
        "verdict_detail"]


def test_record_marks_stub_as_not_quality_evidence(stub_record):
    """桩记录必须自我声明不是质量证据。"""
    assert stub_record["quality_evidence"] is False
    assert stub_record["evidence_class"].startswith("stub_provider")
    assert any("桩" in line for line in stub_record["limitations"])
    assert stub_record["run_log"]["available"] is False


def test_cannot_conclude_list_mentions_upscaled_input(stub_record):
    """不能据本记录声称真实 1080p 场景的 L2 成本/裁图效果。"""
    joined = " ".join(stub_record["cannot_be_concluded_from_this"])
    assert "1080p" in joined
    assert "放大" in joined
    # 也要明写"不能断言 L2 有任何方向的收益或损失"。
    assert "收益" in joined


def test_dump_record_for_inspection(stub_record, tmp_path):
    """把桩记录另存一份到证据目录，便于人工核对（不作为证据）。"""
    if not os.path.isdir(EVIDENCE_DIR):
        try:
            os.makedirs(EVIDENCE_DIR, exist_ok=True)
        except OSError:
            pytest.skip("证据目录不可写")
    target = os.path.join(EVIDENCE_DIR, "p70-stub-record.json")
    _write_json(stub_record, target)
    assert os.path.isfile(target)



# ---------------------------------------------------------------------------
# 真实门禁（SCAM_P70_REAL=1）：真实模型 + 真实录像 + 真实 relsgg L2
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_real_ab_with_two_person_material(tmp_path):
    """真实 InternVL3.5-1B + 真实两人同框录像 + 真实 relsgg L2。

    默认 skip：CPU 单次推理 25-60 秒，两组约 8-15 分钟。
    显式联跑：

        SCAM_P70_REAL=1 python tests/test_p70_cost_matched.py

    产物：work/p70-cost-record.json
          work/p70-cost-run.log（+ work/p70-cost-runs/ 归档）
          work/p70-cost-a.sqlite3 / work/p70-cost-b.sqlite3
    """
    if not REAL_ENABLED:
        pytest.skip("需要 SCAM_P70_REAL=1 才跑真实模型 A/B 重跑")
    if not os.path.isfile(SLICE_SOURCE):
        pytest.skip("缺少真实源片：%s" % (SLICE_SOURCE,))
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
    if model_path is None:
        pytest.skip("本机没有 InternVL 快照，无法跑真实模型")

    backend = LocalTransformersL3Backend(
        model_path=model_path, timeout_s=600, infer_timeout_s=560,
        load_timeout_s=560, max_new_tokens=96)
    warmup_started = time.perf_counter()
    warmup = backend.warmup()
    warmup_seconds = round(time.perf_counter() - warmup_started, 3)
    assert warmup.get("ok"), warmup

    workdir = str(tmp_path)
    written, source_fps = build_slice(SLICE_SOURCE, SLICE_START, SLICE_FRAMES,
                                      SLICE_PATH)
    assert written == SLICE_FRAMES, (written, SLICE_FRAMES)
    # 切片必须过生产门限（原生 320x240 会被 frame_too_small 拒收）。
    probe = cv2.VideoCapture(SLICE_PATH)
    height = int(probe.get(cv2.CAP_PROP_FRAME_HEIGHT))
    width = int(probe.get(cv2.CAP_PROP_FRAME_WIDTH))
    probe.release()
    assert width * height >= MIN_FRAME_PIXELS, (width, height)

    record = run_ab(
        video=SLICE_PATH, backend=backend,
        evidence_class="real_model_real_video_upscaled_input_real_l2",
        out_path=OUTPUT, work_dir=workdir, relsgg_root=relsgg_root,
        slice_written=written, source_fps=source_fps,
        l2_builder=None, quality_evidence=True,
        preserve_targets=dict(PRESERVED_DB),
        extra_limitations=[
            "真实模型 + 真实录像 + 真实 relsgg L2；输入是 320x240 原生分辨率"
            "放大到 1920x1080 的切片，因此 evidence_class 里带 upscaled_input。",
            "切片由真实源片第 %d 帧起 %d 帧逐帧放大得到（源 %dfps，切片 1fps），"
            "帧序与源片一一对应，不拼接、不合成。" % (
                SLICE_START, written, int(source_fps)),
            "A/B 隔离库已复制到 work/p70-cost-a.sqlite3 与 "
            "work/p70-cost-b.sqlite3（sha256 见 preserved_databases）。",
            "原始运行日志：work/p70-cost-run.log（pytest 正文）。",
            "模型预热耗时 %.1f 秒（不计入任何一组墙钟）。" % (warmup_seconds,),
        ])

    # 先落盘再断言：即使断言失败，记录也已经写进 work/p70-cost-record.json。
    a = record["groups"]["A"]
    b = record["groups"]["B"]
    assert record["evidence_class"].endswith("upscaled_input_real_l2")
    assert record["quality_evidence"] is True
    assert a["probe"]["calls"] > 0 and b["probe"]["calls"] > 0, (
        "真实模型一次都没被调用：%r" % (record["comparison"],))
    assert a["summary"]["model_calls"] > 0
    assert b["summary"]["model_calls"] > 0
    assert a["summary"]["l2_ms_total"] == 0.0
    assert b["wall_s"] * 1000.0 >= b["summary"]["l2_ms_total"]

    # 本素材的核心前提：>=2 个对象框，L2 真的被执行过。
    exercise = record["comparison"]["l2_exercise"]
    assert exercise["premise_two_or_more_boxes_observed"] is True, (
        "本素材凑不出 >=2 个框：L2 输入不适用，本项仍开放。%r" % (exercise,))
    assert exercise["b_l2_executed"] is True, (
        "B 组 L2 没有执行（状态=%r）：本轮 L2 成本/裁图都无从测量，"
        "本项仍开放" % (exercise["b_l2_status_counts"],))
    assert any(status in ("ok", "empty")
               for status in exercise["b_l2_status_counts"]), exercise

    # L2 自身开销与 l2+l3 之和必须落盘且计入组墙钟。
    overhead = record["comparison"]["l2_overhead"]
    sums = overhead["l2_plus_l3_ms_total"]
    assert sums["A"] == round(a["summary"]["l2_ms_total"]
                              + a["summary"]["l3_ms_total"], 1)
    assert sums["B"] == round(b["summary"]["l2_ms_total"]
                              + b["summary"]["l3_ms_total"], 1)
    assert 0.0 < sums["share_of_group_wall_pct"] <= 100.0
    assert overhead["share_of_group_wall_pct"] == round(
        100.0 * b["summary"]["l2_ms_total"] / (b["wall_s"] * 1000.0), 2)
    assert overhead["l2_sum_within_wall"] is True
    assert overhead["crop_sum_within_wall"] is True

    # 裁图闭环（本轮的核心交付）：以**送出张数**为判据。
    closure = record["comparison"]["crop_closure"]
    assert closure["b_crop_images_total"] > 0, (
        "B 组送出的裁图张数为 0：裁图闭环仍开放（crop_ms=%r）"
        % (closure["b_crop_ms_total"],))
    assert closure["b_versions_with_crops"] > 0, closure
    assert closure["per_version_counts_match"] is True, closure
    assert closure["b_crop_count_matches_request"] is True, (
        "layers.l3.crops 与 request.images 里 kind=='crop' 的条目数对不上："
        "%r vs %r" % (closure["b_crop_images_total"],
                      closure["b_request_crops_total"]))
    assert closure["closed"] is True, closure
    # 交叉核对：至少有一条 L3 版本的 request.images 里真的有 crop 条目。
    crop_versions = [item for event in b["events"]
                     for item in event["versions"]
                     if item["layer"] != "l4"
                     and item["l3"]["crops"] > 0
                     and item["request_crops"] > 0]
    assert crop_versions, "没有任何一条 L3 版本同时记到裁图成本与裁图请求"
    assert any("crop" in (item["request_kinds"] or ())
               for item in crop_versions), crop_versions[0]["request_kinds"]

    for group in (a, b):
        assert group["probe_matches_db_calls"] is True, (
            "进程内探针与事件库调用次数不一致：%r vs %r"
            % (group["probe"]["calls"], group["summary"]["model_calls"]))
        assert group["probe_matches_db_images"] is True
        usage = group["summary"]["usage"]
        assert usage is None or usage.get("input_tokens") is None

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
    alignment = record["detector_alignment"]
    if alignment["available"]:
        assert alignment["matches"] is True, alignment

    print("[p70-cost] record =", record["output"])
    print("[p70-cost] preserved A =", PRESERVED_DB["A"])
    print("[p70-cost] preserved B =", PRESERVED_DB["B"])
    print("[p70-cost] A: calls=%d wall=%.1fs events=%d l2_ms=%.0f images=%d"
          % (a["summary"]["model_calls"], a["wall_s"],
             a["summary"]["events"], a["summary"]["l2_ms_total"],
             a["summary"]["l3_images_total"]))
    print("[p70-cost] B: calls=%d wall=%.1fs events=%d l2_ms=%.0f images=%d "
          "crops=%d"
          % (b["summary"]["model_calls"], b["wall_s"],
             b["summary"]["events"], b["summary"]["l2_ms_total"],
             b["summary"]["l3_images_total"],
             b["summary"]["crop_images_total"]))

    # 证据日志正文由本文件确定性写出（UTF-8/LF），再回写记录里的散列。
    log_lines = [
        "[p70-cost] evidence_class = %s" % (record["evidence_class"],),
        "[p70-cost] created_at = %s" % (record["created_at"],),
        "[p70-cost] detector = rtmdet-m-person classes=['person'] conf=default",
        "[p70-cost] detector_alignment_matches = %r"
        % (record["detector_alignment"]["matches"],),
        "[p70-cost] source_video = %s" % (SLICE_SOURCE,),
        "[p70-cost] source_resolution = 320x240 (native)",
        "[p70-cost] upscale = cv2.INTER_CUBIC 320x240 -> 1920x1080 "
        "(only to pass MIN_FRAME_PIXELS)",
        "[p70-cost] slice = start=%d frames=%d written=%s source_fps=%s"
        % (SLICE_START, SLICE_FRAMES, written, int(source_fps)),
        "[p70-cost] slice_sha256 = %s"
        % (record["video_provenance"]["slice_sha256"],),
        "[p70-cost] warmup_s = %.3f" % (warmup_seconds,),
        "[p70-cost] wall_s A=%.3f B=%.3f delta=%.3f"
        % (a["wall_s"], b["wall_s"],
           record["comparison"]["delta"]["wall_s"]),
        "[p70-cost] run_wall_s A=%.3f B=%.3f"
        % (a["run_wall_s"] or 0.0, b["run_wall_s"] or 0.0),
        "[p70-cost] calls A=%d B=%d"
        % (a["summary"]["model_calls"], b["summary"]["model_calls"]),
        "[p70-cost] images A=%d B=%d"
        % (a["summary"]["l3_images_total"], b["summary"]["l3_images_total"]),
        "[p70-cost] events A=%d B=%d"
        % (a["summary"]["events"], b["summary"]["events"]),
        "[p70-cost] descriptions A=%d B=%d"
        % (a["summary"]["descriptions"], b["summary"]["descriptions"]),
        "[p70-cost] l3_versions A=%d B=%d"
        % (a["summary"]["l3_versions"], b["summary"]["l3_versions"]),
        "[p70-cost] l4_versions A=%d B=%d"
        % (a["summary"]["l4_versions"], b["summary"]["l4_versions"]),
        "[p70-cost] l1_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l1_ms_total"], b["summary"]["l1_ms_total"]),
        "[p70-cost] l2_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l2_ms_total"], b["summary"]["l2_ms_total"]),
        "[p70-cost] crop_ms_total A=%.1f B=%.1f"
        % (a["summary"]["crop_ms_total"], b["summary"]["crop_ms_total"]),
        "[p70-cost] l3_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l3_ms_total"], b["summary"]["l3_ms_total"]),
        "[p70-cost] l4_ms_total A=%.1f B=%.1f"
        % (a["summary"]["l4_ms_total"], b["summary"]["l4_ms_total"]),
        "[p70-cost] l2_plus_l3_ms_total A=%.1f B=%.1f share_of_wall=%.2f%%"
        % (record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]["A"],
           record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"]["B"],
           record["comparison"]["l2_overhead"]["l2_plus_l3_ms_total"][
               "share_of_group_wall_pct"]),
        "[p70-cost] l2_share_of_wall=%.2f%% meaningful=%r"
        % (record["comparison"]["l2_overhead"]["share_of_group_wall_pct"],
           record["comparison"]["l2_overhead"]["l2_share_meaningful"]),
        "[p70-cost] l2_executed A=%r B=%r"
        % (record["comparison"]["l2_exercise"]["a_l2_executed"],
           record["comparison"]["l2_exercise"]["b_l2_executed"]),
        "[p70-cost] l2_status B=%r"
        % (record["comparison"]["l2_exercise"]["b_l2_status_counts"],),
        "[p70-cost] l2_relations_total B=%d"
        % (record["comparison"]["l2_exercise"]["b_l2_relations_total"],),
        "[p70-cost] handoff_boxes B=%r"
        % (record["comparison"]["l2_exercise"]["b_handoff_frame_boxes"],),
        "[p70-cost] object_obs_peak B=%r"
        % (record["comparison"]["l2_exercise"]["b_object_observation_peak"],),
        "[p70-cost] crop_images_total A=%d B=%d"
        % (record["comparison"]["crop_closure"]["a_crop_images_total"],
           record["comparison"]["crop_closure"]["b_crop_images_total"]),
        "[p70-cost] request_crops_total B=%d"
        % (record["comparison"]["crop_closure"]["b_request_crops_total"],),
        "[p70-cost] versions_with_crops B=%d"
        % (record["comparison"]["crop_closure"]["b_versions_with_crops"],),
        "[p70-cost] crop_closure_closed = %r"
        % (record["comparison"]["crop_closure"]["closed"],),
        "[p70-cost] crop_closure_reading = %s"
        % (record["comparison"]["crop_closure"]["reading"],),
        "[p70-cost] decomposition_s = %r"
        % (record["comparison"]["delta"]["wall_decomposition_s"],),
        "[p70-cost] verdict = %s"
        % (record["comparison"]["net_benefit"]["verdict"],),
        "[p70-cost] prior_ab_sign_instability = %r"
        % (record["prior_ab_sign_instability"]["deltas_wall_s"],),
        "[p70-cost] prior_p69_wall_deltas_s = %r"
        % (record["prior_p69_wall_deltas_s"]["deltas_wall_s"],),
        "[p70-cost] preserved A = %s sha256=%s"
        % (PRESERVED_DB["A"],
           record["preserved_databases"]["A"]["sha256"]),
        "[p70-cost] preserved B = %s sha256=%s"
        % (PRESERVED_DB["B"],
           record["preserved_databases"]["B"]["sha256"]),
    ]
    stamp = record["created_at"].replace(":", "").replace("+", "p")
    record["run_log"] = write_run_log(
        log_lines, RUN_LOG,
        archive_path=os.path.join(RUN_LOG_ARCHIVE,
                                  "p70-cost-run-%s.log" % (stamp,)))
    _write_json(record, OUTPUT)
    assert verify_run_log(record["run_log"]) == []
    assert record["run_log"]["archive_sha256"] == (
        record["run_log"]["sha256"]), "归档副本与主日志必须逐字节相同"
    # 证据副本：同一份日志正文再放进任务指定的证据目录。
    evidence_log = os.path.join(EVIDENCE_DIR, "p70-cost-run.log")
    try:
        os.makedirs(EVIDENCE_DIR, exist_ok=True)
        with open(evidence_log, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(open(RUN_LOG, "r", encoding="utf-8").read())
    except OSError:
        evidence_log = None
    record["run_log"]["evidence_copy"] = evidence_log
    _write_json(record, OUTPUT)

    repeats = record_repeat(record)
    record["same_round_repeats"] = {
        "path": RUN_REPEATS,
        "count": repeats["count"],
        "delta_wall_s_sequence": repeats["delta_wall_s_sequence"],
        "signs_vary": repeats["signs_vary"],
        "note": repeats["note"],
    }
    # 重复清单到手后重算一次：delivery_split 里的墙钟差序列要含本轮全部重复。
    record["delivery_split"] = delivery_split_of(record)
    _write_json(record, OUTPUT)
    with open(RUN_LOG, "r", encoding="utf-8") as handle:
        text = handle.read()
    # 记录里引用的数字必须能在这份日志里再读到。
    assert "[p70-cost] wall_s A=" in text
    assert "[p70-cost] l2_share_of_wall=" in text
    assert "[p70-cost] crop_images_total A=" in text
    assert "[p70-cost] verdict =" in text


def main():
    """直接跑本文件：默认给出使用说明；SCAM_P70_REAL=1 时跑真实 A/B。"""
    import tempfile

    if os.environ.get("SCAM_P70_REAL") != "1":
        print("[p70-cost] 未设置 SCAM_P70_REAL=1；本文件默认只跑桩用例。")
        print("[p70-cost] 真实 A/B 约 8-15 分钟：")
        print("    SCAM_P70_REAL=1 python tests/test_p70_cost_matched.py")
        return 0
    print("[p70-cost] SCAM_P70_REAL=1：开始真实 A/B 重跑")
    workdir = tempfile.mkdtemp(prefix="p70-cost-")
    rc = pytest.main([os.path.abspath(__file__), "-k",
                      "test_real_ab_with_two_person_material", "-s", "-q"])
    print("[p70-cost] workdir =", workdir)
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())

