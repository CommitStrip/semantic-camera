"""第 66 轮：静默降级扫描矩阵（读库 + 读生产状态）。

任务要求：若本轮要扫静默降级，必须覆盖**习惯化命中**那条路径——
它会跳过把 `material_retention_degraded` 写入事件账目。（已在
`tests/test_p66_habituation_visibility.py` 单独验过并把修复锁死。）

本文件做的是**更宽的扫描**：把"降级/覆盖受损"的每一类入口逐条走一遍，
断言它在**事件作用域或生产状态**里可见，而不是只留一个进程级计数。

两类证据严格分开：
  - 事件级：events.payload.selection_ledger（该事件自己的损失）；
  - 进程级：understanding.status() / runtime.status()（跨事件累计）。
任务书要求"不能静默当成正常"，所以每一行都必须至少落在一处**可读**位置。

模型边界桩：provider 是合成响应/受控异常，不涉及真实理解质量。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_store import EventStore
from scam.event_projector import EventProjector
from scam.observation import Observation

FRAME_W, FRAME_H = 640, 360


def _frame(seed=13, w=FRAME_W, h=FRAME_H):
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class _BoundaryProvider:
    """模型边界桩：正常返回固定文本，或按需要抛异常。"""

    def __init__(self, text="一名人员经过。", exc=None):
        self.calls = 0
        self.text = text
        self.exc = exc
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
        if self.exc is not None:
            raise self.exc
        return {"text": self.text}


def _seed_event(db, camera="cam1", run="run1", at=1000.0):
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=at, frame_id="f1"))
        event = [d.event_id for d in decisions
                 if d.action == "opened"][-1]
        store.conn.commit()
    return event


def _worker(db, provider, **attrs):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    for key, value in attrs.items():
        setattr(worker, key, value)
    return worker


def _submit(worker, event, *, at=1000.0, frames=None):
    frames = frames or [_frame()]
    return worker.submit(
        event, frames[-1], frames=frames, observed_at=at, stage="onset",
        source_frames=[{"source_id": "frame:cam1:run1:%.3f" % (at + i * 0.1,),
                        "observed_at": at + i * 0.1, "camera_id": "cam1",
                        "run_id": "run1", "facts": ()}
                       for i in range(len(frames))])


def _wait(predicate, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _event_ledger(db, event):
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    if row is None:
        return None
    return json.loads(row["payload"] or "{}").get("selection_ledger")


def _kinds(ledger):
    return [g.get("kind") for g in (ledger or {}).get("gaps") or []]


# ===== 扫描 1：模型不可用 → 进程级可见 + 事件级失败记录 =====

def test_provider_unavailable_is_visible(tmp_path):
    """未配置模型：status.dropped/last_error 可见，事件留失败记录，不伪造描述。"""
    db = tmp_path / "noprov.db"
    event = _seed_event(db)
    worker = _worker(db, None)
    worker.start()
    try:
        submitted = _submit(worker, event)
        assert submitted is False, "没有 provider 时不应接受提交"
        assert _wait(lambda: worker.status()["dropped"] >= 1), worker.status()
        assert worker.status()["last_error"] == "provider_unavailable", \
            worker.status()
    finally:
        worker.close(timeout_s=5)
    # 不伪造描述
    with EventStore(str(db)) as store:
        assert store.description_versions(event) == []
        attempts = [dict(row) for row in store.conn.execute(
            "select outcome, detail from understanding_attempts")]
    outcomes = [row["outcome"] for row in attempts]
    assert "provider_unavailable" in outcomes, outcomes


# ===== 扫描 2：过小帧被拒 → 事件级失败记录 + 进程级计数 =====

def test_tiny_frame_rejection_is_visible(tmp_path):
    """低分辨率帧被拒：不产生描述，但 attempt 里写明原因与阈值。"""
    db = tmp_path / "tiny.db"
    event = _seed_event(db)
    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        tiny = _frame(w=64, h=36)
        submitted = worker.submit(
            event, tiny, frames=[tiny], observed_at=1000.0, stage="onset",
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0, "camera_id": "cam1",
                            "run_id": "run1", "facts": ()}])
        assert submitted is False, "过小帧不应被接受"
        assert _wait(lambda: worker.status()["dropped"] >= 1), worker.status()
        assert worker.status()["last_error"] == "frame_too_small", \
            worker.status()
    finally:
        worker.close(timeout_s=5)
    assert provider.calls == 0, "过小帧不该进模型"
    with EventStore(str(db)) as store:
        attempts = [dict(row) for row in store.conn.execute(
            "select outcome, detail from understanding_attempts")]
    assert any(row["outcome"] == "dropped" for row in attempts), attempts
    detail = " ".join(str(row.get("detail")) for row in attempts)
    assert "64" in detail and "36" in detail, detail


# ===== 扫描 3：L3 失败 → 事件级 gap（发生当时） =====

def test_l3_failure_leaves_gap_at_the_time(tmp_path):
    """模型抛错：事件账目在 close 之前就有 l3_* gap，complete=False。"""
    db = tmp_path / "l3fail.db"
    event = _seed_event(db)
    provider = _BoundaryProvider(exc=TimeoutError("l3_timeout"))
    worker = _worker(db, provider)
    worker.start()
    try:
        assert _submit(worker, event) is True
        assert _wait(lambda: worker.status()["failed"] >= 1), worker.status()
        assert _wait(lambda: _event_ledger(db, event) is not None), \
            "账目未落地"
    finally:
        worker.close(timeout_s=5)
    ledger = _event_ledger(db, event)
    kinds = _kinds(ledger)
    assert any(k.startswith("l3_") for k in kinds), kinds
    assert ledger["complete"] is False, ledger
    with EventStore(str(db)) as store:
        assert store.description_versions(event) == [], "失败不得伪造描述"


# ===== 扫描 4：习惯化命中 → 仍写保留降级 gap（本轮修复的漏洞） =====

def test_habituation_hit_does_not_swallow_retention_gap(tmp_path):
    """习惯化命中会跳过模型调用，但**不能**跳过降级记录。"""
    db = tmp_path / "hab.db"
    event = _seed_event(db)
    provider = _BoundaryProvider(exc=AssertionError("不该调模型"))
    worker = _worker(db, provider)
    worker.retention_degraded = "no_limit_configured"
    worker.retention_degraded_gap = "no_limit_configured"
    worker._habituation_hit = (
        lambda event, frames, facts: "一名人员经过（人工确认过）")
    worker.start()
    try:
        assert _submit(worker, event) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
        assert _wait(lambda: _event_ledger(db, event) is not None)
    finally:
        worker.close(timeout_s=5)
    assert provider.calls == 0, "习惯化命中不该调模型"
    kinds = _kinds(_event_ledger(db, event))
    assert "material_retention_degraded" in kinds, (
        "习惯化命中吞掉了保留降级（静默降级）：%r" % (kinds,))


# ===== 扫描 5：L3 重选无归属 → 进程级计数可见（不静默错记） =====

def test_reselect_without_attribution_is_counted_not_misattributed(tmp_path):
    """没有明确事件归属时的重选损失：如实计数，不记到别的事件上。"""
    db = tmp_path / "reselect.db"
    worker = _worker(db, _BoundaryProvider())
    worker.start()
    try:
        before = worker.status().get("reselect_unattributed", 0)
        # 无 _l3_event_ledger 时调用重选记账：必须计数而不是抛错或错记。
        # report 必须带 n_seen 与 dropped（否则函数提前 return，什么都不测）。
        report = {"n_seen": 3, "n_kept": 1,
                  "dropped": [{"reason": "budget_exhausted",
                               "observed_at": 1000.0}]}
        worker._record_reselect([], [], report, stage="l3_reselect")
        assert _wait(lambda: worker.status().get(
            "reselect_unattributed", 0) == before + 1), worker.status()
    finally:
        worker.close(timeout_s=5)


# ===== 扫描 6：运行时状态必须能回答"健康不只是在线" =====

def test_runtime_status_exposes_degradation_not_just_online(tmp_path):
    """runtime.status() 除在线外必须给出降级/丢弃/保留等可见字段。"""
    from scam.nvr_runtime import ConvergenceRuntime

    class _Adapter:
        def read_frame(self):
            return False, None, [], None

        def close(self):
            pass

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "rt.db"),
        adapter_factory=lambda _camera: _Adapter(),
        understanding_provider=_BoundaryProvider(),
        understanding_model_ref="stub",
        retention_cfg={"high_watermark": 0.5})
    try:
        status = runtime.status()
        # 在线之外的可见性字段
        for key in ("detection_dropped", "errors", "understanding",
                    "material_retention"):
            assert key in status, (key, sorted(status))
        assert status["material_retention"]["degraded"] == \
            "no_limit_configured", status["material_retention"]
        # 进程级理解计数也在（不能只有一个布尔"在线"）
        for key in ("dropped", "failed", "queued", "deferred", "ok"):
            assert key in status["understanding"], (
                key, sorted(status["understanding"]))
    finally:
        runtime.stop()