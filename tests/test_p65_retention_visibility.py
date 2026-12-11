"""第 65 轮：材料保留「未生效」必须在状态与事件账目里都可见。

背景：只写 `{"material_retention": {"high_watermark": 0.5}}` 时没有上限，
有界保留根本不会启用。上一轮只在描述 `layers.material_retention_degraded`
里可见；任务要求"写入事件账目，或真正出现在 status()/snapshot() 里"。
本文件按**两条都做到**验收：
  1. `status()["material_retention"]` 明确给出 enabled/degraded/reason；
  2. 事件账目 `selection_ledger.gaps` 里有 `material_retention_degraded`。

验收读生产入库结果与生产状态接口；模型边界桩：provider 是合成响应。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.event_store import EventStore
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class Boundary:
    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
        return {"text": "一名人员经过。"}


class FakeAdapter:
    def __init__(self, camera_id="cam1", frames=2, step_s=0.5):
        self.camera_id = camera_id
        self.total = frames
        self.step_s = step_s
        self.n = 0
        self.exhausted = False

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            self.exhausted = True
            return False, None, [], None
        stamp = 1000.0 + self.step_s * (self.n - 1)
        return True, _frame(self.n * 17), [Observation.build(
            camera_id=self.camera_id, run_id="run1", kind="motion",
            observed_at=stamp, frame_id="f%d" % self.n)], stamp

    def read(self):
        return False, []

    def close(self):
        pass


def _runtime(tmp_path, retention_cfg, provider=None):
    provider = provider or Boundary()
    adapter = FakeAdapter()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider,
        understanding_model_ref="stub",
        retention_cfg=retention_cfg)
    return runtime, provider


def _wait(predicate, timeout=25.0):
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


# ===== 1. 仅水位：status() 必须给出降级 =====

def test_watermark_only_status_reports_no_limit_degraded(tmp_path):
    """status()["material_retention"] 明确说明"配了但没上限"。"""
    runtime, _ = _runtime(tmp_path, {"high_watermark": 0.5})
    try:
        state = runtime.status()["material_retention"]
        assert state["enabled"] is False, state
        assert state["degraded"] == "no_limit_configured", state
        assert state["reason"] == "no_limit_configured", state
        # 工作台读的那份健康快照也要带
        health = runtime.health_snapshot()["material_retention"]
        assert health["degraded"] == "no_limit_configured", health
    finally:
        runtime.stop()


def test_unconfigured_is_disabled_not_degraded(tmp_path):
    """完全没配置 ≠ 降级：如实说"未启用"，不制造假的告警。"""
    runtime, _ = _runtime(tmp_path, None)
    try:
        state = runtime.status()["material_retention"]
        assert state["enabled"] is False, state
        assert state["degraded"] is None, state
        assert state["reason"] == "not_configured", state
    finally:
        runtime.stop()


def test_configured_limit_reports_enabled_with_stats(tmp_path):
    """有上限时 enabled=True，stats 里能看到 limit。"""
    runtime, _ = _runtime(tmp_path, {"max_bytes": 1024, "max_files": 4})
    try:
        state = runtime.status()["material_retention"]
        assert state["enabled"] is True, state
        stats = state["stats"]
        assert stats["limit_bytes"] == 1024, stats
        assert stats["limit_files"] == 4, stats
    finally:
        runtime.stop()


# ===== 2. 仅水位：事件账目必须有 gap =====

def test_watermark_only_leaves_gap_in_event_ledger(tmp_path):
    """降级原因写进**事件账目**（不是只写在描述 layers 里）。"""
    runtime, _ = _runtime(tmp_path, {"high_watermark": 0.5})
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and event_id is None:
            # 按列取 event_id（不依赖 row_factory 的键访问）：
            # 全量并发跑时连接可能被别的用例换过 row_factory，
            # 用 row["event_id"] 会抛 IndexError（实测）。
            rows = runtime.store.conn.execute(
                "SELECT event_id FROM events WHERE state='open'"
                " ORDER BY t_start").fetchall()
            if rows:
                event_id = rows[0][0]
                break
            time.sleep(0.01)
        assert event_id is not None, "没有形成事件"
        assert _wait(lambda: _event_ledger(runtime.store.path, event_id)
                     is not None, timeout=25), "账目未落地"
        # 处理完成后账目会被释放，先读一次；再等一次以覆盖释放后仍能读
        ledger = _event_ledger(runtime.store.path, event_id)
        kinds = [g.get("kind") for g in ledger.get("gaps") or []]
        assert "material_retention_degraded" in kinds, kinds
        assert ledger["complete"] is False, ledger
        gap = [g for g in ledger["gaps"]
               if g.get("kind") == "material_retention_degraded"][0]
        assert (gap.get("detail") or {}).get("reason") == \
            "no_limit_configured", gap
    finally:
        runtime.stop()


def test_configured_limit_leaves_no_retention_gap(tmp_path):
    """配了上限时**不应**产生保留降级 gap（避免误报）。"""
    runtime, _ = _runtime(tmp_path, {"max_bytes": 10 ** 9,
                                     "max_files": 10 ** 6})
    runtime.start()
    event_id = None
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and event_id is None:
            # 按列取 event_id（不依赖 row_factory 的键访问）：
            # 全量并发跑时连接可能被别的用例换过 row_factory，
            # 用 row["event_id"] 会抛 IndexError（实测）。
            rows = runtime.store.conn.execute(
                "SELECT event_id FROM events WHERE state='open'"
                " ORDER BY t_start").fetchall()
            if rows:
                event_id = rows[0][0]
                break
            time.sleep(0.01)
        assert event_id is not None
        assert _wait(lambda: _event_ledger(runtime.store.path, event_id)
                     is not None, timeout=25)
        ledger = _event_ledger(runtime.store.path, event_id)
        kinds = [g.get("kind") for g in ledger.get("gaps") or []]
        assert "material_retention_degraded" not in kinds, kinds
    finally:
        runtime.stop()