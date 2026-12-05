# -*- coding: utf-8 -*-
"""容量淘汰保留首尾帧（序列锚点）——EventMaterialPool 容量淘汰的可复跑回归。

被测生产代码
------------
scam/win11_event_materials.py 的 EventMaterialPool._capacity_victim_locked
（约 2250-2282 行）：超限淘汰时**跳过** index == 0 与
index == len(frames) - 1（序列锚点：首个=开始、末个=最新），只在中间帧里
挑最旧的淘汰；中间帧也没有时返回 (None, None)，由
_make_room_locked → _reserve_locked 按既有约定落 REFUSE_POOL_FULL。

本文件只覆盖该函数的对外可见后果；不改生产代码，也不改
_trim_event_locked / _evictable_index（那条路径另有既有用例守着：
tests-local/test_win11_event_materials.py::test_bounded_pool_caps_and_prefers_anchors）。

任务书三条 → 本文件用例（按任务书编号）
------------------------------------------
1. 单事件超单帧容量时首/末帧都保留、中间帧被淘汰
   → test_single_event_frame_cap_keeps_head_and_tail_evicts_middle
     （max_frames_per_event=3，入 4 帧 → 保留 1/3/4，淘汰 2）
2. 池里只有两个锚点时返回 (None, None)，调用方落 REFUSE_POOL_FULL、
   零复制零预留
   → test_pool_with_only_two_anchors_returns_no_victim_and_refuses_pool_full
3. 容量够 3 帧时：入 4 帧 → 头尾保留、中间淘汰
   → test_pool_pixel_cap_keeps_head_and_tail_evicts_middle
     （max_total_pixels=3 帧，入 4 帧 → 保留 1/3/4，淘汰 2）

另加两条提高证据强度的用例（同一文件、同一产品约定）：
4. test_capacity_victim_never_picks_an_anchor
   逐位置探针：N=2..7 的序列上，_capacity_victim_locked() 返回的下标
   从不落在首帧或末帧。
5. test_real_fact_chain_pool_cap_keeps_anchors
   用**真实**事实链（Monitor + SqliteSink + EventProgress，生产
   resolve_material_binding）复核第 3 条的结论，证明不是替身造出来的。

为什么用替身
------------
binding_source 只是"只读绑定查询"，与容量淘汰无关。为了让容量场景确定
（帧数/像素数/入池顺序完全可控），前四条用形状与生产
EventProgress.resolve_material_binding 相同的替身；淘汰逻辑、账本、复制
路径全部是生产对象，**没有**任何对被测逻辑的 mock。第 5 条再用真实事实链
复核。
"""

from __future__ import annotations

from copy import deepcopy

import numpy as np

from scam import win11_event_materials as materials_mod
from scam.monitor import Monitor, to_gray
from scam.sinks import SqliteSink
from scam.win11_event_materials import (
    IMAGE_REFUSAL_REASONS, REFUSE_POOL_FULL, ROLE_LATEST, ROLE_MIDDLE,
    ROLE_START, EventMaterialPool,
)
from scam.win11_event_progress import EventProgress
from scam.win11_pipeline import L1Result, L1Task

CAM = "cam-g"
RUN = "run-g"
CFG = 1
EVENT_ID = "cam-g:run-g:event:7"
OBJECT_ID = "cam-g:run-g:track:7"

FRAME_W, FRAME_H = 16, 12
FRAME_PIXELS = FRAME_W * FRAME_H          # 192
FRAME_BYTES = FRAME_PIXELS * 3            # 576


# ---------------------------------------------------------------------------
# 构造件
# ---------------------------------------------------------------------------

def _frame(value, w=FRAME_W, h=FRAME_H):
    """确定性的假像素（16×12×3 uint8；像素数与字节数已知，便于算容量）。"""
    return np.full((h, w, 3), value % 256, dtype=np.uint8)


class _UniqueBindingSource:
    """只读绑定来源替身：唯一事件 + 单对象（形状同生产 resolve_material_binding）。

    只回答"这批帧绑定到哪个事件"，**不参与**容量淘汰判定。
    """

    def __init__(self, *, event_id=EVENT_ID, object_id=OBJECT_ID, track_id=7):
        self.event_id = event_id
        self.object_id = object_id
        self.track_id = track_id
        self.calls = []

    def resolve_material_binding(self, *, camera_id, run_id, config_version,
                                 object_ids=(), frames=(),
                                 frame_time_kind=None):
        self.calls.append({"camera_id": camera_id, "run_id": run_id,
                           "config_version": config_version,
                           "object_ids": tuple(object_ids),
                           "frames": tuple(dict(row) for row in frames)})
        if not tuple(object_ids or ()):
            return {"status": "not_aggregatable",
                    "reason": "object_ids_missing", "binding": None,
                    "frames": ()}
        rows = tuple({"frame_id": row.get("frame_id"), "t_ms": 2000.0,
                      "time_kind": "host_receive",
                      "refs": (self.object_id,)}
                     for row in frames)
        return {
            "status": "unique", "reason": None,
            "binding": {"camera_id": camera_id, "run_id": run_id,
                        "config_version": config_version,
                        "object_id": self.object_id,
                        "track_id": self.track_id,
                        "event_id": self.event_id},
            "frames": rows,
        }


def _observe(pool, *, fid, t_ms=None, window=None, reason="latest",
             image=None):
    """把**一帧**材料观测并入池（一个窗口一帧；身份固定为 CAM/RUN/CFG）。"""
    slot = fid if window is None else window
    return pool.observe(
        camera_id=CAM, run_id=RUN, config_version=CFG,
        window_key=(CAM, RUN, CFG, slot), window_id=slot,
        material_id=f"{RUN}:m{fid}",
        frames=[{"frame_id": fid,
                 "frame_bgr": _frame(fid) if image is None else image,
                 "t_capture_ms": (1000.0 + fid * 100.0 if t_ms is None
                                  else t_ms),
                 "timestamp_kind": "host_receive"}],
        object_ids=[OBJECT_ID], frame_time_kind="host_receive",
        material_reason=reason)


def _held_frames(pool):
    """池内当前保留的帧身份行（按时序；公开快照口径）。"""
    events = pool.snapshot()["events"]
    assert len(events) == 1, "本文件只构造单事件池"
    return events[0]["frames"]


def _accounting(pool):
    return pool.snapshot()["accounting"]


def _assert_books_clean(pool):
    """两本账不变量：零漂移、无残留在途预留、预留恰一次结算。"""
    book = _accounting(pool)
    assert book["drift_bytes"] == 0 and book["drift_pixels"] == 0, \
        "持有账目与实际帧不一致（长歪）"
    assert book["reserved_temp_bytes"] == 0
    assert book["reserved_temp_pixels"] == 0
    assert book["reservations_outstanding"] == 0
    assert book["copy_reservations"] == (book["copy_reservations_committed"]
                                         + book["copy_reservations_released"]), \
        "每次预留必须恰有一次结算（commit 或 release）"
    assert book["reservation_release_after_settle"] == 0
    assert book["reservation_accounting_anomaly"] == 0
    return book


def _counting_copy(monkeypatch):
    """把复制点换成**计数**包装（转调真实 _copy_once；不改行为、不假造像素）。"""
    original = materials_mod._copy_once
    calls = {"count": 0}

    def wrapper(image, plan):
        calls["count"] += 1
        return original(image, plan)

    monkeypatch.setattr(materials_mod, "_copy_once", wrapper)
    return calls


def _victim(pool):
    """直接问被测函数要淘汰位（调用方持锁的私有只读访问；不改任何状态）。"""
    with pool._lock:
        return pool._capacity_victim_locked()


# ---------------------------------------------------------------------------
# 3. 池像素容量够 3 帧：入 4 帧 → 头尾保留、中间淘汰
# ---------------------------------------------------------------------------

def test_pool_pixel_cap_keeps_head_and_tail_evicts_middle():
    """池总像素容量 = 3 帧；第 4 帧到来时淘汰中间帧，首/末帧都留下。"""
    pool = EventMaterialPool(binding_source=_UniqueBindingSource(),
                             max_frames_per_event=8,
                             max_total_pixels=FRAME_PIXELS * 3,
                             max_total_bytes=FRAME_BYTES * 8)
    for fid in (1, 2, 3):
        record = _observe(pool, fid=fid)
        assert record["status"] == "aggregated_allowed"
        assert record["refused"] == 0

    assert [row["frame_id"] for row in _held_frames(pool)] == ["1", "2", "3"]
    assert _victim(pool)[1] == 1, \
        "三帧时唯一的可淘汰位是中间帧（下标 1），不是任一锚点"

    fourth = _observe(pool, fid=4)
    assert fourth["status"] == "aggregated_allowed"
    assert fourth["refused"] == 0, "容量足够时不得拒绝"
    assert fourth["evicted"] == 1

    kept = _held_frames(pool)
    kept_ids = [row["frame_id"] for row in kept]
    assert len(kept) == 3
    assert kept_ids[0] == "1", "首帧（开始）不得被容量淘汰"
    assert kept_ids[-1] == "4", "末帧（最新）必须保留"
    assert kept_ids == ["1", "3", "4"], "被淘汰的是中间帧 2"
    assert [row["role"] for row in kept] == [ROLE_START, ROLE_MIDDLE,
                                             ROLE_LATEST]

    snap = pool.snapshot()
    assert snap["counts"]["frames_evicted"] == 1
    eviction = snap["recent_evictions"][-1]
    assert eviction["reason"] == "pool_total_cap"
    assert eviction["frame_id"] == "2"
    assert eviction["role"] == ROLE_MIDDLE

    book = _assert_books_clean(pool)
    assert book["held_frames"] == 3
    assert book["held_pixels"] == FRAME_PIXELS * 3
    assert book["held_pixels"] <= pool.max_total_pixels
    assert book["held_bytes"] == FRAME_BYTES * 3
    assert book["copy_count"] == 4, "四帧各复制一次（淘汰发生在复制之后）"


# ---------------------------------------------------------------------------
# 2. 池里只有两个锚点 → (None, None) → REFUSE_POOL_FULL，零复制零预留
# ---------------------------------------------------------------------------

def test_pool_with_only_two_anchors_returns_no_victim_and_refuses_pool_full(
        monkeypatch):
    """只有两个锚点（无可淘汰中间帧）时宁可拒绝，也不拆掉唯一证据。"""
    pool = EventMaterialPool(binding_source=_UniqueBindingSource(),
                             max_frames_per_event=8,
                             max_total_pixels=FRAME_PIXELS * 2,
                             max_total_bytes=FRAME_BYTES * 2)
    for fid in (1, 2):
        record = _observe(pool, fid=fid)
        assert record["status"] == "aggregated_allowed"
        assert record["retained_ids"] == [str(i) for i in range(1, fid + 1)]

    # 只有首帧与末帧（两帧即两锚点）→ 被测函数没有可淘汰的中间帧
    assert len(_held_frames(pool)) == 2
    assert _victim(pool) == (None, None), \
        "只剩锚点时必须返回 (None, None)（不拆唯一证据）"

    calls = _counting_copy(monkeypatch)
    before = _accounting(pool)
    calls["count"] = 0

    refused = _observe(pool, fid=3)
    assert refused["status"] == "aggregated_allowed", \
        "绑定成立（事件身份仍可查）；被拒的是帧而不是整包"
    assert refused["refused"] == 1
    assert refused["refused_reasons"] == {REFUSE_POOL_FULL: 1}
    assert REFUSE_POOL_FULL in IMAGE_REFUSAL_REASONS
    assert refused["retained"] == 2, "被拒的帧不得计入保留"
    assert refused["retained_ids"] == ["1", "2"]

    # 零复制：拒绝路径不得先复制整帧
    assert calls["count"] == 0, "拒绝路径发生了真实复制"
    after = _accounting(pool)
    assert after["copy_count"] == before["copy_count"]
    # 零预留：拒绝路径不得先预留
    assert after["copy_reservations"] == before["copy_reservations"]
    assert after["reserved_temp_bytes"] == 0
    assert after["reserved_temp_pixels"] == 0
    assert after["reservations_outstanding"] == 0
    # 旧账不得因拒绝被清
    assert before["held_bytes"] == FRAME_BYTES * 2
    assert after["held_bytes"] == before["held_bytes"]
    assert after["held_frames"] == before["held_frames"] == 2
    assert after["held_pixels"] == FRAME_PIXELS * 2

    snap = pool.snapshot()
    assert snap["counts"]["frames_refused"] == 1
    assert snap["counts"]["frames_evicted"] == 0, "拒绝路径不得淘汰任何帧"
    assert snap["last_frame_refusal"]["reason"] == REFUSE_POOL_FULL
    assert snap["last_frame_refusal"]["frame_id"] == "3"
    assert snap["frame_refusals"] == {REFUSE_POOL_FULL: 1}
    assert [row["frame_id"] for row in _held_frames(pool)] == ["1", "2"]
    _assert_books_clean(pool)


# ---------------------------------------------------------------------------
# 1. 单事件超单帧容量：入 4 帧 → 头尾保留、中间淘汰
# ---------------------------------------------------------------------------

def test_single_event_frame_cap_keeps_head_and_tail_evicts_middle():
    """单事件帧数超过 max_frames_per_event 时，序列锚点（首/末）都留下。

    这条走单事件帧容量路径（_trim_event_locked → _evictable_index），与上面
    的池像素容量路径（_capacity_victim_locked）是两条不同路径；"首帧=开始、
    末帧=最新不得淘汰"是同一条产品约定，故一并钉住。
    """
    pool = EventMaterialPool(binding_source=_UniqueBindingSource(),
                             max_frames_per_event=3,
                             max_total_pixels=FRAME_PIXELS * 16,
                             max_total_bytes=FRAME_BYTES * 16)
    for fid in (1, 2, 3, 4):
        record = _observe(pool, fid=fid)
        assert record["status"] == "aggregated_allowed"
        assert record["refused"] == 0

    kept = _held_frames(pool)
    kept_ids = [row["frame_id"] for row in kept]
    assert len(kept) == 3, "单事件帧容量必须封顶"
    assert kept_ids[0] == "1", "首帧（开始）不得因容量被淘汰"
    assert kept_ids[-1] == "4", "末帧（最新）不得因容量被淘汰"
    assert kept_ids == ["1", "3", "4"], "被淘汰的只能是中间帧"
    assert [row["role"] for row in kept] == [ROLE_START, ROLE_MIDDLE,
                                             ROLE_LATEST]
    snap = pool.snapshot()
    assert snap["counts"]["frames_evicted"] == 1
    assert snap["recent_evictions"][-1]["frame_id"] == "2"
    book = _assert_books_clean(pool)
    assert book["held_frames"] == 3
    assert book["held_pixels"] == FRAME_PIXELS * 3
    assert book["held_bytes"] == FRAME_BYTES * 3


# ---------------------------------------------------------------------------
# 4. 逐位置探针：任意长度序列上，victim 下标从不落在锚点
# ---------------------------------------------------------------------------

def test_capacity_victim_never_picks_an_anchor():
    """序列 1..N（N=2..7）逐次入池后，victim 下标恒落在 1..N-2。"""
    for count in range(2, 8):
        pool = EventMaterialPool(binding_source=_UniqueBindingSource(),
                                 max_frames_per_event=16,
                                 max_total_pixels=FRAME_PIXELS * 16,
                                 max_total_bytes=FRAME_BYTES * 16)
        for fid in range(1, count + 1):
            assert _observe(pool, fid=fid)["status"] == "aggregated_allowed"
        entry, index = _victim(pool)
        held = _held_frames(pool)
        assert len(held) == count
        if count == 2:
            assert (entry, index) == (None, None), \
                "两帧只有两个锚点 → 无可淘汰帧"
            continue
        assert entry is not None and index is not None
        assert index != 0, "victim 不得是首帧（开始）"
        assert index != count - 1, "victim 不得是末帧（最新）"
        assert 1 <= index <= count - 2
        assert entry.frames[index].frame_id == held[index]["frame_id"]
        assert entry.frames[index].frame_id == "2", "最旧的中间帧优先"


# ---------------------------------------------------------------------------
# 5. 真实事实链复核（生产 resolve_material_binding，不用替身）
# ---------------------------------------------------------------------------

def _identity_image():
    return np.zeros((16, 24, 3), dtype=np.uint8)


_DETECTIONS = [{"cls": "person", "conf": 0.9,
                "bbox": [0.2, 0.2, 0.15, 0.3], "trackId": 1}]


def _consume(monitor, bridge, fid, t_ms):
    """一帧真实 L1 结论落库（Monitor 真事件开闭 + SqliteSink + EventProgress）。"""
    image = _identity_image()
    task = L1Task(monitor.camera_id, monitor.run_id, fid, t_ms, image,
                  "patrol", [], 24, 16, monitor.zone_revision, False)
    monitor.apply_detection_result(
        L1Result(task, deepcopy(_DETECTIONS), "ok", None, ["person"], 0, 0),
        t_ms)
    monitor.step(image, to_gray(image), t_ms)
    conclusion = monitor.consume_conclusion()
    assert conclusion["accepted"]
    assert bridge.record_conclusion(monitor, conclusion)


def test_real_fact_chain_pool_cap_keeps_anchors(tmp_path):
    """真实事实链上的同一结论：池像素容量够 4 帧，入 5 帧 → 头尾保留。"""
    path = str(tmp_path / "events.db")
    sink = SqliteSink(path)
    monitor = Monitor({"id": "cam", "zones": [], "grid": {}}, None, [sink],
                      run_id="r1", detection_mode="async")
    monitor.timestamp_kind = "host_receive"
    bridge = EventProgress(path)
    frame_pixels = 16 * 24
    try:
        for fid in range(1, 7):
            _consume(monitor, bridge, fid, 1000.0 + fid * 100.0)
        object_id = monitor._object_id(1)
        assert object_id == "cam:r1:track:1"
        assert monitor._event_facts[1]["event_id"] == "cam:r1:event:1"

        pool = EventMaterialPool(binding_source=bridge,
                                 max_frames_per_event=8,
                                 max_total_pixels=frame_pixels * 4,
                                 max_total_bytes=frame_pixels * 3 * 8)
        observed = []
        for fid in range(1, 7):
            record = pool.observe(
                camera_id="cam", run_id="r1", config_version=0,
                window_key=("cam", "r1", 0, fid), window_id=fid,
                material_id=f"m{fid}",
                frames=[{"frame_id": fid,
                         "frame_bgr": np.full((16, 24, 3), fid, np.uint8),
                         "t_capture_ms": 1000.0 + fid * 100.0,
                         "timestamp_kind": "host_receive"}],
                object_ids=[object_id], frame_time_kind="host_receive",
                material_reason="latest")
            observed.append((fid, record))

        # 帧 1 发生在事件成立之前：事实链如实给 no_event_binding，不入池
        first = observed[0][1]
        assert first["status"] == "window_only"
        assert first["reason"] == "no_event_binding"
        for _fid, record in observed[1:]:
            assert record["status"] == "aggregated_allowed"
            assert record["refused"] == 0

        kept = _held_frames(pool)
        kept_ids = [row["frame_id"] for row in kept]
        assert len(kept) == 4
        assert kept_ids[0] == "2", "首帧（开始）不得被容量淘汰"
        assert kept_ids[-1] == "6", "末帧（最新）必须保留"
        assert kept_ids == ["2", "4", "5", "6"], "被淘汰的是中间帧 3"
        assert [row["role"] for row in kept] == [
            ROLE_START, ROLE_MIDDLE, ROLE_MIDDLE, ROLE_LATEST]

        snap = pool.snapshot()
        assert snap["counts"]["frames_evicted"] == 1
        eviction = snap["recent_evictions"][-1]
        assert eviction["reason"] == "pool_total_cap"
        assert eviction["frame_id"] == "3"
        assert eviction["role"] == ROLE_MIDDLE

        book = _assert_books_clean(pool)
        assert book["held_frames"] == 4
        assert book["held_pixels"] == frame_pixels * 4
        assert book["copy_count"] == 5, "帧 2..6 各复制一次"
    finally:
        bridge.close()
        sink.conn.close()
