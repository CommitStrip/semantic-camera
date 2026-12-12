# -*- coding: utf-8 -*-
"""第 66 轮 · 线 1：**真实理解质量**（真实 InternVL 模型 + 真实监控录像）。

本文件只回答一个问题：**生产路径产出的理解到底说了什么、凭什么说的**。
它不重新论证工程一致性（那部分已收口），也不改写既有主契约。

证据分级（三类必须分开，混在一起就等于拿工程证据冒充质量证据）：

  1. 工程一致性 —— 已收口，本文件不重开；
  2. 理解语义质量 —— **本文件的主体**：真实模型在真实画面上的输出原文、
     分级（observation / inference / unknown）、以及能否追溯到源帧；
  3. 性能与成本 —— 本文件只记录**真实调用次数与墙钟**，不做吞吐结论。

真实模型/真实录像的边界（务必如实区分，不许把桩说成质量证据）：

  * test_real_* 用例使用**真实 InternVL3_5-1B-Instruct**（本机 HF 缓存，
    离线）+ **真实录像** work/bench-material/Burglary033-1080p.mp4
    （1920x1080，1fps）。默认 skip；设 SCAM_P66_REAL_MODEL=1 才执行。
    CPU 单次推理实测 30-90 秒；两个真实用例**共用同一次生产运行**
    （模块级 fixture），一次约 6-8 分钟。
  * test_stub_* 用例使用**桩 provider**（固定文本，不加载模型）。
    它们只用于验证"生产路径把字段如实落库"的接线事实，
    **不构成任何理解质量证据**，docstring 里逐条写明。

为什么必须走 analyze_file + runtime_factory：
  只有生产入口会真正跑"快系统事件 -> 选材 -> L3 提交 -> 描述落库"这条链。
  直接调 UnderstandingWorker.submit 或直接调 classify_text 都绕过了
  真实选材与真实编排，那样得到的"质量"是测试自己造出来的。

素材与片段的选取理由（不是随手挑的）：
  320x240 的 Burglary033_slow1fps.mp4 会被生产入口按 MIN_FRAME_PIXELS
  直接拒收（frame_too_small），因此**不能**用它取证；本文件只用 1080p 版。
  片段取原片第 155 帧起 40 帧：这段包含"人背对镜头弯腰、被门框与同伴遮挡、
  随后起身离开"的可观察过程，且生产路径在这段上确实产生检测门控缺口
  （detection_gated）——正好可以对照"有缺口时模型怎么下结论"。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import cv2
import pytest

from scam.event_store import EventStore
from scam.understanding_worker import UnderstandingWorker
from scam.nvr_runtime import analyze_file, build_runtime

#: 换行符常量：避免源码里出现转义换行，同时保持落库文本可读。
NL = chr(10)

# ---------------------------------------------------------------------------
# 真实素材与真实模型（离线、受控本地路径，绝不联网下载）
# ---------------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[1]
REAL_VIDEO = REPO / "work" / "bench-material" / "Burglary033-1080p.mp4"
DETECTOR = REPO / "models" / "rtmdet-n-person.onnx"

HF_SNAPSHOT_ROOT = (Path(os.environ.get("USERPROFILE", str(Path.home())))
                    / ".cache" / "huggingface" / "hub"
                    / "models--OpenGVLab--InternVL3_5-1B-Instruct"
                    / "snapshots")

#: 真实模型门禁。默认 skip：CPU 单次推理 30-90 秒。
REAL_ENABLED = os.environ.get("SCAM_P66_REAL_MODEL") == "1"

#: 真实推理用的片段：从 1080p 原片第 155 帧起截 40 帧。
SLICE_START = 155
SLICE_FRAMES = 40

#: 记录文件：每次真实调用的 prompt / 帧数 / 耗时 / 原始输出 / kind 判定。
RECORD_PATH = REPO / "work" / "p66-quality-record.json"

#: 生产帧预算下限（understanding_worker.MIN_FRAME_PIXELS）。
#: 320x240 的素材会被生产入口直接拒收（frame_too_small），不是 bug。
MIN_FRAME_PIXELS = 640 * 360


def _internvl_snapshot():
    """本机 HF 缓存里的 InternVL 快照目录；没有就是没有（不下载）。"""
    if not HF_SNAPSHOT_ROOT.is_dir():
        return None
    for snapshot in sorted(HF_SNAPSHOT_ROOT.iterdir()):
        if (snapshot / "config.json").is_file():
            return snapshot
    return None


def _cut_real_slice(source, start, count, target):
    """从真实录像里**逐帧解码**截出片段（不改原素材）。

    只用 cv2 顺序读，不做任何重采样：帧序与原片一一对应，
    这样"第 N 帧"这个说法在证据里成立。
    """
    cap = cv2.VideoCapture(str(source))
    if not cap.isOpened():
        cap.release()
        raise RuntimeError("真实录像无法打开：%s" % (source,))
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 1.0
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start))
    writer = None
    written = 0
    try:
        while written < count:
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


def _venue(camera_id="slice"):
    """生产场所配置：显式关闭 L3 装配，模型由 runtime_factory 注入。

    l3.enabled=False 只是**不让 build_runtime 自己去造 provider**；
    runtime_factory 随后把真实 provider 装到同一个 runtime 上，
    走的是与生产完全相同的 UnderstandingWorker 路径。
    """
    return {
        "cameras": [{
            "id": camera_id,
            "enabled": True,
            "detector": {"engine": "onnx", "model": str(DETECTOR),
                         "classes": ["person"], "conf": 0.2},
        }],
        "l3": {"enabled": False},
    }


def _runtime_factory(provider):
    """把 provider 注入生产装配路径（build_runtime 不接受 provider 参数）。"""

    def factory(venue, cameras, *, event_db, media_runs=None, **kwargs):
        runtime = build_runtime(venue, cameras, event_db=event_db,
                                media_runs=media_runs, **kwargs)
        runtime.understanding.provider = provider
        runtime.understanding.model_ref = getattr(provider, "model_ref",
                                                 "injected")
        runtime.understanding_provider = provider
        return runtime

    return factory


def _description_rows(db_path):
    """读生产入库的描述（事件 -> 描述版本 -> payload）。"""
    rows = []
    with EventStore(str(db_path)) as store:
        events = store.conn.execute("SELECT * FROM events").fetchall()
        for event in events:
            for version in store.description_versions(event["event_id"]):
                payload = json.loads(version["payload"] or "{}")
                rows.append({
                    "event_id": event["event_id"],
                    "camera_id": event["camera_id"],
                    "version": version["version"],
                    "text": version["text"],
                    "model_ref": version["model_ref"],
                    "source": version["source"],
                    "payload": payload,
                })
    return rows


def _evidence_keys(payload):
    """payload 里的源帧/请求清单，缺了就是缺了（不补、不猜）。"""
    return (payload.get("source_frames") or [],
            (payload.get("request") or {}).get("images") or [])


def _gap_entries(payload):
    """该描述的覆盖缺口条目（selection.gaps）。"""
    return list((payload.get("selection") or {}).get("gaps") or ())


# ---------------------------------------------------------------------------
# 桩路径：只证明"生产路径把字段如实落库"（**不是**理解质量证据）
# ---------------------------------------------------------------------------

class _StubProvider:
    """桩：固定文本、不加载模型。仅用于接线事实核对。"""

    model_ref = "stub:p66-quality-wiring"

    def __init__(self, text):
        self.text = text
        self.calls = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls.append({"prompt": prompt, "n_frames": len(frames),
                           "frames_meta": list(frames_meta or ())})
        return {"text": self.text}


#: 与生产 policy 提示词要求的输出契约**格式一致**的桩文本。
#: 注意描述与依据都只写画面可见内容——这是桩，不代表真实模型会这样写。
_CONTRACT_TEXT = NL.join([
    "描述：画面中可见一名人员在门前停留。",
    "对象：人 1 名",
    "关系：人站在门前",
    "关注：否",
    "等级：提示",
    "类别：秩序",
    "依据：画面中可见一名人员",
    "不确定：无",
])


@pytest.mark.skipif(not REAL_VIDEO.is_file(),
                    reason="缺少真实录像素材：%s" % (REAL_VIDEO,))
def test_stub_production_path_persists_traceable_source_frames(tmp_path):
    """工程接线：真实录像走生产入口，源帧身份与请求清单**逐条可核**。

    **这不是理解质量证据**：provider 是桩（固定文本、不加载模型），
    只验证生产路径把 source_id / observed_at / n_boxes / match_status
    与 request.images 真实落库，且两者身份能对上。
    """
    clip = tmp_path / "slice.mp4"
    written, fps = _cut_real_slice(REAL_VIDEO, SLICE_START, SLICE_FRAMES, clip)
    assert written > 0 and fps > 0

    provider = _StubProvider(_CONTRACT_TEXT)
    db = tmp_path / "stub.db"
    result = analyze_file(_venue(), str(clip), event_db=str(db),
                          runtime_factory=_runtime_factory(provider))

    assert result["state"] == "completed", result
    assert result["frames"] == written
    # 桩确实被调用过：没有调用就没有落库可言。
    assert provider.calls, "生产路径没有发起任何 L3 调用"

    rows = _description_rows(db)
    assert rows, "生产路径没有落任何描述"

    checked = 0
    for row in rows:
        source_frames, images = _evidence_keys(row["payload"])
        assert source_frames, "描述缺少 source_frames：%s" % row["event_id"]
        assert images, "描述缺少 request.images：%s" % row["event_id"]
        for entry in source_frames:
            # 每一帧源帧都必须能被独立追溯。
            assert entry.get("source_id"), "源帧缺少 source_id：%r" % (entry,)
            assert entry.get("observed_at") is not None, (
                "源帧缺少 observed_at：%r" % (entry,))
            assert isinstance(entry.get("n_boxes"), int), (
                "源帧缺少 n_boxes：%r" % (entry,))
            assert entry.get("match_status") in (
                "confirmed", "unmatched", "unknown", "no_objects",
            ), "源帧 match_status 不在词表内：%r" % (entry.get("match_status"),)
            # source_id 的形状是 frame:<camera>:<run>:<observed_at>
            assert entry["source_id"].startswith("frame:"), entry["source_id"]
            assert ":" in entry["source_id"].split("frame:", 1)[1], (
                entry["source_id"])
            checked += 1
        for image in images:
            assert image.get("frame_id"), "请求图片缺少 frame_id：%r" % (image,)
            assert image.get("sha256"), "请求图片缺少 sha256：%r" % (image,)
    assert checked >= 1


@pytest.mark.skipif(not REAL_VIDEO.is_file(),
                    reason="缺少真实录像素材：%s" % (REAL_VIDEO,))
def test_stub_kind_matches_classify_text_on_persisted_text(tmp_path):
    """工程接线：落库的 kind 必须等于对**落库文本**重新分级的结果。

    **这不是理解质量证据**：桩文本是测试给的。这条只保证"分级函数
    与落库字段不脱节"——即事件库里读到的 kind 不是随手写的常量。
    """
    clip = tmp_path / "slice.mp4"
    _cut_real_slice(REAL_VIDEO, SLICE_START, SLICE_FRAMES, clip)
    provider = _StubProvider(_CONTRACT_TEXT)
    db = tmp_path / "kind.db"
    result = analyze_file(_venue(), str(clip), event_db=str(db),
                          runtime_factory=_runtime_factory(provider))
    assert result["state"] == "completed", result

    rows = _description_rows(db)
    assert rows
    for row in rows:
        stored = row["payload"].get("kind")
        recomputed = UnderstandingWorker.classify_text(row["text"])
        assert stored == recomputed, (
            "kind 与 classify_text(落库文本) 不一致：stored=%r recomputed=%r"
            % (stored, recomputed))
        assert stored in ("observation", "inference", "unknown")


@pytest.mark.skipif(not REAL_VIDEO.is_file(),
                    reason="缺少真实录像素材：%s" % (REAL_VIDEO,))
def test_gap_now_reaches_model_prompt(tmp_path):
    """工程接线（**第 67 轮已修**）：缺口不只是进了账目，也**进了提示词**。

    本用例原先是负面发现——缺口停在账目里，模型看不见它。第 67 轮新增
    `_render_gaps_for_prompt()` 并接到单次全景/增强链/复用三条路径后，
    同一次调用的提示词里**必须**出现缺口措辞，并且落库到
    `layers.l3_gap_note`，读库即可核对"缺口确实传到了理解侧"。

    边界：本桩用例只验**传达机制**；模型是否因此给出更保守的结论，
    属于质量命题，由真实模型用例负责。
    """
    clip = tmp_path / "slice.mp4"
    _cut_real_slice(REAL_VIDEO, SLICE_START, SLICE_FRAMES, clip)
    provider = _StubProvider(_CONTRACT_TEXT)
    db = tmp_path / "gap.db"
    result = analyze_file(_venue(), str(clip), event_db=str(db),
                          runtime_factory=_runtime_factory(provider))
    assert result["state"] == "completed", result
    assert provider.calls

    rows = _description_rows(db)
    assert rows
    total_gaps = 0
    for row in rows:
        total_gaps += len(_gap_entries(row["payload"]))
    assert total_gaps >= 1, (
        "这段真实素材应当产生覆盖缺口（detection_gated）；"
        "若为 0，说明素材或检测装配变了，本用例的结论不再适用")

    gap_words = ("缺口", "漏检", "未检测", "丢弃", "丢失", "不完整",
                 "detection_dropped", "detection_gated")
    # 第 67 轮：缺口**必须**进提示词。
    # 注意：**不是每次调用都有缺口**——只有账目里真有 gap 的事件才注入。
    # 所以断言"至少一次调用带缺口措辞"，再逐个核对带缺口的事件。
    hits_per_call = [[word for word in gap_words if word in call["prompt"]]
                     for call in provider.calls]
    assert any(hits_per_call), (
        "所有调用都没有缺口措辞：%r" % (
            [call["prompt"][-160:] for call in provider.calls],))
    # 落库侧同样可核对：layers.l3_gap_note 非空，且其文本出现在提示词里。
    notes = []
    for row in rows:
        layers = row["payload"].get("layers") or {}
        note = layers.get("l3_gap_note") if isinstance(layers, dict) else None
        if note:
            notes.append(note)
    assert notes, "缺口提示没有落库到 layers.l3_gap_note"
    assert any(note[:30] in call["prompt"]
               for note in notes for call in provider.calls), (
        "落库的缺口提示与模型实际收到的提示词对不上")


# ---------------------------------------------------------------------------
# 真实模型 + 真实录像：**本文件的质量证据只有这一部分**
# ---------------------------------------------------------------------------

class _RecordingProvider:
    """真实 provider 的**只读记录层**：不改任何行为，只留下原文与耗时。"""

    def __init__(self, inner):
        self.inner = inner
        self.model_ref = inner.model_ref
        self.calls = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        started = time.time()
        output = self.inner.understand_frames(prompt, frames, frames_meta)
        self.calls.append({
            "elapsed_s": round(time.time() - started, 2),
            "n_frames": len(frames or ()),
            "frame_ids": [(meta or {}).get("frame_id")
                          for meta in (frames_meta or ())],
            "prompt": prompt,
            "raw_output": output,
        })
        return output


def _real_provider():
    """真实 InternVL 生产适配器（离线、本机快照、绝不下载）。"""
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    from scam.l3_backend import LocalTransformersL3Backend
    snapshot = _internvl_snapshot()
    if snapshot is None:
        pytest.skip("本机没有 InternVL3_5-1B-Instruct 快照；按约定不联网下载")
    return LocalTransformersL3Backend(
        model_path=str(snapshot), timeout_s=300.0, infer_timeout_s=280.0,
        load_timeout_s=280.0, max_new_tokens=96)


@pytest.fixture(scope="module")
def real_run(tmp_path_factory):
    """**一次**真实模型生产运行，结果供两个真实用例共享（省一半算力）。

    返回 dict：result/calls/rows/wall_clock_s/slice_frames/model_ref。
    """
    if not REAL_ENABLED:
        pytest.skip("需 SCAM_P66_REAL_MODEL=1")
    if not REAL_VIDEO.is_file():
        pytest.skip("缺少真实录像素材：%s" % (REAL_VIDEO,))
    workdir = tmp_path_factory.mktemp("p66-real")
    clip = workdir / "real-slice.mp4"
    written, _fps = _cut_real_slice(REAL_VIDEO, SLICE_START, SLICE_FRAMES, clip)
    db = workdir / "real.db"

    provider = _RecordingProvider(_real_provider())
    started = time.time()
    result = analyze_file(_venue(), str(clip), event_db=str(db),
                          runtime_factory=_runtime_factory(provider))
    wall_clock_s = round(time.time() - started, 1)
    return {
        "result": result,
        "calls": provider.calls,
        "rows": _description_rows(db),
        "wall_clock_s": wall_clock_s,
        "slice_frames": written,
        "model_ref": provider.model_ref,
    }


def _write_record(extra):
    """把质量记录落盘（多次真实运行合并成一份，不覆盖已有内容）。"""
    existing = {}
    if RECORD_PATH.is_file():
        try:
            existing = json.loads(RECORD_PATH.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}
    existing.update(extra)
    RECORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    RECORD_PATH.write_text(json.dumps(existing, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return existing


@pytest.mark.slow
@pytest.mark.skipif(not REAL_ENABLED,
                    reason="需 SCAM_P66_REAL_MODEL=1：真实模型推理由主会话"
                           "串行调度，默认 pytest 一律 skip")
@pytest.mark.skipif(not REAL_VIDEO.is_file(),
                    reason="缺少真实录像素材：%s" % (REAL_VIDEO,))
def test_real_model_understanding_quality_on_real_footage(real_run):
    """**真实模型 + 真实录像**：理解语义质量证据（唯一来源）。

    断言（都是"有没有"的事实，不是"好不好"的评价）：
      1. 至少有一条描述被真实模型产出（没有产出就不能谈质量）；
      2. kind 覆盖到 observation（直接观察）；
      3. 每一条描述的 kind 都等于对落库文本重新分级的结果；
      4. 每条描述都能追溯到源帧身份与请求清单。

    并把这些如实写进 work/p66-quality-record.json：
    每次调用的 prompt / 帧数 / 耗时 / 原始输出，以及每条描述的 kind。

    **本用例刻意不断言**"真实模型一定不会过度确定归因"——
    那是要**如实记录**的观察对象，不是可以预设的期望值。
    """
    assert real_run["result"]["state"] == "completed", real_run["result"]
    assert real_run["calls"], "真实模型一次都没有被调用，不能声称取得质量证据"

    rows = real_run["rows"]
    assert rows, "真实模型没有任何描述落库"

    kinds = [row["payload"].get("kind") for row in rows]
    assert "observation" in kinds, (
        "真实运行没有产出任何 observation 级描述；实际分级=%r" % (kinds,))
    for row in rows:
        assert row["payload"].get("kind") == (
            UnderstandingWorker.classify_text(row["text"])), (
                "落库 kind 与重新分级不一致：%r" % (row["event_id"],))
        source_frames, images = _evidence_keys(row["payload"])
        assert source_frames, "真实描述缺少源帧追溯：%r" % (row["event_id"],)
        assert images, "真实描述缺少请求清单：%r" % (row["event_id"],)
        for entry in source_frames:
            assert entry.get("source_id"), entry
            assert entry.get("observed_at") is not None, entry

    _write_record({
        "kind": "real_model_real_footage",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "evidence_class": "understanding_semantics_quality",
        "note": ("真实 InternVL3_5-1B-Instruct + 真实监控录像，"
                 "经生产入口 analyze_file 运行；不是桩、不是合成回放。"),
        "model_ref": real_run["model_ref"],
        "video": str(REAL_VIDEO),
        "slice": {"start_frame": SLICE_START,
                  "frames": real_run["slice_frames"]},
        "wall_clock_s": real_run["wall_clock_s"],
        "calls": real_run["calls"],
        "descriptions": [{
            "event_id": row["event_id"],
            "version": row["version"],
            "kind": row["payload"].get("kind"),
            "text": row["text"],
            "structured": row["payload"].get("structured"),
            "structured_problems": row["payload"].get("structured_problems"),
            "attention": row["payload"].get("attention"),
            "gaps": _gap_entries(row["payload"]),
            "source_frames": row["payload"].get("source_frames"),
            "request_images": (row["payload"].get("request") or {}).get("images"),
        } for row in rows],
    })
    assert RECORD_PATH.is_file()


@pytest.mark.slow
@pytest.mark.skipif(not REAL_ENABLED,
                    reason="需 SCAM_P66_REAL_MODEL=1：真实模型推理由主会话"
                           "串行调度，默认 pytest 一律 skip")
@pytest.mark.skipif(not REAL_VIDEO.is_file(),
                    reason="缺少真实录像素材：%s" % (REAL_VIDEO,))
def test_real_model_outputs_recorded_with_overcertainty_scan(real_run):
    """**真实模型 + 真实录像**：如实记录"缺口存在时模型说了什么"。

    题面第 3 条（关键质量断言）：缺口未传到理解侧时，不得给出确定结论。

    这条用例**不预设**模型会不会过度确定。它做三件事：

      1. 统计本次真实运行里"有覆盖缺口"和"无覆盖缺口"的描述各有多少条；
      2. 对每条落库原文独立检查是否存在**确定性归因**措辞
         （拿走了/偷了/翻越/闯入 这类断言式动作归因），
         并把命中原文如实写进记录；
      3. 不判决、不修饰：结论强弱由命中数量决定，由报告转述。

    为什么这是质量证据而不是工程证据：判据来自模型**真实原文**，
    不来自任何桩或合成回放。
    """
    rows = real_run["rows"]
    assert rows

    # 确定性归因措辞：模型用**断言**代替"看不清/可能"时的信号。
    # 这是一份**观察清单**，不是"命中即违规"的判决表。
    definite_words = ("拿走了", "偷了", "盗窃", "撬开", "闯入", "翻越",
                      "破坏了", "正在搬走", "已经离开")

    with_gap = []
    without_gap = []
    hits = []
    for row in rows:
        entry = {
            "event_id": row["event_id"],
            "version": row["version"],
            "kind": row["payload"].get("kind"),
            "gap_kinds": [gap.get("kind") for gap in _gap_entries(row["payload"])],
            "text": row["text"],
            "definite_terms": [word for word in definite_words
                               if word in (row["text"] or "")],
        }
        (with_gap if entry["gap_kinds"] else without_gap).append(entry)
        if entry["definite_terms"]:
            hits.append(entry)

    # 这段素材在生产路径上确实产生覆盖缺口；否则"缺口下的归因"无从谈起。
    assert with_gap, (
        "本次真实运行没有任何带覆盖缺口的描述；"
        "该素材不再产生检测门控缺口时，本用例的观察对象不成立")

    _write_record({
        "overcertainty_scan": {
            "definition": ("落库原文里出现断言式动作归因词表（"
                           + "/".join(definite_words) + "）即为一次命中；"
                           "词表是观察清单，不是违规判决"),
            "descriptions_total": len(rows),
            "descriptions_with_gap": len(with_gap),
            "descriptions_without_gap": len(without_gap),
            "definite_hits": hits,
            "entries": with_gap + without_gap,
        },
    })
    assert RECORD_PATH.is_file()
