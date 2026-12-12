"""第 66 轮：静默降级扫描——**习惯化命中**这条早退路径也不能漏掉降级。

背景（审计发现的覆盖率漏洞）：
  `material_retention_degraded` 这个 gap 原本写在 `_understand()` 里
  **习惯化早退之后**。于是只要习惯化命中（复用人工确认过的描述、跳过模型调用），
  该 gap 就**永远不写**——事件账目看起来 `complete=True`，
  而"有界保留从未生效"这件事在事件作用域里消失。这是静默降级。

修复：把 gap 记录提到**最前面**，先于所有早退分支。

本文件按两条路径各验一次（读库，不看辅助函数返回值）：
  1. 习惯化命中（不调模型）→ 账目里**必须**有 `material_retention_degraded`；
  2. 走正常模型路径 → 同样必须有（防回归成"只在某一条路上记"）。

模型边界桩：provider 在命中用例里**一调用就失败**（证明真的没调模型）；
习惯化命中用 monkeypatch 直接替换 `_habituation_hit`（被测的是早退分支的账目行为，
不是缓存查找本身）。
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


def _frame(seed=11):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class _BoundaryProvider:
    """模型边界桩：被调用就失败（用于证明"没调模型"）。"""

    def __init__(self, text="一名人员经过。"):
        self.calls = 0
        self.text = text
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls += 1
        if self.text is None:
            raise AssertionError("习惯化命中不应调用模型")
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


def _worker(db, provider, *, habituation_hit=None,
            retention_gap="no_limit_configured"):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    # 模拟"运行时发现保留降级并交给 worker"（生产由 nvr_runtime 注入）
    if retention_gap:
        worker.retention_degraded = retention_gap
        worker.retention_degraded_gap = retention_gap
    if habituation_hit is not None:
        worker._habituation_hit = (
            lambda event, frames, facts: habituation_hit)
    return worker


def _submit(worker, event, *, at=1000.0):
    frame = _frame()
    return worker.submit(
        event, frame, frames=[frame], observed_at=at, stage="onset",
        source_frames=[{"source_id": "frame:cam1:run1:%.3f" % (at,),
                        "observed_at": at, "camera_id": "cam1",
                        "run_id": "run1", "facts": ()}])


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


def _versions(db, event):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event)]


def test_habituation_hit_still_records_retention_gap(tmp_path):
    """**核心回归**：习惯化命中（不调模型）时降级 gap 仍必须写入事件账目。"""
    db = tmp_path / "hab.db"
    event = _seed_event(db)
    provider = _BoundaryProvider(text=None)   # 一调就炸：证明没调模型
    worker = _worker(db, provider,
                     habituation_hit="一名人员经过（人工确认过）")
    worker.start()
    try:
        assert _submit(worker, event) is True
        assert _wait(lambda: worker.status()["ok"] >= 1
                     or worker.status()["failed"] >= 1), worker.status()
        assert _wait(lambda: _event_ledger(db, event) is not None), \
            "账目未落地"
    finally:
        worker.close(timeout_s=5)

    # 1) 确实走了习惯化分支：有描述、source 是 pattern 血统、标记了命中
    versions = _versions(db, event)
    assert len(versions) == 1, versions
    payload = json.loads(versions[-1]["payload"])
    assert payload.get("habituation_hit") is True, payload.keys()
    # source 是 description_versions 的**列**，不在 payload 里
    assert versions[-1].get("source") == "pattern", versions[-1].get("source")
    # 2) 模型**真的没被调用**
    assert provider.calls == 0, provider.calls
    # 3) 关键断言：降级 gap 仍在事件账目里（修复前这里是空的）
    ledger = _event_ledger(db, event)
    kinds = [g.get("kind") for g in ledger.get("gaps") or []]
    assert "material_retention_degraded" in kinds, (
        "习惯化命中路径漏掉了保留降级 gap（静默降级）：%r" % (kinds,))
    assert ledger.get("complete") is False, ledger
    gap = [g for g in ledger["gaps"]
           if g.get("kind") == "material_retention_degraded"][0]
    assert (gap.get("detail") or {}).get("reason") == "no_limit_configured", gap


def test_normal_path_also_records_retention_gap(tmp_path):
    """不走习惯化时同样必须有该 gap（防回归成"只在某一条路上记"）。"""
    db = tmp_path / "normal.db"
    event = _seed_event(db)
    provider = _BoundaryProvider()
    worker = _worker(db, provider)
    worker.start()
    try:
        assert _submit(worker, event) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
        assert _wait(lambda: _event_ledger(db, event) is not None)
    finally:
        worker.close(timeout_s=5)
    ledger = _event_ledger(db, event)
    kinds = [g.get("kind") for g in ledger.get("gaps") or []]
    assert "material_retention_degraded" in kinds, kinds
    assert provider.calls >= 1, "正常路径应当调用了模型"


def test_no_retention_gap_when_not_degraded(tmp_path):
    """未降级时**不应**写该 gap（避免制造假告警）。"""
    db = tmp_path / "clean.db"
    event = _seed_event(db)
    provider = _BoundaryProvider()
    worker = _worker(db, provider, retention_gap=None)
    worker.start()
    try:
        assert _submit(worker, event) is True
        assert _wait(lambda: worker.status()["ok"] >= 1), worker.status()
        assert _wait(lambda: _event_ledger(db, event) is not None)
    finally:
        worker.close(timeout_s=5)
    ledger = _event_ledger(db, event)
    kinds = [g.get("kind") for g in ledger.get("gaps") or []]
    assert "material_retention_degraded" not in kinds, kinds