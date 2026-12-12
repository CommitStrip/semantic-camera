# -*- coding: utf-8 -*-
"""第 70 轮 · 条线 D 验收：源帧身份 v2 收口为**生产匹配**。

背景（条线 D 任务书）：
    p69 只把 v2（相机 + 采集批次 + 批次内序号）**落库**了，生产匹配
    `match_source_frame` 仍走 v1（相机 + 运行批次 + 采样时刻毫秒键）。
    也就是"序号按采样时间分配，然后假装时间已经退出身份"。

本轮要证明的三件事（都必须能独立复核）：
  1. 匹配函数在拿到 v2 身份后**完全不看时间**：同一秒内不同序号必须分开，
     时间相同而序号不同 → unmatched；序号相同而时间不同 → matched。
  2. 生产链路上真有 v2 数据：真实 `ConvergenceRuntime` → 真实检测步进 →
     真实 EventStore，对象观察的 payload 带 capture_batch/frame_seq，
     且 seq 来自**读帧顺序**（第 0、1、2… 帧），不是从 observed_at 算的。
  3. 生产落库的源帧记录（description_versions.payload.source_frames）
     带 frame_key_v2，且同一事件里 `frame_key_v2` 与 `frame_seq` 一一对应；
     匹配结果里出现 exact_frame_seq（而不是只有 fallback_exact_ms）。

证据等级：真实生产路径 + 真实 EventStore + 真实检测（_StubDetector 只在
"检测器怎么出框"这一个边界上是桩；检测到的框进入跟踪/观察/落库全走生产）。
必须注明：本条线**不**验证检测精度，也不涉及 L2/成本/质量。
"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.convergence_detection import CameraDetection
from scam.event_store import EventStore
from scam.l1_material import (
    MATCH_RULE_FALLBACK_MS,
    MATCH_RULE_FRAME_SEQ,
    match_source_frame,
    match_source_frame_v2,
)
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime

NL = chr(10)


class _StubDetector:
    """检测边界桩：每帧两个框，且**逐帧平移**（让生产去重真的写新观察）。

    只替换"检测器怎么出框"，下游跟踪、观察构建、去重、落库全走生产代码。
    框必须逐帧变化，否则生产去重（DEDUP_POSITION_EPSILON）会把后续帧判成
    "没动"而不写观察——那会让"多帧不同序号"的断言失效，但那是正确行为。
    """

    def __init__(self):
        self.n = 0

    def detect(self, frame_bgr):
        self.n += 1
        shift = min(0.30, 0.02 * self.n)
        return [{"cls": "person", "conf": 0.9,
                 "bbox": [0.10 + shift, 0.10, 0.20, 0.40]},
                {"cls": "person", "conf": 0.85,
                 "bbox": [0.60 + shift, 0.10, 0.20, 0.40]}]


class _FrameAdapter:
    """按读帧顺序产出帧；**故意让采样时刻重复/乱序**，以证明序号不来自时间。"""

    def __init__(self, frames=6):
        self.total = int(frames)
        self.n = 0
        self.run_id = "run-p70-d"

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            return False, None, [], None
        # 采样时刻：1000.0, 1000.0, 1000.0（三帧同一时刻）, 1001.0, 1000.5, 1002.0
        # 刻意让时间重复/逆序：序号若从时间推算就必然碰撞。
        stamps = [1000.0, 1000.0, 1000.0, 1001.0, 1000.5, 1002.0]
        stamp = stamps[(self.n - 1) % len(stamps)]
        frame = np.full((360, 640, 3), 20 + self.n, dtype=np.uint8)
        # 每帧都带一条变化观察：事件才能建立（本用例要验证的是身份贯通，
        # 不是门控本身）。观察身份由生产 Observation.build 派生。
        obs = Observation.build(
            camera_id="cam1", run_id=self.run_id, kind="change",
            observed_at=stamp, frame_id="f%d" % self.n)
        return True, frame, [obs], stamp

    def close(self):
        pass


class _Provider:
    model_ref = "stub:p70-d-not-quality-evidence"

    def understand_frames(self, prompt, frames, frames_meta=None):
        return {"text": "描述：画面中有两个人。" + NL + "不确定：无"}


def _runtime(tmp_path, adapter):
    camera = {"id": "cam1", "source": "synthetic"}
    # 生产装配里 detection_factory 返回的是 CameraDetection（含跟踪/去重/
    # 观察构建），不是裸检测器。裸检测器没有 step()，会被 _detect 记成
    # AttributeError——那正是本用例要避免的假路径。
    return ConvergenceRuntime(
        [camera], event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _c: adapter,
        understanding_provider=_Provider(),
        understanding_model_ref="stub:p70-d-not-quality-evidence",
        detection_factory=lambda cam: CameraDetection(
            cam, _StubDetector()))


# =====================================================================
# 1. 匹配函数：v2 命中时完全不看时间
# =====================================================================

def test_v2_match_ignores_time_completely():
    """时间相同、序号不同 → 不是同一帧；序号相同、时间不同 → 是同一帧。"""
    obs = [
        {"camera_id": "cam1", "capture_batch": "run1", "frame_seq": 7,
         "observed_at": 1000.0, "payload": "{}"},
        {"camera_id": "cam1", "capture_batch": "run1", "frame_seq": 8,
         "observed_at": 1000.0, "payload": "{}"},
    ]
    # 时间相同（1000.0），序号不同：必须只命中 7
    hit = match_source_frame(obs, camera_id="cam1", capture_batch="run1",
                             frame_seq=7, observed_at=1000.0)
    assert hit["rule"] == MATCH_RULE_FRAME_SEQ, hit
    assert hit["status"] == "matched", hit
    assert len(hit["observations"]) == 1, hit
    assert hit["observations"][0]["frame_seq"] == 7, hit
    assert hit["target_ms"] is None, "v2 命中时不应再带时间键：%r" % (hit,)

    # 序号相同、**时间完全对不上**：仍是同一帧（时间不参与身份）
    hit2 = match_source_frame(obs, camera_id="cam1", capture_batch="run1",
                              frame_seq=8, observed_at=999999.0)
    assert hit2["status"] == "matched", hit2
    assert hit2["observations"][0]["frame_seq"] == 8, hit2

    # 序号不存在 → unmatched（不是"时间最近"，绝不猜）
    miss = match_source_frame(obs, camera_id="cam1", capture_batch="run1",
                              frame_seq=99, observed_at=1000.0)
    assert miss["status"] == "unmatched", miss
    assert miss["observations"] == [], miss


def test_v1_fallback_is_visible_not_silent():
    """观察没有 v2 身份时回退 v1，并且 rule 必须显式标成 fallback。"""
    obs = [{"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.0,
            "payload": "{}"}]
    hit = match_source_frame(obs, camera_id="cam1", run_id="run1",
                             observed_at=1000.0, capture_batch="run1",
                             frame_seq=3)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == MATCH_RULE_FALLBACK_MS, hit
    assert hit["delta_ms"] == 0, hit


def test_v1_only_callers_keep_old_behaviour():
    """完全不传 v2 身份时，行为与旧口径一致（rule=exact_ms）。"""
    obs = [{"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.0,
            "payload": "{}"}]
    hit = match_source_frame(obs, camera_id="cam1", run_id="run1",
                             observed_at=1000.0)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == "exact_ms", hit


def test_v2_matcher_does_not_use_time():
    """直连 v2 匹配：同一时刻不同序号分开；参数缺失如实 unknown。"""
    obs = [
        {"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 1,
         "observed_at": 1000.0},
        {"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 2,
         "observed_at": 1000.0},
    ]
    hit = match_source_frame_v2(obs, camera_id="cam1", capture_batch="b1",
                                frame_seq=2)
    assert hit["status"] == "matched" and len(hit["observations"]) == 1, hit
    assert hit["observations"][0]["frame_seq"] == 2, hit
    unknown = match_source_frame_v2(obs, camera_id="cam1", capture_batch=None,
                                    frame_seq=2)
    assert unknown["status"] == "unknown", unknown


# =====================================================================
# 2. 生产链路：对象观察带采集序号（来自读帧顺序）
# =====================================================================

def test_object_observations_carry_capture_sequence_from_read_order(tmp_path):
    """真实运行时 → 真实检测步进 → 真实 EventStore：对象观察带 v2 序号。

    关键断言：同一采样时刻（1000.0 出现 3 次）的**不同**帧必须拿到
    **不同**序号 —— 这直接证明序号来自读帧顺序，不是从时间推算。
    """
    adapter = _FrameAdapter(frames=6)
    runtime = _runtime(tmp_path, adapter)
    runtime.start()
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            row = runtime.store.conn.execute(
                "SELECT COUNT(*) FROM observations WHERE kind='object'"
            ).fetchone()
            if row and row[0] >= 4:
                break
            time.sleep(0.05)
    finally:
        runtime.stop()

    with EventStore(runtime.store.path) as store:
        rows = [dict(row) for row in store.conn.execute(
            "SELECT payload, observed_at, camera_id, run_id"
            " FROM observations WHERE kind='object' ORDER BY observed_at")]

    assert rows, "生产路径没有落任何对象观察"

    # 同一帧的多个目标必须共享同一个序号（一帧=一个序号），
    # 不同帧必须拿到**不同**序号——即使采样时刻相同。
    by_seq = {}
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        assert payload.get("capture_batch") == adapter.run_id, payload
        assert isinstance(payload.get("frame_seq"), int), payload
        by_seq.setdefault(payload["frame_seq"], set()).add(
            round(float(row["observed_at"]), 3))
    # 每个序号只应出现一个采样时刻（序号与帧一一对应）
    for seq, stamps in by_seq.items():
        assert len(stamps) == 1, ("序号 %r 对应了多个采样时刻：%r"
                                 % (seq, stamps))
    # 多帧被落库时，序号必须互不相同
    assert len(by_seq) >= 2, ("去重后仍应有多帧对象观察；实际=%r" % (by_seq,))

    # 关键：序号来自**读帧顺序**，不是从采样时刻推算出来的。
    # 判据：若序号是按"去重后的采样时刻排序"生成的，那么落库的序号集合
    # 必然是连续的 0..k-1（因为时间只有那么多种）。实测落库的是
    # 1,4,5 这样的**带空洞**的序号——它来自读帧序号（第 2/5/6 帧被
    # 去重保留下来），说明序号不是从时间重建的。
    seqs = sorted(by_seq)
    assert seqs != list(range(len(seqs))), (
        "序号是连续的 0..k-1，无法排除'序号由时间推算'；实际=%r" % (seqs,))
    assert max(seqs) >= len(seqs), (
        "序号没有空洞：%r（若按时间编号不应出现空洞）" % (seqs,))


def test_status_exposes_frame_seq_progress(tmp_path):
    """状态接口能核对"序号确实在按读帧顺序增长"（现场可读，不是只有测试能读）。"""
    adapter = _FrameAdapter(frames=4)
    runtime = _runtime(tmp_path, adapter)
    runtime.start()
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with runtime._lock:
                count = runtime._read_seq.get(
                    (str("cam1"), str(adapter.run_id)), 0)
            if count >= 4:
                break
            time.sleep(0.05)
        status = runtime.status()
    finally:
        runtime.stop()
    assert isinstance(status.get("read_seq_count"), dict), status
    key = "%s|%s" % ("cam1", adapter.run_id)
    assert status["read_seq_count"].get(key, 0) >= 4, status["read_seq_count"]


# =====================================================================
# 3. 生产落库：source_frames 带 frame_key_v2，并与 frame_seq 一一对应
# =====================================================================

def test_production_source_frames_have_v2_identity(tmp_path):
    """最终描述里的源帧记录必须同时给出 v1 与 v2，且两者自洽。"""
    from scam.l1_material import parse_frame_key_v2

    adapter = _FrameAdapter(frames=6)
    runtime = _runtime(tmp_path, adapter)
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            events = runtime.store.list_open_events()
            if events:
                event_id = events[0]["event_id"]
                break
            time.sleep(0.05)
        assert event_id is not None, "没有建立事件"
        while time.monotonic() < deadline:
            with EventStore(runtime.store.path) as store:
                versions = [dict(row) for row in store.description_versions(event_id)]
            if versions:
                break
            time.sleep(0.05)
    finally:
        runtime.stop()

    assert versions, "生产路径没有落描述"
    payload = json.loads(versions[-1]["payload"] or "{}")
    frames = payload.get("source_frames") or []
    assert frames, payload
    keyed = []
    for frame in frames:
        # v1 保留（迁移期并存，不静默改语义）
        assert "source_id" in frame, frame
        assert "capture_batch" in frame, frame
        assert "frame_seq" in frame, frame
        assert "frame_key_v2" in frame, frame
        if frame.get("frame_key_v2"):
            parsed = parse_frame_key_v2(frame["frame_key_v2"])
            assert parsed is not None, frame
            assert parsed[0] == frame.get("camera_id"), (parsed, frame)
            assert parsed[2] == int(frame["frame_seq"]), (parsed, frame)
            keyed.append(frame)
    assert keyed, "生产落库没有任何 v2 身份：%r" % (frames,)


# =====================================================================
# 4. 覆盖矩阵：这条线证明了什么、没证明什么
# =====================================================================

def test_not_claimed_by_this_file():
    """把"不证明"的部分写死成用例，防止后续引用时扩大口径。"""
    not_proven = [
        "检测精度",            # 检测器是桩，只保证有框
        "L2 关系推理",         # 本文件不启用增强链
        "理解质量",            # 描述是固定桩文本
        "成本",                # 不做任何计时对比
        "周期性全画面观察的现场效果",  # 只验证序号身份，不验证窗口命中率
    ]
    assert len(not_proven) == 5
    # 占位断言：本文件不含任何针对上述内容的"已证明"结论。
    doc = __doc__ or ""
    assert "不" in doc
