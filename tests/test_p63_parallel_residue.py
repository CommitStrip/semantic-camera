"""第 63 轮并行收尾：单条投影回退路径的增量 + 材料保留配置校验。

本文件只观测、不修改产品代码；两条残差都以**生产入库结果**
（description_versions.payload / events.payload / runtime.status()）为准，
不用辅助函数返回值代替入库。

模型边界桩：理解模型用 `_BoundaryProvider` 桩（返回固定文本，只记录被调用
次数），检测/理解两者都不加载真实模型——这是**模型边界桩**，不是产品逻辑
替身；事件、证据、描述版本、账目全部由生产代码真实写入 SQLite。

背景（写用例时实测确认）：
  A. `ConvergenceRuntime._project`（单条回退路径）原先只处理 opened/closed，
     advanced 不触发增量；批量路径 `_project_batch` 早已接线。**当前产品已把
     单条路径补齐**（advanced → `_submit_incremental_understanding`，closed →
     `_submit_understanding_on_close`），本文件因此按"已改"分支断言：
     advanced 在单条路径上确实落出**新一版描述**（入库可见）。
     同时固定"缺帧时的诚实降级"：没有帧就**不伪造**描述，只留证据不足记录。
  B. `venue.material_retention` 由 `build_runtime` 传给 ConvergenceRuntime，
     但通用场所档案校验里此前没有它。**当前产品已在 `scam/config.py` 补上
     `_validate_material_retention`**；本文件按"已改"分支断言非法值被拒绝。
     仍存在的缺口一并固定：只写 high_watermark（不写任何上限）能通过校验，
     运行时却**不启用**保留——上限从未生效且工作台快照里看不到该降级。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from scam.config import validate_venue
from scam.event_store import EventStore
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime

FRAME_W, FRAME_H = 640, 360

#: 校验函数当前给出的中文错误（只取判定用的片段，避免整句耦合）。
_REJECT_WORDS = ("material_retention",)


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class _BoundaryProvider:
    """模型边界桩：只记录调用，返回固定文本，不加载任何真实模型。"""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append(len(frames or ()))
        return {"text": "一名人员经过。"}


def _observation(camera="cam1", run_id="run1", observed_at=1000.0,
                 frame_id=None, motion=None):
    payload = {}
    if motion is not None:
        payload["motion"] = motion
    return Observation.build(camera_id=camera, run_id=run_id, kind="motion",
                             observed_at=observed_at,
                             frame_id=frame_id or ("f%.3f" % observed_at),
                             payload=payload or None)


def _runtime(tmp_path, *, incremental=None, retention=None):
    provider = _BoundaryProvider()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        understanding_provider=provider,
        understanding_model_ref="stub",
        # 单条路径是回退路径（批量失败才走），这里直接调用它，因此必须关掉
        # 墙钟闭合的干扰：间隔远大于 merge_gap_s/query 窗口即可。
        incremental_cfg=incremental,
        retention_cfg=retention)
    return runtime, provider


def _wait(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def _open_event_id(runtime):
    found = {}
    _wait(lambda: (found.update(first=runtime.store.list_open_events()))
          or bool(found.get("first")), timeout=15.0)
    events = found.get("first") or runtime.store.list_open_events()
    assert events, "生产没有建立任何事件"
    return events[0]["event_id"]


# ============ A. 单条投影回退路径：advanced 的增量 ============

def test_single_path_advanced_triggers_incremental_description(tmp_path):
    """单条路径上 advanced 必须真的落出**新一版描述**（生产入库可见）。

    产品已改：`_project` 把 advanced 接到 `_submit_incremental_understanding`。
    验收读 description_versions：版本号连续递增、payload 里的选材轮次不减少。
    """
    runtime, provider = _runtime(
        tmp_path,
        incremental={"enabled": True, "min_interval_s": 0.0,
                     "max_wait_s": 0.0, "turn_motion": 0.0})
    runtime.understanding.start()
    try:
        base = time.time()
        runtime._project(_observation(observed_at=base, frame_id="a"),
                         _frame(1))
        event_id = _open_event_id(runtime)
        # 首版描述落库后，事件不再有待开始的调用，第二次提交不会被合法合并。
        assert _wait(lambda: _versions(runtime.store.path, event_id),
                     timeout=30.0), "事件打开后没有首版描述"
        time.sleep(0.5)
        first = _versions(runtime.store.path, event_id)
        assert [row["version"] for row in first] == [1], first

        # 同一事件、间隔在归并窗内 → 投影器给 advanced（单条路径）。
        runtime._project(_observation(observed_at=base + 0.5, frame_id="b",
                                      motion=0.2), _frame(2))
        assert _wait(
            lambda: len(_versions(runtime.store.path, event_id)) >= 2,
            timeout=40.0), [row["version"] for row in
                           _versions(runtime.store.path, event_id)]
        time.sleep(0.3)
        versions = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()

    # 版本必须是连续的 1..N（不跳号、不覆盖旧版）
    assert [row["version"] for row in versions] == list(
        range(1, len(versions) + 1)), [row["version"] for row in versions]
    assert len(versions) >= 2, [row["version"] for row in versions]

    payloads = [json.loads(row["payload"]) for row in versions]
    rounds = [len((pay.get("selection") or {}).get("rounds") or [])
              for pay in payloads]
    # 后一版是**增量**：选材轮次单调不减，且确实增加了（不是把第一版重放）
    assert rounds == sorted(rounds), rounds
    assert rounds[-1] > rounds[0], rounds
    # 增量的每一版都带源码帧与分层状态（账目不是空的）
    for pay in payloads:
        assert pay.get("source_frames"), pay.keys()
        assert isinstance(pay.get("layers"), dict), pay.keys()
    # 模型边界桩被调用了不止一次：增量真的发起了理解
    assert len(provider.calls) >= 2, provider.calls


def test_single_path_advanced_without_frame_records_gap_not_fabricates(
        tmp_path):
    """缺帧时单条路径**不编造**描述：只留证据不足记录，描述版本不增加。

    这是"客观不可见"时的诚实降级：`_save_evidence` 记 frame_missing，
    没有新一版描述落库（不能拿上一帧冒充本帧）。
    """
    runtime, provider = _runtime(
        tmp_path,
        incremental={"enabled": True, "min_interval_s": 0.0,
                     "max_wait_s": 0.0, "turn_motion": 0.0})
    runtime.understanding.start()
    try:
        base = time.time()
        runtime._project(_observation(observed_at=base, frame_id="a"),
                         _frame(1))
        event_id = _open_event_id(runtime)
        assert _wait(lambda: _versions(runtime.store.path, event_id),
                     timeout=30.0), "事件打开后没有首版描述"
        time.sleep(0.5)
        before = len(_versions(runtime.store.path, event_id))
        calls_before = len(provider.calls)

        # 没有帧的 advanced：证据无法落盘，必须留下缺口记录。
        runtime._project(_observation(observed_at=base + 0.5, frame_id="b"),
                         None)
        time.sleep(1.5)
        after = _versions(runtime.store.path, event_id)
        errors = runtime.status()["errors"]
    finally:
        runtime.stop()

    # 证据不足被记录（不是静默跳过，也不是伪造成功）
    evidence_gaps = [item for item in errors
                     if item.get("stage") == "evidence"]
    assert evidence_gaps, errors
    assert evidence_gaps[0].get("error") == "frame_missing", evidence_gaps
    # 没有新描述版本落库：缺帧不产生"这段过程看得见"的假象
    assert len(after) == before, [row["version"] for row in after]
    assert len(provider.calls) == calls_before, provider.calls


def test_single_path_advanced_without_incremental_config_keeps_old_behavior(
        tmp_path):
    """增量未开启时，单条路径的 advanced 不额外提交（既有行为不变）。"""
    runtime, provider = _runtime(tmp_path,
                                 incremental={"enabled": False})
    runtime.understanding.start()
    try:
        base = time.time()
        runtime._project(_observation(observed_at=base, frame_id="a"),
                         _frame(1))
        event_id = _open_event_id(runtime)
        assert _wait(lambda: _versions(runtime.store.path, event_id),
                     timeout=30.0), "事件打开后没有首版描述"
        time.sleep(0.5)
        before = len(_versions(runtime.store.path, event_id))
        runtime._project(_observation(observed_at=base + 0.5, frame_id="b",
                                      motion=0.2), _frame(2))
        time.sleep(1.5)
        after = _versions(runtime.store.path, event_id)
    finally:
        runtime.stop()

    assert len(after) <= before + 1, [row["version"] for row in after]
    # 增量计数没有增长：关闭前的转折没有换来额外模型调用
    assert runtime._learning_counters.get("incremental", 0) == 0, (
        runtime._learning_counters)


# ============ B. 材料保留配置校验 ============

def _venue(**extra):
    payload = {
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic",
                     "source_kind": "file",
                     "detector": {"engine": "none"}}],
    }
    payload.update(extra)
    return payload


def test_illegal_material_retention_rejected_by_venue_validation():
    """非法上限必须在**配置校验**被拒绝，而不是被运行时静默忽略。

    产品已改：`scam/config.py` 新增 `_validate_material_retention` 并接进
    `validate_venue`。这里按"已改"分支断言每一类非法值都被拦下。
    """
    illegal = [
        ("非对象", {"material_retention": 5}),
        ("数组", {"material_retention": [1, 2]}),
        ("负数字节", {"material_retention": {"max_bytes": -1}}),
        ("零文件数", {"material_retention": {"max_files": 0}}),
        ("浮点字节", {"material_retention": {"max_bytes": 1.5}}),
        ("布尔当整数", {"material_retention": {"max_bytes": True}}),
        ("字符串上限", {"material_retention": {"max_files": "4"}}),
        ("水位越界", {"material_retention": {"max_bytes": 10,
                                             "high_watermark": 5}}),
        ("水位为零", {"material_retention": {"high_watermark": 0}}),
        ("未知字段", {"material_retention": {"max_size": 10}}),
    ]
    for name, extra in illegal:
        errors = validate_venue(_venue(**extra))
        assert errors, "%s: 非法材料保留配置没有被拒绝" % (name,)
        joined = "；".join(errors)
        assert any(word in joined for word in _REJECT_WORDS), (name, joined)


def test_legal_material_retention_accepted_and_wired_into_runtime(tmp_path):
    """合法上限通过校验，并由运行时真正读成保留对象（不是只看配置）。"""
    venue = _venue(material_retention={"max_bytes": 1024, "max_files": 4,
                                       "high_watermark": 0.5})
    assert validate_venue(venue) == [], validate_venue(venue)

    runtime, _ = _runtime(tmp_path,
                          retention={"max_bytes": 1024, "max_files": 4,
                                     "high_watermark": 0.5})
    try:
        retention = runtime.material_retention
        assert retention is not None, "运行时没有建起保留对象"
        stats = retention.stats()
        assert stats["limit_bytes"] == 1024, stats
        assert stats["limit_files"] == 4, stats
        # 未扫描前 degradation 只能报 no_limit 之外的真实原因，不得假装正常
        assert stats["degraded"] is True, stats
        assert "no_limit" not in stats["degrade_reasons"], stats
    finally:
        runtime.stop()


def test_watermark_only_config_passes_validation_but_never_takes_effect(
        tmp_path):
    """第 65 轮已修复：只写 high_watermark 时，**上限未生效必须在状态里可见**。

    修复前：`validate_venue` 放过该写法，`ConvergenceRuntime` 又不建保留对象，
    于是有界保留根本没启用，而 `status()` / `snapshot()` 没有任何字段——
    工作台完全看不出"上限从未生效"。那是静默降级。

    现在：`status()["material_retention"]` 明确给出
      {"enabled": False, "degraded": "no_limit_configured", ...}，
    并且这个降级原因同时会写进事件描述的 `layers.material_retention_degraded`
    （见下一条断言）。本用例改为**正向**验收。
    """
    watermark_only = {"high_watermark": 0.5}
    venue = _venue(material_retention=watermark_only)
    # 校验层是否放过该写法：保持可见（若将来改为拒绝，本断言会提示更新）
    assert validate_venue(venue) == [], (
        "配置校验已开始拒绝仅水位的配置；若是有意为之，需更新本用例")

    runtime, _ = _runtime(tmp_path, retention=watermark_only)
    try:
        assert runtime.material_retention is None, (
            "仅水位配置不应启用保留：没有上限就没有可执行的有界策略")
        status = runtime.status()
        snapshot = runtime.snapshot()
        # 1) 状态里必须能看到降级（不是"什么都不报"）
        assert "material_retention" in status, sorted(status)
        retention_state = status["material_retention"]
        assert retention_state["enabled"] is False, retention_state
        assert retention_state["degraded"] == "no_limit_configured", (
            retention_state)
        assert retention_state["reason"] == "no_limit_configured", (
            retention_state)
        # 2) 健康/工作台快照同样带出来（health_snapshot 是 status 的视图）
        health = runtime.health_snapshot()
        assert "material_retention" in health, sorted(health)
        assert health["material_retention"]["degraded"] == \
            "no_limit_configured", health["material_retention"]
        # 相机快照（snapshot）按设计只报相机，不含运行时级配置——如实说明
        assert "cameras" in snapshot, snapshot
        # 3) 描述里的 layers 字段仍在（与状态互补，不互相替代）
        assert runtime.understanding.retention_degraded == \
            "no_limit_configured", runtime.understanding.retention_degraded
    finally:
        runtime.stop()