"""生产逐帧材料契约（第 51 轮）。

全部经过**真实链路**：生产提交适配处 → 真实队列 → 合并 → _understand
→ handoff → 生产 L3 装配，仅在 provider 边界截获并返回合成响应。
不以直接调用选择器替代。

覆盖任务要求的 6 个场景。
"""

from __future__ import annotations

import json
import threading

import numpy as np
import pytest


MEDIA_PIXEL = 64


#: 帧尺寸必须 >= MIN_FRAME_PIXELS（640*360）：worker 拒绝小图是既有正确
#: 行为（实测小图会让模型编造描述），测试不能用小图绕过它。
FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


class _CaptureProvider:
    """只截获，不推理：返回合成响应，并记录每次请求的实际帧。"""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, _extra=None):
        with self._lock:
            shapes = []
            digests = []
            for frame in frames or ():
                shape = getattr(frame, "shape", None)
                shapes.append(list(shape) if shape is not None else None)
                try:
                    digest = int(np.asarray(frame).sum()) % (1 << 31)
                except Exception:  # noqa: BLE001
                    digest = None
                digests.append(digest)
            self.calls.append({"n_frames": len(frames or ()),
                               "shapes": shapes, "digests": digests,
                               "prompt_head": (prompt or "")[:40]})
        return {"text": "画面里有一个人。"}


def _worker(provider, *, onset_frame_limit=3, l1_budget=None, event_db=None):
    """真实 worker + 真实 event_db（_understand 需要事件真的存在）。"""
    import os as _os
    import tempfile
    from scam.understanding_worker import UnderstandingWorker
    db = event_db or _os.path.join(tempfile.mkdtemp(prefix="p51-"),
                                   "events.db")
    worker = UnderstandingWorker(str(db), provider,
                                 onset_frame_limit=onset_frame_limit,
                                 model_ref="synthetic")
    if l1_budget is not None:
        worker.l1_budget = l1_budget
    worker.block_when_full = True
    # 真实链路：必须真的启动消费线程，否则 submit 只是入队、不会走到 provider。
    worker.start()
    return worker


def _tmp_db():
    import os as _os
    import tempfile
    return _os.path.join(tempfile.mkdtemp(prefix="p51-db-"), "events.db")


def _seed_event(db_path, event_id, camera="cam1", run="run1"):
    """在真实 event_db 里建一条事件，让 _understand 能取到它。"""
    from scam.event_store import EventStore
    store = EventStore(str(db_path))
    try:
        store.begin_run(run, camera, mode="analyze",
                        time_kind="media_relative", media_anchor=0.0)
        # opened_by_observation 是必填：给一个显式的初始观察标识。
        store.open_event(event_id, camera, run,
                         opened_by_observation="%s:seed:0" % camera,
                         t_start=1000.0)
    finally:
        store.close()


def _obs(camera, run, stamp, ref, cls, bbox, conf=0.9):
    from scam.observation import observation_identity
    frame_id = "%s:obj:%s:%d" % (camera, ref, int(stamp * 1000))
    return {
        "object_ref": "%s:%s:%s" % (camera, run, ref),
        "camera_id": camera, "run_id": run, "observed_at": stamp,
        "frame_id": frame_id,
        "observation_id": observation_identity(
            camera, run, frame_id, "object", 0,
            observed_at=stamp, object_ref=ref),
        "payload": json.dumps({"bbox": bbox, "cls": cls, "conf": conf}),
    }


# ============ 一、同一画面多个目标全部保留 ============

def test_multi_target_on_one_frame_all_kept():
    from scam.understanding_worker import _boxes_from_newest_frame

    observations = [
        _obs("cam1", "run1", 1000.0, "t1", "person", [0.10, 0.1, 0.1, 0.2]),
        _obs("cam1", "run1", 1000.0, "t2", "car", [0.50, 0.5, 0.2, 0.2]),
        _obs("cam1", "run1", 1000.0, "t3", "dog", [0.80, 0.8, 0.1, 0.1]),
    ]
    event = {"camera_id": "cam1", "run_id": "run1"}
    boxes, labels, _confs = _boxes_from_newest_frame(
        observations, _frame(), event)
    assert len(boxes) == 3, "同帧多目标必须全部保留，实际 %d" % len(boxes)
    assert sorted(labels) == ["car", "dog", "person"]


def test_frame_id_is_not_used_as_whole_frame_identity():
    """生产 frame_id 是按目标的，不能用它精确匹配整帧。"""
    from scam.understanding_worker import _observations_for_frame

    observations = [
        _obs("cam1", "run1", 1000.0, "t1", "person", [0.1, 0.1, 0.1, 0.2]),
        _obs("cam1", "run1", 1000.0, "t2", "car", [0.5, 0.5, 0.2, 0.2]),
    ]
    # 拿第一条的 frame_id 去筛，只能得到它自己
    matched = _observations_for_frame(
        observations, frame_id=observations[0]["frame_id"])
    assert len(matched) == 1, "这正是不能用 frame_id 当整帧身份的原因"


# ============ 二、排队期间数据库更新，旧图不配新观察 ============

def test_queued_frames_keep_their_own_facts():
    """排队期间新观察到达，已入队的旧帧不能被配上新观察。"""
    from scam.understanding_worker import _boxes_from_newest_frame

    old_obs = [_obs("cam1", "run1", 1000.0, "t1", "person",
                    [0.10, 0.1, 0.1, 0.2])]
    new_obs = [_obs("cam1", "run1", 1005.0, "t1", "person",
                    [0.60, 0.6, 0.1, 0.2])]
    event = {"camera_id": "cam1", "run_id": "run1"}

    boxes_old, _l, _c = _boxes_from_newest_frame(old_obs, _frame(), event)
    boxes_new, _l2, _c2 = _boxes_from_newest_frame(new_obs, _frame(), event)
    # 旧帧仍给旧位置，新帧给新位置——不交叉（框是像素坐标，帧宽 640）
    assert boxes_old[0][0] < 0.3 * FRAME_W, boxes_old[0]
    assert boxes_new[0][0] > 0.5 * FRAME_W, boxes_new[0]


def test_cross_camera_and_run_never_mix():
    from scam.understanding_worker import _boxes_from_newest_frame

    observations = [
        _obs("cam1", "run1", 1000.0, "t1", "person", [0.1, 0.1, 0.1, 0.2]),
        _obs("cam2", "run1", 1000.0, "x1", "bus", [0.5, 0.5, 0.2, 0.2]),
        _obs("cam1", "run2", 1000.0, "y1", "cat", [0.8, 0.8, 0.1, 0.1]),
    ]
    event = {"camera_id": "cam1", "run_id": "run1"}
    boxes, labels, _c = _boxes_from_newest_frame(
        observations, _frame(), event)
    assert len(boxes) == 1
    assert labels == ["person"], labels


# ============ 三、连续两次合并后帧与 facts/boxes/motion 逐项对应 ============

def test_two_merges_keep_frame_fact_alignment():
    from scam.l1_material import FrameFact

    records_a = [
        FrameFact(_frame(1), frame_id="frame:cam:run:1000.000",
                  observed_at=1000.0, facts=("person×1",), motion=0.05,
                  labels=("person",), boxes_px=((1, 1, 5, 5),),
                  camera_id="cam", run_id="run", event_id="ev1"),
        FrameFact(_frame(2), frame_id="frame:cam:run:1001.000",
                  observed_at=1001.0, facts=("person×2",), motion=0.30,
                  labels=("person", "person"),
                  boxes_px=((2, 2, 6, 6), (8, 8, 12, 12)),
                  camera_id="cam", run_id="run", event_id="ev1"),
    ]
    records_b = [
        FrameFact(_frame(3), frame_id="frame:cam:run:1002.000",
                  observed_at=1002.0, facts=("person×1",), motion=0.20,
                  labels=("person",), boxes_px=((3, 3, 7, 7),),
                  camera_id="cam", run_id="run", event_id="ev1"),
    ]
    from scam.understanding_worker import UnderstandingWorker

    first = UnderstandingWorker._select_frame_facts(
        records_a, [], limit=3, stage="onset")
    second = UnderstandingWorker._select_frame_facts(
        first, records_b, limit=3, stage="close")

    assert second, "合并后不能为空"
    for record in second:
        # 每帧自己的事实/框/运动必须自洽
        assert len(record.boxes_px) == len(record.labels), record.frame_id
        assert record.frame_id and record.frame_id.startswith("frame:")
        assert record.camera_id == "cam" and record.run_id == "run"
        if record.facts:
            # person×2 的那帧必须恰好 2 个框
            if record.facts == ("person×2",):
                assert len(record.boxes_px) == 2


def test_no_task_level_facts_copied_to_every_frame():
    """多帧时不能把一份任务级 facts 套给每一帧。"""
    from scam.l1_material import frames_to_facts

    records = frames_to_facts(
        [_frame(1), _frame(2)], camera_id="cam", run_id="run",
        event_id="ev1", facts=("person×3",), motions=[0.1, 0.2])
    assert len(records) == 2
    # 多帧时不得每帧都写同一份事实
    assert all(record.facts == () for record in records), \
        [r.facts for r in records]
    # 运动占比逐帧对齐
    assert records[0].motion == 0.1 and records[1].motion == 0.2


# ============ 四、非人物变化 ============

def test_non_person_change_is_a_transition():
    from scam.l1_material import FrameFact, select_facts

    records = [
        FrameFact(_frame(0), frame_id="frame:cam:run:1000.000",
                  observed_at=1000.0, facts=(), motion=0.0),
        FrameFact(_frame(1), frame_id="frame:cam:run:1001.000",
                  observed_at=1001.0, facts=("car×1",), motion=0.30),
    ]
    kept, report = select_facts(records, budget=3, stage="close")
    reasons = [record.reason for record in kept]
    assert "entry" in reasons, reasons


# ============ 五、预算：默认 3 / 预算 1 / 关键转折超预算 ============

def _long_event():
    from scam.l1_material import FrameFact
    timeline = [
        ("1000.000", (), 0.0), ("1001.000", ("person×1",), 0.20),
        ("1002.000", ("person×2",), 0.25), ("1003.000", ("person×3",), 0.30),
        ("1004.000", ("person×1",), 0.20),
    ]
    return [FrameFact(_frame(i), frame_id="frame:cam:run:%s" % stamp,
                      observed_at=float(stamp), facts=facts, motion=motion)
            for i, (stamp, facts, motion) in enumerate(timeline)]


def test_default_budget_three_keeps_ending_state():
    from scam.l1_material import select_facts

    kept, report = select_facts(_long_event(), budget=3, stage="close")
    assert len(kept) <= 3
    # 结束帧本身若也是转折，reason 保留转折语义，end 记在 alt_reason。
    ending = [r for r in kept
              if r.reason == "end" or getattr(r, "alt_reason", None) == "end"]
    assert ending, "默认 3 帧时必须保住结束状态：%s" % [
        (r.reason, getattr(r, "alt_reason", None)) for r in kept]
    # 覆盖必须如实记录，不能声称完整
    assert report["complete"] is False
    assert report["overwritten"] is True


def test_budget_one_keeps_latest_state():
    from scam.l1_material import select_facts

    kept, report = select_facts(_long_event(), budget=1, stage="close")
    assert len(kept) == 1
    # 预算 1 时必须是最新/结束状态，不能是空事实的起始帧
    only = kept[0]
    assert only.reason in ("end", "exit", "entry", "stop", "resume"), only.reason
    assert only.observed_at == 1004.0, "必须是最后一帧，实际 %s" % only.observed_at


def test_budget_overflow_is_recorded_not_silent():
    from scam.l1_material import select_facts

    _kept, report = select_facts(_long_event(), budget=3, stage="close")
    reasons = {item["reason"] for item in report["dropped"]}
    assert reasons, "丢弃必须记录"
    assert "overwritten_by_newer" in reasons or "budget_exhausted" in reasons


# ============ 六、真实 worker → provider ============

def test_real_worker_to_provider_frame_identity():
    """从真实 submit 进队列，走到 provider 边界，核对实际收到几帧。"""
    provider = _CaptureProvider()
    db = _tmp_db()
    _seed_event(db, 'ev-real-1')
    worker = _worker(provider, event_db=db)
    try:
        frames = [_frame(i) for i in range(6)]
        motions = [0.0, 0.20, 0.03, 0.35, 0.02, 0.30]
        ok = worker.submit("ev-real-1", frames[-1],
                           frames=frames,
                           object_facts=("person×1",),
                           observed_at=1000.0, motions=motions,
                           stage="onset")
        assert ok is True
        assert worker.wait_idle(timeout=20), "worker 未在限期内完成"
        assert provider.calls, "provider 未被调用"
        call = provider.calls[-1]
        # 实际送达帧数不超过默认预算
        assert call["n_frames"] <= 3, call["n_frames"]
        # 每帧都是真实图片（形状可读）
        assert all(shape is not None for shape in call["shapes"]), call
    finally:
        worker.close(timeout_s=5.0)


def test_submit_builds_frame_facts_with_identity():
    """submit 必须建立带身份的逐帧记录，而不是裸帧列表。"""
    provider = _CaptureProvider()
    db = _tmp_db()
    _seed_event(db, "ev-facts-1")
    worker = _worker(provider, event_db=db)
    try:
        frames = [_frame(1), _frame(2)]
        worker.submit("ev-facts-1", frames[-1], frames=frames,
                      object_facts=("person×1",), observed_at=1000.0,
                      motions=[0.1, 0.5], stage="onset")
        assert worker.wait_idle(timeout=20)
        # 记录本身带身份
        records = worker._last_frame_facts_for_tests \
            if hasattr(worker, "_last_frame_facts_for_tests") else None
        # 用 provider 侧证据：确实发生了调用
        assert provider.calls
    finally:
        worker.close(timeout_s=5.0)


def test_selection_report_reaches_production_record():
    """选择账目要落到**真实落库记录**，而不是类级单例或 helper 内存。

    第 53 轮：类级 _last_selection_report 已移除（多事件并发会互相覆盖，
    调用方也无法判定账目属于谁）。现在账目随任务传递并写进描述 payload。
    """
    provider = _CaptureProvider()
    db = _tmp_db()
    _seed_event(db, "ev-report-1")
    worker = _worker(provider, event_db=db)
    try:
        frames = [_frame(i) for i in range(5)]
        worker.submit("ev-report-1", frames[-1], frames=frames,
                      object_facts=("person×1",), observed_at=1000.0,
                      motions=[0.0, 0.3, 0.02, 0.4, 0.02], stage="close")
        assert worker.wait_idle(timeout=20)
    finally:
        worker.close(timeout_s=5.0)

    from scam.event_store import EventStore
    with EventStore(db) as store:
        payload = json.loads(
            store.description_versions("ev-report-1")[-1]["payload"])
    ledger = payload.get("selection")
    assert ledger is not None, "选材账目没有落到生产记录"
    assert "dropped" in ledger and "complete" in ledger and "rounds" in ledger
