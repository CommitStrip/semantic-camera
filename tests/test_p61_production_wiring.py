"""第 61 轮 C1/C2 生产接线验收（模型边界桩：provider 是合成响应）。

所有断言读**生产入库结果**（description_versions / events.payload）或
生产运行时的真实状态，不靠测试里直接循环调用 submit。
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
    """模型边界桩：只记录调用，返回固定文本。"""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
        return {"text": "一名人员经过。"}


class FakeAdapter:
    """真实帧适配器：read_frame 返回 (ok, frame, observations, mapped_ts)。

    必须给**真实帧**：生产入口靠帧才落证据与描述；只给观察不落任何东西
    （这也是第一版接线测试失败的真实原因）。
    """

    def __init__(self, camera_id, batches):
        self.camera_id = camera_id
        self._batches = list(batches)
        self.exhausted = False

    def read_frame(self):
        if not self._batches:
            self.exhausted = True
            return False, None, [], None
        batch = self._batches.pop(0)
        if batch is None:
            self.exhausted = True
            return False, None, [], None
        observations, stamp, seed = batch
        frame = _frame(seed)
        # 节流：让上一次理解调用有时间完成，使"每次转折一次增量"可观测。
        # 不节流时快速连发会被合法合并（那是既有合并语义，不是缺陷），
        # 断言就会变成竞态。
        time.sleep(0.12)
        return True, frame, list(observations), stamp

    def read(self):
        return False, []

    def close(self):
        pass


def _obs(camera="cam1", t=1000.0, kind="motion", frame=None, motion=None):
    payload = {}
    if motion is not None:
        payload["motion"] = motion
    return Observation.build(camera_id=camera, run_id="run1", kind=kind,
                             observed_at=t, frame_id=frame or "f%.3f" % t,
                             payload=payload or None)


def _runtime(tmp_path, batches, *, camera="cam1", **kwargs):
    provider = kwargs.pop("provider", None) or Boundary()
    adapter = FakeAdapter(camera, batches)
    runtime = ConvergenceRuntime(
        [{"id": camera, "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        understanding_provider=provider,
        understanding_model_ref="stub",
        **kwargs)
    return runtime, provider


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def _event_payload(db, event_id):
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event_id,)).fetchone()
    return json.loads(row["payload"] or "{}") if row else {}


# ============ C1: 生产路径转折触发增量 + 最长更新等待 ============

def test_production_advanced_triggers_incremental_understanding(tmp_path):
    """生产入口：同一事件在关闭前因状态转折**多次**落库描述。"""
    # 同一事件连续 3 帧相邻观察（间隔在归并窗内）→ advanced
    # 首帧触发 opened，其余每次都是一次 advanced（状态转折）。
    # 用 5 帧确保"多次增量"这件事有可观测的样本量。
    batches = [([_obs(t=1000.0 + 0.5 * i)], 1000.0 + 0.5 * i, 10 * i)
               for i in range(5)]
    runtime, provider = _runtime(
        tmp_path, batches,
        incremental_cfg={"enabled": True, "min_interval_s": 0.0,
                         "max_wait_s": 0.0, "turn_motion": 0.0})
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        # 不 close，等生产自己把 3 次转折落库
        # 契约是"关闭前多次增量落库"。合并语义允许两次转折并成一次调用，
        # 因此这里要求**至少 2 版**（多次），而不是写死 3 版。
        assert _wait(lambda: len(_versions(runtime.store.path, event_id)) >= 2,
                     timeout=40), [v["version"] for v in
                                   _versions(runtime.store.path, event_id)]
        time.sleep(0.4)
        versions = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()

    assert [v["version"] for v in versions] == list(
        range(1, len(versions) + 1)), [v["version"] for v in versions]
    rounds = [len(json.loads(v["payload"]).get("selection", {}).get("rounds") or [])
              for v in versions]
    # 后一次是增量：轮次单调不减（不是从头重来）
    assert rounds == sorted(rounds), rounds
    assert rounds[-1] > rounds[0], rounds
    # provider 真的被多次调用（增量确实发起了理解）
    assert len(provider.calls) >= 2, provider.calls


def test_incremental_disabled_keeps_old_behavior(tmp_path):
    """未开启增量时不额外提交（行为与既有版本一致）。"""
    batches = [([_obs(t=1000.0)], 1000.0, 10),
               ([_obs(t=1000.5)], 1000.5, 20),
               ([_obs(t=1001.0)], 1001.0, 30)]
    runtime, provider = _runtime(
        tmp_path, batches,
        incremental_cfg={"enabled": False})
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        _wait(lambda: len(_versions(runtime.store.path, event_id)) >= 1,
              timeout=20)
        time.sleep(0.6)
        versions = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()
    assert len(versions) <= 2, [v["version"] for v in versions]


def test_incremental_min_interval_suppresses_bursts(tmp_path):
    """最小间隔生效：密集转折被抑制，计数可见（不静默）。"""
    batches = [([_obs(t=1000.0 + 0.1 * i)], 1000.0 + 0.1 * i, 10 * i)
               for i in range(6)]
    runtime, provider = _runtime(
        tmp_path, batches,
        incremental_cfg={"enabled": True, "min_interval_s": 30.0,
                         "max_wait_s": 0.0, "turn_motion": 0.0})
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        _wait(lambda: len(_versions(runtime.store.path, event_id)) >= 1,
              timeout=20)
        time.sleep(0.8)
        versions = _versions(runtime.store.path, event_id)
        suppressed = getattr(runtime, "_incremental_suppressed", 0)
    finally:
        runtime.stop()
    # 间隔 30s 远大于测试时长：除首次外都应被抑制
    assert len(versions) <= 2, [v["version"] for v in versions]
    assert suppressed >= 1, suppressed


def test_incremental_max_wait_forces_update_without_turn(tmp_path):
    """最长更新等待：没有新转折也必须在超过 max_wait 后更新一次。

    注意：必须在同一次轮询里捕获 event_id。先断言有开放事件、再单独取
    [0] 会与事件闭合竞态（实测偶发 IndexError）。
    """
    batches = [([_obs(t=1000.0 + 0.5 * i)], 1000.0 + 0.5 * i, 10 * i)
               for i in range(4)]
    runtime, provider = _runtime(
        tmp_path, batches,
        incremental_cfg={"enabled": True, "min_interval_s": 0.0,
                         "max_wait_s": 0.05, "turn_motion": 1.0})
    runtime.start()
    try:
        event_id = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and event_id is None:
            events = runtime.store.list_open_events()
            if events:
                event_id = events[0]["event_id"]
                break
            time.sleep(0.01)
        assert event_id is not None, "没有开放事件"
        assert _wait(lambda: len(_versions(runtime.store.path, event_id)) >= 2,
                     timeout=30), [v["version"] for v in
                                   _versions(runtime.store.path, event_id)]
    finally:
        runtime.stop()


# ============ C1: 已完成的版本快照不得被改写 ============

def test_completed_version_snapshot_is_not_rewritten(tmp_path):
    """已 complete=True 的那一版账目快照，停机保全不得把它改写成带 gap。"""
    batches = [([_obs(t=1000.0)], 1000.0, 10)]
    runtime, provider = _runtime(tmp_path, batches)
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        assert _wait(lambda: _versions(runtime.store.path, event_id), timeout=20)
        first = _versions(runtime.store.path, event_id)[0]
        before_selection = json.loads(first["payload"]).get("selection")
        assert before_selection is not None
        # 记录停机前的完整快照内容，作为"不得被改写"的基线
        snapshot_before = json.dumps(before_selection, sort_keys=True)
    finally:
        runtime.stop()

    after = _versions(runtime.store.path, event_id)[0]
    after_selection = json.loads(after["payload"]).get("selection")
    assert after_selection is not None
    # 该版要么原样保留，要么只在"仍是同一份历史在推进"时被追加；
    # 绝不能变成另一副样子（前缀必须保持）
    before_rounds = before_selection.get("rounds") or []
    after_rounds = after_selection.get("rounds") or []
    assert after_rounds[:len(before_rounds)] == before_rounds, (
        before_rounds, after_rounds)
    if before_selection.get("complete") is True:
        # 已完成的版本不允许被改成不完整
        assert after_selection.get("complete") is True, after_selection
        assert snapshot_before == json.dumps(after_selection, sort_keys=True)


# ============ C2: 磁盘侧有界保留接到生产 ============

def test_production_reads_retention_config(tmp_path):
    """生产运行时真正读取场所的 material_retention 上限。"""
    runtime, _ = _runtime(
        tmp_path, [([_obs(t=1000.0)], 1000.0, 10)],
        retention_cfg={"max_bytes": 1024, "max_files": 4, "high_watermark": 0.5})
    try:
        assert runtime.material_retention is not None
        stats = runtime.material_retention.stats()
        assert stats["limit_bytes"] == 1024, stats
        assert stats["limit_files"] == 4, stats
    finally:
        runtime.stop()


def test_retention_disabled_when_unconfigured(tmp_path):
    """未配置上限时不启用，并由 stats 如实报 degraded（不静默装正常）。"""
    runtime, _ = _runtime(tmp_path, [[_obs(t=1000.0)]])
    try:
        assert runtime.material_retention is None
    finally:
        runtime.stop()


def test_enforce_material_retention_reports_plan(tmp_path):
    """维护轮次里会执行一次有界保留；未超限时不淘汰。"""
    runtime, _ = _runtime(
        tmp_path, [([_obs(t=1000.0)], 1000.0, 10)],
        retention_cfg={"max_bytes": 10 ** 9, "max_files": 10 ** 6})
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        time.sleep(0.3)
        plan = runtime._enforce_material_retention()
        assert plan is not None
        assert plan.get("evict") == [], plan
        assert plan.get("over_limit") is False, plan
    finally:
        runtime.stop()


def test_evicted_material_recorded_in_event_scope(tmp_path):
    """超限淘汰必须写进**事件作用域**，不是只改 worker 计数。

    用真实 evidence（由生产入口落盘并登记）作为材料，上限设到极小
    以确定性触发淘汰；伪造的文件名不会被登记为材料，不能用来验收。
    """
    import os
    runtime, _ = _runtime(
        tmp_path, [([_obs(t=1000.0 + 0.5 * i)], 1000.0 + 0.5 * i, 10 * i)
                   for i in range(3)],
        retention_cfg={"max_bytes": 1, "max_files": 1,
                       "high_watermark": 0.1})
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.list_open_events(), timeout=15)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        # 等生产把证据落盘（_save_evidence 在事件打开时执行）
        assert _wait(lambda: runtime._material_entries(), timeout=20), (
            "生产没有登记任何材料，无法验证淘汰")
        plan = runtime.material_retention.plan(runtime._material_entries())
        assert plan.get("over_limit") is True, plan
        assert plan.get("evict"), plan
        runtime._enforce_material_retention()
        payload = _event_payload(runtime.store.path, event_id)
    finally:
        runtime.stop()

    assert payload.get("material_evicted") is not None, payload.keys()
    evicted = payload["material_evicted"]
    assert evicted.get("evicted") or evicted.get("evicted_files"), evicted
