# -*- coding: utf-8 -*-
"""P66 交付门 · 线 3：长期运行可见性（含过载与故障注入）。

本文件测的是**可见性与调度**，不是理解质量。两类证据必须分开读：

* 真实的部分：真实录像 work/bench-material/Burglary033-1080p.mp4
  （1259 帧 @1fps，1920x1080）经生产适配器 VusObservationAdapter 与生产
  运行时 ConvergenceRuntime 推进；检测器是真实的 RTMDet tiny-coco ONNX
  权重（work/detector-candidates/rtmdet-tiny-coco.onnx）；事件库是生产的
  EventStore；状态读的是生产接口 runtime.status()。
* 桩的部分：理解模型 provider 是**桩**。它只会 sleep 后返回一句固定文本，
  **不产生任何理解语义**。因此本文件里的描述文本、以及由此产生的
  "理解质量" 一律不是证据；本文件只断言"损失/积压/降级这些事实是否被
  记录并可读"。桩在记录里显式标成 stub_provider_real_video。

为什么用桩：真实 InternVL3.5-1B 在 CPU 上单次推理约 40 秒，长时间连续
运行会跑成几十分钟，本线要的是**在几十秒内有界资源下可测量的连续运行**，
不是模型质量。真实模型的质量证据由并行的另一条线产出。

覆盖的五项可见性（每一项都必须给出"证据字段名 + 实测值"）：
  1. 丢证据 —— 快系统检测队列溢出（detection_dropped）
  2. 错配   —— 源帧与该帧观察对不上（match_status）
  3. 覆盖缺口 —— L3 失败导致该事件根本没被理解（l3_* gap / complete=False）
  4. 积压   —— 理解队列满/延后（queued / deferred / evicted）
  5. 降级   —— 材料保留未生效、理解不可用（material_retention.degraded /
                understanding.last_error）

纪律：只读生产入库结果与生产状态接口；不用辅助函数返回值代替入库。
产物（显式联跑）：work/p66-longrun-record.json（**只有显式设置
SCAM_P70_ALLOW_RECORD_WRITE=1 时才写它**；默认落系统临时目录——受保护记录
不许因为跑了一次脚本就被重写）。

    SCAM_P66_LONG=1 SCAM_P70_ALLOW_RECORD_WRITE=1 python tests/test_p66_longrun_visibility.py
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from scam.event_store import EventStore
from scam.nvr_runtime import ConvergenceRuntime

#: 真实录像。320x240 的 slow1fps 会被 MIN_FRAME_PIXELS 拒收，只能用 1080p。
VIDEO = os.path.join("work", "bench-material", "Burglary033-1080p.mp4")

#: 真实检测器权重（本机已有）。没有它事件里就没有对象框，
#: "错配" 一项无从产生，矩阵会缺一行。
DETECTOR = os.path.join("work", "detector-candidates", "rtmdet-tiny-coco.onnx")

#: 记录产物（显式联跑且显式开闸时写入）。
OUTPUT = os.path.join("work", "p66-longrun-record.json")

#: 落盘守卫（第 70 轮）：work/p66-longrun-record.json 是已接受证据（不回填、
#: 不重写）。默认参数不许写到它上面；只有显式开闸才写受保护路径。
ALLOW_RECORD_WRITE_ENV = "SCAM_P70_ALLOW_RECORD_WRITE"


def record_target(default_path=None):
    """记录落盘目标：不开闸时落系统临时目录，绝不碰受保护的 work 记录。"""
    if os.environ.get(ALLOW_RECORD_WRITE_ENV) == "1":
        return str(default_path or OUTPUT)
    import tempfile
    return os.path.join(tempfile.mkdtemp(prefix="scam-p70-p66-longrun-"),
                        "p66-longrun-record.json")

#: 桩 provider 的模型名。任何读记录的人一眼能看出这不是真实理解质量。
STUB_MODEL_REF = "stub:p66-longrun-not-quality-evidence"


# ---------------------------------------------------------------------------
# 桩 provider：只制造"慢"和"失败"，不做任何语义判定
# ---------------------------------------------------------------------------
class StubProvider:
    """理解模型**桩**。只 sleep，返回固定文本；不参与语义判定。

    delay 用来把理解执行位占满，制造**积压**；mode="timeout" 用来制造
    **L3 失败**（故障注入）。两种行为都不产生理解质量证据。
    """

    def __init__(self, delay=1.5, mode="ok"):
        self.delay = float(delay)
        self.mode = mode
        self.calls = 0
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
        time.sleep(self.delay)
        if self.mode == "timeout":
            raise TimeoutError("p66_stub_l3_timeout")
        return {"text": "一名人员经过。"}


class LoopingAdapter:
    """生产 VusObservationAdapter + MediaFileSource，片尾重开、不按 fps 节流。

    为什么不节流：真实值守里一路相机是 1fps，检测一帧要 0.2 秒，队列不会
    溢出——那样"过载"这一项永远测不到，计数器恒为 0，正是任务书禁止的
    "假健康"。这里按录像解码速度（约 60fps）喂帧，制造真实的有界队列
    溢出；溢出路径本身（丢旧保新 + 计数 + 记进事件账目）完全是生产的。

    片尾重开与生产 CameraSource(source_kind="file") 的回绕语义一致，
    保证连续运行不因片尾结束。
    """

    def __init__(self, camera_id, path=VIDEO):
        self.camera_id = camera_id
        self.path = path
        self.run_id = "loop:%s" % (camera_id,)
        self.reopens = 0
        self._inner = None
        self._open()

    def _open(self):
        from scam.source import MediaFileSource
        from scam.vus_adapter import VusObservationAdapter
        source = MediaFileSource(self.path)
        if not source.open():
            raise RuntimeError("录像打开失败：%s" % (self.path,))
        # media_anchor 固定成常量：循环回放时时间轴连续，事件不会因为
        # 每轮锚点漂移而被切成无数碎片。
        self._inner = VusObservationAdapter(
            camera_id=self.camera_id, run_id=self.run_id, source=source,
            media_anchor=1000.0, media_time_kind="media_relative")

    def read_frame(self):
        ok, frame, observations, stamp = self._inner.read_frame()
        if not ok:
            self.reopens += 1
            self._inner.close()
            self._open()
            ok, frame, observations, stamp = self._inner.read_frame()
        return ok, frame, observations, stamp

    def close(self):
        self._inner.close()


def _detector():
    from scam.detector_base import ACTION_SUBJECT_CLASSES
    from scam.detector_factory import plan_detector
    plan = plan_detector(DETECTOR, classes=ACTION_SUBJECT_CLASSES)
    if not plan.ok:
        pytest.skip("检测器权重不可用（%s）：%s" % (plan.issue, plan.detail))
    return plan.detector


def _require_inputs():
    if not os.path.isfile(VIDEO):
        pytest.skip("缺少真实录像：%s" % (VIDEO,))
    if not os.path.isfile(DETECTOR):
        pytest.skip("缺少真实检测器权重：%s" % (DETECTOR,))


def _cameras(count=2):
    return [{"id": "cam%d" % index, "source": VIDEO, "source_kind": "file",
             "enabled": True, "grid": {"rows": 18, "cols": 22}, "zones": []}
            for index in range(count)]


def _make_runtime(tmp_path, provider, *, cameras=2, retention_cfg=None,
                  understand_max_queue=2):
    """装配生产运行时 ConvergenceRuntime（build_runtime 返回的同一个类）。

    直接用构造函数是因为需要注入循环回放适配器；除此之外检测、理解调度、
    事件投影、账目落库全部走生产实现。理解 provider 是桩。
    """
    from scam.convergence_detection import CameraDetection
    from scam.understanding_worker import UnderstandingWorker

    detector = _detector()
    cam_cfgs = _cameras(cameras)
    root = os.fspath(tmp_path)
    adapters = {}

    def adapter_factory(camera):
        adapter = LoopingAdapter(camera["id"])
        adapters[camera["id"]] = adapter
        return adapter

    # 有界队列：任务书要求 max_queue 小，让过载真的发生。
    original_max_queue = UnderstandingWorker.MAX_QUEUE
    UnderstandingWorker.MAX_QUEUE = int(understand_max_queue)
    try:
        runtime = ConvergenceRuntime(
            cam_cfgs, event_db=os.path.join(root, "events.db"),
            adapter_factory=adapter_factory,
            detection_factory=lambda camera: CameraDetection(camera, detector),
            retention_cfg=retention_cfg,
            # 静默闭合放长：每轮事件跨整段运行，便于观察长事件账目。
            quiesce_s=90.0, merge_gap_s=89.0)
    finally:
        UnderstandingWorker.MAX_QUEUE = original_max_queue
    runtime.understanding.provider = provider
    runtime.understanding.model_ref = STUB_MODEL_REF
    return runtime


def _sample(runtime):
    """采一次生产状态接口，只取本线关心的字段。

    额外带上"尚未被事件认领的检测丢弃数"：生产实现把丢弃按相机暂存，
    在下一次 submit 时才写进该事件账目。这段暂存量在 status() 里**没有**
    字段，只能读运行时内部表——它正是本线要如实标出来的可见性缺口。
    """
    status = runtime.status()
    understanding = status.get("understanding") or {}
    detection_queues = {
        camera_id: state["queue"].qsize()
        for camera_id, state in runtime._detection_queues.items()}
    with runtime._lock:
        unclaimed = sum(int(value or 0)
                        for value in runtime._detection_drops.values())
    return {
        "unclaimed_detection_drops": unclaimed,
        "at_s": None,
        "detection_dropped": status.get("detection_dropped"),
        "detection_queue_depth": detection_queues,
        "open_events": status.get("open_events"),
        "unassociated_observations": status.get("unassociated_observations"),
        "understanding": {
            "queued": understanding.get("queued"),
            "deferred": understanding.get("deferred"),
            "submitted": understanding.get("submitted"),
            "dropped": understanding.get("dropped"),
            "evicted": understanding.get("evicted"),
            "merged": understanding.get("merged"),
            "ok": understanding.get("ok"),
            "failed": understanding.get("failed"),
            "last_error": understanding.get("last_error"),
        },
        "material_retention": status.get("material_retention"),
        "threads_alive": status.get("threads_alive"),
        "error_count": len(status.get("errors") or ()),
    }


def _event_payload(db, event_id):
    with EventStore(db) as store:
        row = store.conn.execute(
            "SELECT payload FROM events WHERE event_id=?",
            (event_id,)).fetchone()
    assert row is not None, "事件不存在：%r" % (event_id,)
    return json.loads(row["payload"] or "{}")


def _ledger_census(db):
    """全库事件作用域账目普查（生产写入口是 _apply_selection_snapshot）。"""
    with EventStore(db) as store:
        rows = store.conn.execute(
            "SELECT event_id, state FROM events").fetchall()
    events = 0
    with_gap = 0
    incomplete = 0
    gap_kinds = {}
    detection_drops = 0
    gated_skips = 0
    evicted = 0
    for row in rows:
        events += 1
        ledger = _event_payload(db, row["event_id"]).get("selection_ledger")
        if not isinstance(ledger, dict):
            continue
        gaps = ledger.get("gaps") or []
        if gaps:
            with_gap += 1
        if ledger.get("complete") is False:
            incomplete += 1
        for gap in gaps:
            kind = str(gap.get("kind"))
            gap_kinds[kind] = gap_kinds.get(kind, 0) + 1
        detection_drops += int(ledger.get("detection_drops") or 0)
        gated_skips += int(ledger.get("gated_skips") or 0)
        evicted += int(ledger.get("evicted_materials") or 0)
    return {"events": events, "events_with_gaps": with_gap,
            "events_incomplete": incomplete, "gap_kinds": gap_kinds,
            "detection_drops": detection_drops, "gated_skips": gated_skips,
            "evicted_materials": evicted}


def _match_status_census(db):
    """所有描述版本里逐帧的 match_status 分布（错配的证据字段）。"""
    census = {}
    samples = {}
    with EventStore(db) as store:
        rows = store.conn.execute("SELECT event_id FROM events").fetchall()
        for row in rows:
            for version in store.description_versions(row["event_id"]):
                payload = json.loads(version["payload"] or "{}")
                frames = payload.get("source_frames") or []
                if not isinstance(frames, list):
                    continue
                for frame in frames:
                    if not isinstance(frame, dict):
                        continue
                    status = str(frame.get("match_status"))
                    census[status] = census.get(status, 0) + 1
                    if status not in samples:
                        samples[status] = {
                            "source_id": frame.get("source_id"),
                            "observed_at": frame.get("observed_at"),
                            "n_boxes": frame.get("n_boxes"),
                            "facts": frame.get("facts"),
                            "match_rule": frame.get("match_rule"),
                        }
    return {"census": census, "samples": samples}


# ---------------------------------------------------------------------------
# 1) 连续运行 + 过载：计数器必须真的涨，不是恒为 0 的假健康
# ---------------------------------------------------------------------------
def run_longrun(tmp_path, *, duration_s=20.0, sample_s=2.5,
                understand_max_queue=2, retention_cfg=None,
                out_path=None):
    """有界资源下连续运行一段，采样 status()，再普查事件账目。"""
    _require_inputs()
    provider = StubProvider(delay=1.5)
    runtime = _make_runtime(tmp_path, provider,
                            understand_max_queue=understand_max_queue,
                            retention_cfg=retention_cfg)
    started_at = time.time()
    samples = []
    runtime.start()
    try:
        while time.time() - started_at < duration_s:
            time.sleep(sample_s)
            sample = _sample(runtime)
            sample["at_s"] = round(time.time() - started_at, 2)
            samples.append(sample)
    finally:
        runtime.stop()
    wall_s = round(time.time() - started_at, 2)
    db = os.path.join(os.fspath(tmp_path), "events.db")
    record = {
        "schema": "p66-longrun-record/1",
        "line": "longrun_visibility",
        "evidence_class": "stub_provider_real_video",
        "limitations": [
            "理解模型 provider 是桩：只 sleep 后返回固定文本，不产生任何"
            "理解语义。本记录的文本类字段不是理解质量证据。",
            "本线测的是可见性与调度：损失/错配/缺口/积压/降级这些事实是否"
            "被记录并可读，不是模型说得对不对。",
            "连续运行属于有界时长抽样，不声称跑满全年；资源上限由小队列"
            "（理解 max_queue=%d、检测队列 2）与桩推理延迟共同构成。"
            % understand_max_queue,
        ],
        "inputs": {
            "video": VIDEO,
            "video_frames": 1259,
            "video_resolution": "1920x1080",
            "detector": DETECTOR,
            "stub_model_ref": STUB_MODEL_REF,
            "understand_max_queue": understand_max_queue,
            "detection_queue_max": runtime.DETECTION_QUEUE_SIZE,
            "cameras": len(runtime.cameras),
            "retention_cfg": retention_cfg,
        },
        "run": {
            "wall_s": wall_s,
            "samples": len(samples),
            "stub_provider_calls": provider.calls,
            "sample_interval_s": sample_s,
        },
        "time_series": samples,
        "ledger_census": _ledger_census(db),
        "match_status_census": _match_status_census(db),
        "final_status": _sample(runtime),
        # 生产状态接口的字段清单：用于核对"某项到底有没有状态字段"。
        "final_status_keys": sorted(runtime.status().keys()),
    }
    record["visibility"] = _visibility_matrix(record)
    record["visibility_gaps"] = _visibility_gaps(record)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)
        record["output"] = out_path
    return record


def _visibility_matrix(record, fault=None):
    """五项掩码的可见性矩阵：是否可见 + 证据字段名 + 实测值。

    实测值取自本次运行的生产入库结果与生产状态接口；取不到的如实写
    None 并标可见性，不编数字。

    fault 给定时，**覆盖缺口**一行的实测值取自故障注入段——因为连续运行
    段的理解桩总是成功返回，本来就不该有 L3 失败。把"这一段没有 L3 失败"
    当成"缺口不可见"是错的，反过来拿别的 gap 冒充 L3 缺口也是错的，
    所以两段各自来源、行里写清来源。
    """
    series = record["time_series"] or []
    first = series[0] if series else {}
    last = series[-1] if series else {}
    peak_queued = max((int((row.get("understanding") or {}).get("queued") or 0)
                       for row in series), default=0)
    peak_deferred = max((int((row.get("understanding") or {})
                             .get("deferred") or 0) for row in series),
                        default=0)
    ledger = record["ledger_census"]
    match = record["match_status_census"]["census"]
    retention = last.get("material_retention") or {}

    def growing(key):
        return (int(last.get(key) or 0) - int(first.get(key) or 0))

    return [
        {
            "mask": "丢证据（检测队列溢出）",
            "visible": bool(int(last.get("detection_dropped") or 0) > 0
                            and ledger["detection_drops"] > 0),
            "status_field": "status()['detection_dropped']",
            "ledger_field": ("events.payload.selection_ledger"
                             ".detection_drops + gaps[kind=detection_dropped]"),
            "measured": {
                "status_detection_dropped_delta": growing(
                    "detection_dropped"),
                "status_detection_dropped_final": int(
                    last.get("detection_dropped") or 0),
                "ledger_detection_drops_total": ledger["detection_drops"],
                "events_with_gap_detection_dropped": ledger["gap_kinds"].get(
                    "detection_dropped", 0),
                # 差值是"还没被任何事件认领"的丢弃。它只存在运行时内部的
                # 相机暂存表里，status() 没有任何字段能读到 —— 这是本线
                # 实测到的**可见性缺口**，不是算错。
                "unclaimed_detection_drops_at_end": int(
                    last.get("unclaimed_detection_drops") or 0),
                "status_minus_ledger": (
                    int(last.get("detection_dropped") or 0)
                    - ledger["detection_drops"]),
                "gap_note": ("未认领的丢弃在进程级计数里可见，但在事件账目里"
                             "没有归属；事件关闭后这批丢弃不会补记"),
            },
        },
        {
            "mask": "错配（源帧与该帧观察对不上）",
            "visible": bool(match.get("unmatched")
                            or match.get("carried_forward")
                            or int(last.get("unassociated_observations")
                                   or 0) > 0),
            "status_field": "status()['unassociated_observations']",
            "ledger_field": ("description_versions[].payload.source_frames[]"
                             ".match_status / .match_rule"),
            "measured": {
                "match_status_census": match,
                "status_unassociated_observations_final": int(
                    last.get("unassociated_observations") or 0),
            },
        },
        {
            "mask": "覆盖缺口（L3 失败未理解）",
            "visible": bool(
                (fault or {}).get("gap_seen_before_close")
                or any(str(kind).startswith("l3_") for kind in ledger["gap_kinds"])),
            "status_field": "status()['understanding']['failed'/'last_error']",
            "ledger_field": ("events.payload.selection_ledger.gaps[kind=l3_*]"
                             " + .complete == False"),
            "measured": {
                "source": ("fault_injection" if fault
                           else "longrun（本次运行未注入 L3 失败）"),
                "longrun_l3_gap_kinds": {
                    kind: count for kind, count
                    in ledger["gap_kinds"].items()
                    if str(kind).startswith("l3_")},
                "longrun_events_with_gaps": ledger["events_with_gaps"],
                "longrun_events_incomplete": ledger["events_incomplete"],
                "longrun_events_total": ledger["events"],
                "longrun_understanding_failed": (
                    last.get("understanding") or {}).get("failed"),
                "fault_gap_seen_before_close": (fault or {}).get(
                    "gap_seen_before_close"),
                "fault_gap_kinds": ((fault or {}).get("first_seen") or {}).get(
                    "gap_kinds"),
                "fault_event_state_at_read": ((fault or {}).get("first_seen")
                                              or {}).get("event_state_at_read"),
                "fault_complete": ((fault or {}).get("first_seen") or {}).get(
                    "complete"),
                "fault_events_with_l3_gap": (fault or {}).get(
                    "events_with_l3_gap_after_close"),
            },
        },
        {
            "mask": "积压（理解队列满 / 延后）",
            "visible": bool(peak_queued > 0 or peak_deferred > 0
                            or int((last.get("understanding") or {})
                                   .get("evicted") or 0) > 0),
            "status_field": ("status()['understanding']['queued'/'deferred'/"
                             "'evicted'/'merged']"),
            "ledger_field": ("events.payload.selection_ledger"
                             ".evicted_materials + gaps[kind="
                             "material_evicted_from_queue]"),
            "measured": {
                "peak_queued": peak_queued,
                "peak_deferred": peak_deferred,
                "evicted_final": int((last.get("understanding") or {})
                                     .get("evicted") or 0),
                "ledger_evicted_materials_total": ledger["evicted_materials"],
                "gap_material_evicted_from_queue": ledger["gap_kinds"].get(
                    "material_evicted_from_queue", 0),
            },
        },
        {
            "mask": "降级（材料保留未生效 / 理解不可用）",
            "visible": bool(retention.get("degraded")
                            or (last.get("understanding") or {})
                            .get("last_error")),
            "status_field": ("status()['material_retention']['degraded'/"
                             "'reason'] + status()['understanding']"
                             "['last_error']"),
            "ledger_field": ("events.payload.selection_ledger.gaps"
                             "[kind=material_retention_degraded]"),
            "measured": {
                "material_retention_enabled": retention.get("enabled"),
                "material_retention_degraded": retention.get("degraded"),
                "material_retention_reason": retention.get("reason"),
                "understanding_last_error": (last.get("understanding") or {})
                .get("last_error"),
            },
        },
    ]


def _visibility_gaps(record):
    """本线实测到的**可见性缺口**清单：哪些事实读不到，或只读得到一部分。

    只写本次运行真的观察到的情况；没观察到的条目不会出现在这里
    （不预设问题清单，也不替生产辩护）。
    """
    series = record["time_series"] or []
    last = series[-1] if series else {}
    ledger = record["ledger_census"]
    gaps = []

    status_drops = int(last.get("detection_dropped") or 0)
    unclaimed = int(last.get("unclaimed_detection_drops") or 0)
    if status_drops > ledger["detection_drops"]:
        gaps.append({
            "item": "检测丢弃的未认领部分",
            "missing": ("status() 没有任何字段暴露'尚未写进事件账目'的丢弃数；"
                        "只能读运行时内部 _detection_drops"),
            "measured": {
                "status_detection_dropped": status_drops,
                "ledger_detection_drops": ledger["detection_drops"],
                "unclaimed": unclaimed,
            },
            "impact": ("事件关闭后仍未认领的丢弃不会补记，事后按事件追责时"
                       "会少算这部分证据损失"),
        })

    # detection queue 深度不是 status 字段：只能读内部队列对象。
    gaps.append({
        "item": "检测队列实时深度",
        "missing": ("status() 不暴露逐相机检测队列深度（只暴露累计丢弃数）；"
                    "要看瞬时背压只能读 _detection_queues[*]['queue'].qsize()"),
        "measured": {"status_field_present": False},
        "impact": "过载的瞬时形状（队列多满、持续多久）在状态接口里不可见",
    })

    understanding = last.get("understanding") or {}
    if "merged" in understanding and understanding.get("merged") is None:
        gaps.append({
            "item": "同事件合并计数未初始化",
            "missing": ("status()['understanding']['merged'] 在从未发生过合并时"
                        "是 None 而不是 0，与 submitted/ok 等计数器的 0 语义不一致"),
            "measured": {"merged": understanding.get("merged")},
            "impact": ("下游若要区分'没有合并'与'字段缺失'，无法只凭该字段"
                       "判断；本线按 None 视为未发生，不改生产"),
        })

    return gaps


def test_overload_counters_grow_and_are_visible(tmp_path):
    """过载时丢证据/积压/降级计数必须真的增长，不能是恒为 0 的假健康。

    桩 provider（只 sleep），真实录像 + 真实检测器。断言只读生产 status()
    与生产入库账目。
    """
    record = run_longrun(tmp_path, duration_s=20.0, sample_s=2.5,
                         retention_cfg={"high_watermark": 0.5})
    last = record["time_series"][-1]
    ledger = record["ledger_census"]

    # 过载确实发生了：检测队列溢出被计数，且落进事件账目。
    assert last["detection_dropped"] > 0, "检测队列从未溢出，过载没有发生"
    assert ledger["detection_drops"] > 0, "丢弃只留在进程级，事件账目里看不到"
    assert ledger["gap_kinds"].get("detection_dropped", 0) > 0

    # 积压可见：队列/延后有非零峰值。
    matrix = {item["mask"]: item for item in record["visibility"]}
    backlog = matrix["积压（理解队列满 / 延后）"]
    assert backlog["visible"] is True
    assert (backlog["measured"]["peak_queued"] > 0
            or backlog["measured"]["peak_deferred"] > 0)

    # 降级可见：只给 high_watermark 时上限并未生效，必须如实报出来。
    # 同时确认 status() 确实带 material_retention 字段（上一轮新增），
    # 不是只出现在某条描述里。
    assert "material_retention" in record["final_status"]
    retention = last["material_retention"]
    assert isinstance(retention, dict)
    assert retention["enabled"] is False
    assert retention["degraded"] == "no_limit_configured"
    assert retention["reason"] == "no_limit_configured"
    assert matrix["降级（材料保留未生效 / 理解不可用）"]["visible"] is True

    # 事件真的被理解过（否则上面全是空转）。
    assert int((last["understanding"] or {}).get("submitted") or 0) > 0
    assert ledger["events"] > 0


def test_visibility_matrix_covers_all_five_masks(tmp_path):
    """五项掩码都要在矩阵里出现，每项都带证据字段名与实测值。"""
    record = run_longrun(tmp_path, duration_s=20.0, sample_s=2.5,
                         retention_cfg={"high_watermark": 0.5})
    matrix = record["visibility"]
    assert len(matrix) == 5
    for item in matrix:
        assert item["status_field"]
        assert item["ledger_field"]
        assert isinstance(item["measured"], dict) and item["measured"]
        assert isinstance(item["visible"], bool)
    assert record["evidence_class"] == "stub_provider_real_video"
    assert any("桩" in line for line in record["limitations"])
    # 缺口清单必须存在，且本次运行真的观察到"未认领丢弃"这一项。
    gaps = record["visibility_gaps"]
    assert isinstance(gaps, list) and gaps
    names = [item["item"] for item in gaps]
    assert "检测丢弃的未认领部分" in names
    unclaimed = [item for item in gaps
                 if item["item"] == "检测丢弃的未认领部分"]
    if unclaimed:
        measured = unclaimed[0]["measured"]
        assert measured["status_detection_dropped"] >= measured[
            "ledger_detection_drops"]


# ---------------------------------------------------------------------------
# 2) 故障注入：L3 超时必须在**发生当时**就进事件账目（close 之前读库）
# ---------------------------------------------------------------------------
def test_l3_timeout_gap_lands_before_event_closes(tmp_path):
    """provider 抛超时：事件还开着的时候，库里就应看到 l3_* gap + complete=False。

    这一项最关键的地方是"当时可见"：如果缺口只在 stop/close 时补写，
    运行中的人（工作台/巡检）看到的仍是一个看起来干净的开放事件。

    桩 provider（每次必抛 TimeoutError），真实录像 + 真实检测器。
    """
    _require_inputs()
    provider = StubProvider(delay=0.05, mode="timeout")
    runtime = _make_runtime(tmp_path, provider, cameras=1,
                            understand_max_queue=4)
    db = os.path.join(os.fspath(tmp_path), "events.db")
    seen_before_close = None
    observed_open = 0
    runtime.start()
    try:
        deadline = time.time() + 25.0
        while time.time() < deadline:
            time.sleep(0.4)
            with EventStore(db) as store:
                rows = store.conn.execute(
                    "SELECT event_id, state FROM events").fetchall()
            for row in rows:
                ledger = _event_payload(db, row["event_id"]).get(
                    "selection_ledger") or {}
                kinds = [str(gap.get("kind"))
                         for gap in ledger.get("gaps") or []]
                l3_gaps = [kind for kind in kinds if kind.startswith("l3_")]
                if not l3_gaps:
                    continue
                if row["state"] == "open":
                    observed_open += 1
                if seen_before_close is None:
                    seen_before_close = {
                        "event_id": row["event_id"],
                        "event_state_at_read": row["state"],
                        "gap_kinds": kinds,
                        "complete": ledger.get("complete"),
                        "read_at_s": round(
                            time.time() - (deadline - 25.0), 2),
                    }
            if seen_before_close is not None:
                break
    finally:
        runtime.stop()

    assert seen_before_close is not None, (
        "L3 全部超时，但事件账目里始终没有 l3_* 缺口")
    assert str(seen_before_close["event_state_at_read"]) == "open", (
        "缺口只在事件关闭后才出现：运行中读库看不到损失")
    assert observed_open > 0
    assert any(kind.startswith("l3_")
               for kind in seen_before_close["gap_kinds"])
    assert seen_before_close["complete"] is False

    # 失败痕迹也要落在 understanding_attempts（可追溯为什么没有描述）。
    with EventStore(db) as store:
        attempts = [dict(row) for row in store.conn.execute(
            "SELECT event_id, outcome, detail FROM understanding_attempts"
        ).fetchall()]
    failed = [item for item in attempts if item["outcome"] == "failed"]
    assert failed, "L3 失败没有留下理解尝试记录"
    assert "TimeoutError" in (failed[0]["detail"] or "")
    assert provider.calls > 0


# ---------------------------------------------------------------------------
# 3) 完整记录联跑（显式开关；产出 work/p66-longrun-record.json）
# ---------------------------------------------------------------------------
@pytest.mark.slow
def test_write_longrun_record():
    """跑 90 秒连续运行 + 故障注入，落盘记录。

    默认跳过：90 秒的连续运行不适合进常规回归。落盘目标走 record_target()：
    **只有同时显式开闸** SCAM_P70_ALLOW_RECORD_WRITE=1 才写受保护的
    work/p66-longrun-record.json，否则写临时目录（不重写已接受证据）。

        SCAM_P66_LONG=1 SCAM_P70_ALLOW_RECORD_WRITE=1 \
            python tests/test_p66_longrun_visibility.py
    """
    if os.environ.get("SCAM_P66_LONG") != "1":
        pytest.skip("需要 SCAM_P66_LONG=1 才跑 90 秒连续运行并落盘记录")
    target = record_target()
    record = build_record(target)
    assert os.path.isfile(target)
    assert record["run"]["wall_s"] >= 80.0
    assert record["ledger_census"]["detection_drops"] > 0
    assert record["fault_injection"]["gap_seen_before_close"] is True


def build_record(out_path=None):
    """完整联跑：长时连续运行 + 故障注入，合成一份记录写盘。

    out_path 默认走 record_target()：未开闸时落临时目录，不写受保护记录。
    """
    out_path = out_path or record_target()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        longrun = run_longrun(tmp, duration_s=90.0, sample_s=3.0,
                              retention_cfg={"high_watermark": 0.5})
    with tempfile.TemporaryDirectory() as tmp:
        fault = run_fault_injection(tmp)
    longrun["visibility"] = _visibility_matrix(longrun, fault)
    record = {
        "schema": "p66-longrun-record/1",
        "line": "longrun_visibility",
        "evidence_class": "stub_provider_real_video",
        "limitations": longrun["limitations"] + [
            "本记录不包含任何理解质量结论：provider 是桩。",
            "时长 90 秒为有界抽样，不声称跑满全年。",
        ],
        "inputs": longrun["inputs"],
        "run": longrun["run"],
        "time_series": longrun["time_series"],
        "ledger_census": longrun["ledger_census"],
        "match_status_census": longrun["match_status_census"],
        "final_status": longrun["final_status"],
        "final_status_keys": longrun["final_status_keys"],
        "visibility": longrun["visibility"],
        "visibility_gaps": longrun["visibility_gaps"],
        "fault_injection": fault,
        "output": out_path,
    }
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False, indent=2)
    return record


def run_fault_injection(tmp_path):
    """故障注入（L3 全超时），返回缺口"当时入库"的证据。"""
    _require_inputs()
    provider = StubProvider(delay=0.05, mode="timeout")
    runtime = _make_runtime(tmp_path, provider, cameras=1,
                            understand_max_queue=4)
    db = os.path.join(os.fspath(tmp_path), "events.db")
    started = time.time()
    first_seen = None
    open_readings = 0
    runtime.start()
    try:
        deadline = started + 20.0
        while time.time() < deadline:
            time.sleep(0.4)
            with EventStore(db) as store:
                rows = store.conn.execute(
                    "SELECT event_id, state FROM events").fetchall()
            for row in rows:
                ledger = _event_payload(db, row["event_id"]).get(
                    "selection_ledger") or {}
                kinds = [str(gap.get("kind"))
                         for gap in ledger.get("gaps") or []]
                if not any(kind.startswith("l3_") for kind in kinds):
                    continue
                if row["state"] == "open":
                    open_readings += 1
                if first_seen is None:
                    first_seen = {
                        "event_id": row["event_id"],
                        "event_state_at_read": row["state"],
                        "gap_kinds": kinds,
                        "complete": ledger.get("complete"),
                        "read_at_s": round(time.time() - started, 2),
                    }
            if first_seen is not None:
                break
    finally:
        runtime.stop()

    with EventStore(db) as store:
        rows = store.conn.execute("SELECT event_id FROM events").fetchall()
        attempts = [dict(row) for row in store.conn.execute(
            "SELECT event_id, outcome, detail FROM understanding_attempts"
        ).fetchall()]
    after_close = []
    for row in rows:
        ledger = _event_payload(db, row["event_id"]).get(
            "selection_ledger") or {}
        kinds = [str(gap.get("kind")) for gap in ledger.get("gaps") or []]
        if any(kind.startswith("l3_") for kind in kinds):
            after_close.append({"event_id": row["event_id"],
                                "gap_kinds": kinds,
                                "complete": ledger.get("complete")})
    failed = [item for item in attempts if item["outcome"] == "failed"]
    return {
        "injection": "provider.understand_frames -> TimeoutError",
        "stub_provider_calls": provider.calls,
        "gap_seen_before_close": (
            first_seen is not None
            and str(first_seen.get("event_state_at_read")) == "open"),
        "first_seen": first_seen,
        "open_readings_with_gap": open_readings,
        "events_with_l3_gap_after_close": len(after_close),
        "events_total": len(rows),
        "understanding_attempts_failed": len(failed),
        "attempt_sample": failed[:3],
        "evidence_fields": {
            "gap": "events.payload.selection_ledger.gaps[kind=l3_*]",
            "complete": "events.payload.selection_ledger.complete",
            "attempt": "understanding_attempts.outcome/detail",
        },
    }


def main():
    _require_inputs()
    record = build_record()
    matrix = record["visibility"]
    print("[p66] record        =", record["output"])
    print("[p66] wall_s        =", record["run"]["wall_s"])
    print("[p66] events        =", record["ledger_census"]["events"])
    print("[p66] det_dropped   =",
          record["time_series"][-1]["detection_dropped"])
    print("[p66] match census  =", record["match_status_census"]["census"])
    print("[p66] gap_seen_before_close =",
          record["fault_injection"]["gap_seen_before_close"])
    for item in matrix:
        print("[p66] %-28s visible=%-5s %s" % (
            item["mask"], item["visible"], item["status_field"]))
    return 0


# ---------------------------------------------------------------------------
# 第 70 轮 · 落盘守卫：默认参数不许写受保护记录
# ---------------------------------------------------------------------------
#: work 下受保护的 p66/p67/p68 记录（只读核对清单）。
PROTECTED_WORK_RECORDS = (
    "work/p66-longrun-record.json",
    "work/p67-gain-record.json",
    "work/p68-quality-record.json",
    "work/p68-quality-verify.json",
)


def _file_fingerprint(path):
    """文件的 (sha256, mtime_ns)；文件不存在时返回 None。只读。"""
    import hashlib
    if not os.path.isfile(path):
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        digest.update(handle.read())
    return digest.hexdigest(), os.stat(path).st_mtime_ns


def test_record_target_defaults_away_from_protected_record(monkeypatch):
    """守卫自检：不开闸时目标不是受保护记录，开闸时才回到它。"""
    import tempfile
    monkeypatch.delenv(ALLOW_RECORD_WRITE_ENV, raising=False)
    target = os.path.abspath(record_target())
    assert target != os.path.abspath(OUTPUT), (
        "未开闸时仍把落盘目标指向受保护记录：%r" % (target,))
    assert not target.startswith(
        os.path.abspath("work") + os.sep), "未开闸时落盘目标落在 work/ 下"
    assert os.path.isdir(os.path.dirname(target)), "临时目录必须真实存在"

    monkeypatch.setenv(ALLOW_RECORD_WRITE_ENV, "1")
    assert os.path.abspath(record_target()) == os.path.abspath(OUTPUT)


def test_fingerprint_detects_a_rewrite(tmp_path):
    """口径自检：指纹真的能发现"被重写"，前后比对才不是空转。"""
    probe = tmp_path / "probe.json"
    probe.write_text("{}\n", encoding="utf-8")
    before = _file_fingerprint(str(probe))
    assert before is not None
    mtime_s = os.stat(str(probe)).st_mtime
    probe.write_text('{"changed": true}\n', encoding="utf-8")
    after = _file_fingerprint(str(probe))
    assert after[0] != before[0], "内容变了，sha256 必须变"
    os.utime(str(probe), (mtime_s + 10.0, mtime_s + 10.0))
    bumped = _file_fingerprint(str(probe))
    assert bumped[1] != after[1], "mtime 变了，指纹必须变"


def test_default_run_does_not_rewrite_protected_records(monkeypatch):
    """默认参数下跑本模块，受保护的 p66/p67/p68 记录一个字节都不许变。"""
    import tempfile
    monkeypatch.delenv(ALLOW_RECORD_WRITE_ENV, raising=False)
    before = {name: _file_fingerprint(os.path.join(os.getcwd(), name))
              for name in PROTECTED_WORK_RECORDS}
    assert before["work/p66-longrun-record.json"] is not None, (
        "受保护记录不存在，本用例需要它作为对照物")

    # 走 prepare → 写盘这一段（不跑 90 秒联跑）：目标解析 + 落盘调用。
    target = record_target()
    with open(target, "w", encoding="utf-8") as handle:
        json.dump({"schema": "p66-longrun-record/1"}, handle)
    assert os.path.isfile(target)

    after = {name: _file_fingerprint(os.path.join(os.getcwd(), name))
             for name in PROTECTED_WORK_RECORDS}
    changed = {name: (before[name], after[name])
               for name in PROTECTED_WORK_RECORDS
               if before[name] != after[name]}
    assert not changed, "默认跑本模块改写了受保护记录：%r" % (changed,)


if __name__ == "__main__":
    raise SystemExit(main())
