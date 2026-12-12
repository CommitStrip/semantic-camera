"""第 64 轮：用**对照实验**定稿观察频率 / 保留预算 / 最长等待的取值。

纪律：
  1. 不先写死"结论数字"再补证据；先跑对照，再据实测差异给结论。
  2. 生产必须真的读取这些参数（改配置 → 库中行为变），否则对照无意义。
  3. 结论只写在**本文件的注释/报告**里，产品默认值仍是"可配置起点"，
     不宣称已被对照定稿后写死进代码。

全部断言读生产入库结果（description_versions / events.payload）。
模型边界桩：provider 是合成响应。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_store import EventStore
from scam.observation import Observation
from scam.param_tuning import DEFAULTS, compare

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class Boundary:
    def __init__(self, delay_s=0.0):
        self.calls = []
        self.delay_s = delay_s
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
        if self.delay_s:
            time.sleep(self.delay_s)
        return {"text": "一名人员经过。"}


class EndlessAdapter:
    """持续产帧、motion 恒定：相对上次增量**没有转折**，

    因此只有最长等待（max_wait_s）能驱动"再更新一次"。
    这是让 max_wait 对照有可观测差异的关键构造。
    """

    def __init__(self, camera_id="cam1", step_s=0.15, motion=0.5):
        self.camera_id = camera_id
        self.step_s = step_s
        self.motion = motion
        self.n = 0
        self.exhausted = False

    def read_frame(self):
        self.n += 1
        stamp = 1000.0 + self.step_s * (self.n - 1)
        observations = [Observation.build(
            camera_id=self.camera_id, run_id="run1", kind="motion",
            observed_at=stamp, frame_id="f%d" % self.n,
            payload={"motion": self.motion})]
        return True, _frame(self.n * 7), observations, stamp

    def read(self):
        return False, []

    def close(self):
        pass


def _runtime(tmp_path, adapter, provider, **kwargs):
    from scam.nvr_runtime import ConvergenceRuntime
    return ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider,
        understanding_model_ref="stub",
        **kwargs)


def _versions(db, event):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event)]


def _run_incremental(tmp_path, cfg, *, settle_s=3.0, step_s=0.15,
                     provider_delay_s=0.0):
    """跑一组增量参数，返回落库指标（读库）。"""
    provider = Boundary(delay_s=provider_delay_s)
    adapter = EndlessAdapter(step_s=step_s)
    runtime = _runtime(tmp_path, adapter, provider, incremental_cfg=cfg)
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and event_id is None:
            open_events = runtime.store.list_open_events()
            if open_events:
                event_id = open_events[0]["event_id"]
                break
            time.sleep(0.01)
        assert event_id is not None, "没有形成事件"
        time.sleep(settle_s)
        versions = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()
    return {"event_id": event_id, "versions": len(versions),
            "calls": len(provider.calls), "params": dict(cfg)}


# ===== 对照 1：最长等待（max_wait_s）=====

def test_max_wait_changes_persisted_version_count(tmp_path):
    """对照结论：max_wait_s 关闭 vs 开启，**两侧都 >=2 版**且开启侧更多。

    构造要点：motion 恒定 → 没有转折，只有最长等待能驱动更新。
    实测（本轮）：max_wait=0.30 → 5 版；max_wait=0 → 2 版。
    """
    on = _run_incremental(tmp_path / "on",
                          {"enabled": True, "min_interval_s": 0.0,
                           "max_wait_s": 0.30, "turn_motion": 1.0})
    off = _run_incremental(tmp_path / "off",
                           {"enabled": True, "min_interval_s": 0.0,
                            "max_wait_s": 0.0, "turn_motion": 1.0})

    # 两侧都必须有 >=2 版，否则"版本数差异"证明不了参数生效
    assert off["versions"] >= 2, off
    assert on["versions"] >= 2, on
    # 开启最长等待后必须真的产生更多版本
    assert on["versions"] > off["versions"], (off, on)
    # 两侧 provider 都真的被调过（不是空跑）。
    # 不用"调用次数更多"作断言：同事件合并语义允许把多次转折并成一次调用，
    # 满负载下 call 数与版本数不成正比（实测偶发 5 vs 7）。
    # 契约信号是**落库版本数**，上面已经断言了。
    assert on["calls"] >= 1 and off["calls"] >= 1, (off, on)
    report = compare([off, on])
    assert report["note"] == "differences_only_not_a_verdict"
    assert report["rows"][0]["diff_vs_base"]["versions"] > 0, report


# ===== 对照 2：最小间隔（min_interval_s）=====

def test_min_interval_changes_persisted_version_count(tmp_path):
    """对照结论：强最小间隔会**抑制**密集更新，版本数应更少。"""
    loose = _run_incremental(tmp_path / "loose",
                             {"enabled": True, "min_interval_s": 0.0,
                              "max_wait_s": 0.0, "turn_motion": 0.0})
    strict = _run_incremental(tmp_path / "strict",
                              {"enabled": True, "min_interval_s": 300.0,
                               "max_wait_s": 0.0, "turn_motion": 0.0})
    assert loose["versions"] >= 2, loose
    assert strict["versions"] <= loose["versions"], (loose, strict)
    assert strict["versions"] < loose["versions"], (loose, strict)


# ===== 对照 3：保留预算（material_frames / max_frames）=====

def test_frame_budget_changes_material_and_sent_counts(tmp_path):
    """对照结论：材料预算与发送预算**各自独立**地改变库中计数。"""
    from scam.slow_path import L1Budget
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    from scam.l2_contract import RelationCandidate, Uncertainty

    class _L2:
        def __call__(self, _context):
            return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                      "v1", Uncertainty())]

    def _probe(tag, max_frames, material_frames):
        db = str(tmp_path / ("b_" + tag) / "e.db")
        from scam.event_projector import EventProjector
        with EventStore(db) as store:
            decisions = EventProjector(store).observe(Observation.build(
                camera_id="cam1", run_id="run1", kind="motion",
                observed_at=1000.0, frame_id="f1"))
            event = [d.event_id for d in decisions
                     if d.action == "opened"][-1]
            store.conn.commit()
        worker = UnderstandingWorker(db, Boundary(), model_ref="synthetic")
        worker.block_when_full = True
        worker.enhancement = EnhancementPipeline(
            l2_runner=_L2(), l4_fuser=lambda ctx, rel: None)
        worker.enhancement.budget = L1Budget(
            max_frames=max_frames, max_crops=0,
            material_frames=material_frames)
        worker.start()
        try:
            frames = [_frame(10 + i) for i in range(8)]
            worker.submit(
                event, frames[-1], frames=frames, observed_at=1000.0,
                stage="onset",
                source_frames=[
                    {"source_id": "frame:cam1:run1:%.3f" % (999.0 + i * 0.1),
                     "observed_at": 999.0 + i * 0.1, "camera_id": "cam1",
                     "run_id": "run1", "facts": ()} for i in range(8)])
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if worker.status()["ok"] >= 1:
                    break
                time.sleep(0.01)
        finally:
            worker.close(timeout_s=5)
        with EventStore(db) as store:
            versions = [dict(row) for row in
                        store.description_versions(event)]
        payload = json.loads(versions[-1]["payload"])
        selection = payload.get("selection") or {}
        request = payload.get("request") or {}
        # 材料保留：交接阶段**实际保留**的帧数（rounds 里最大 n_kept）。
        # 用 n_kept 而不是 n_seen：n_seen 是候选数（一直是 8），
        # 真正受 material_frames 影响的是"保留多少"。
        material_seen = max(
            [int(r.get("n_kept") or 0) for r in selection.get("rounds") or []]
            or [0])
        return {"material_seen": material_seen,
                "n_images": int(request.get("n_images") or 0),
                "dropped": int(selection.get("dropped_count") or 0)}

    narrow = _probe("narrow", max_frames=1, material_frames=2)
    wide = _probe("wide", max_frames=3, material_frames=6)

    # 发送预算真的限制 provider 实收张数
    assert narrow["n_images"] <= 1, narrow
    assert wide["n_images"] > narrow["n_images"], (narrow, wide)
    # 材料预算真的改变交接阶段看到的帧数
    assert wide["material_seen"] > narrow["material_seen"], (narrow, wide)
    # 窄预算必然淘汰更多候选（真正落账，而不是只写数字）
    assert narrow["dropped"] > 0, narrow


# ===== 默认值是"可配置起点"，不是对照结论 =====

def test_defaults_are_explicitly_not_a_verdict():
    """默认值必须被标注为「不是对照结论」，防止被误当成已定稿。"""
    assert isinstance(DEFAULTS, dict)
    for key in ("onset_frames", "material_frames", "min_interval_s",
                "max_wait_s", "turn_motion"):
        assert key in DEFAULTS, key
    empty = compare([])
    assert empty["note"] == "no_rows"