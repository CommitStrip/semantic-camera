"""解法④第一版慢队列回看测试：纯逻辑、有界队列与 nvr_runtime 最小接线。

覆盖面（全部合成素材，不依赖相机/模型/真实资产；合成视频仅本文件用）：

1. ``should_reread`` 触发矩阵：present→absent 触发；同态不触发；
   有过程帧不触发；缺状态不触发；
2. ``RereadBudget``：定额内 True、超定额 False、按事件键隔离、线程安全；
3. ``plan_source_window``：均匀采样含首尾、duration 钳位、非法输入空表；
4. ``extract_frames``：cv2.VideoWriter 合成 2 秒片按秒定位取帧（不同秒
   不同字节）；文件缺失 → 全 None + "error"；
5. ``SlowRereadQueue``：submit 去重、队列满丢弃计数、on_done 在工作者
   线程拿到帧、失败原因经 job["extract_error"] 如实回传、on_done 异常
   不杀工作者、stop 收尾；
6. 接线冒烟（stub 依赖）：同事件只评估一次；L3 关闭时只存证据不触发
   描述；未触发只记内存计数；预算/无源片缺口入事件 payload。

跑法：python -m pytest tests/test_slow_reread.py -q
"""

from __future__ import annotations

import json
import os
import threading
import time

import numpy as np
import pytest

import scam.nvr_runtime as conv
from scam.event_store import EventStore
from scam.slow_reread import (
    QUEUE_MAXSIZE,
    RereadBudget,
    SlowRereadQueue,
    extract_frames,
    plan_source_window,
    second_key,
    should_reread,
)

FPS = 25
WIDTH, HEIGHT = 64, 48


# ---- 合成素材 ----

def _write_test_video(path, seconds=2.0):
    """逐帧颜色递变的合成 AVI（MJPG）：帧 i 像素随 i 递增，任意两帧
    内容不同——不同秒取帧的 JPEG 字节必然不同。写法与
    tests/test_source_frame_endpoints.py 同口径。"""
    import cv2
    total = int(FPS * seconds)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"),
                             FPS, (WIDTH, HEIGHT))
    assert writer.isOpened(), "VideoWriter 打不开（环境缺解码支持）"
    for i in range(total):
        value = np.uint8((i * 5) % 256)
        frame = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
        frame[:] = (value, np.uint8(255 - int(value)), value)
        writer.write(frame)
    writer.release()
    return total


@pytest.fixture()
def clip(tmp_path):
    path = tmp_path / "clip.avi"
    _write_test_video(path, seconds=2.0)
    return str(path)


def _jpeg_bytes(value=7):
    import cv2
    frame = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
    frame[:] = (np.uint8(value), np.uint8(255 - value), np.uint8(value))
    ok, buf = cv2.imencode(".jpg", frame)
    assert ok
    return buf.tobytes()


# ---- 1. should_reread 触发矩阵 ----

class TestShouldReread:
    def test_state_flip_without_process_triggers(self):
        assert should_reread(first_state="present", latest_state="absent",
                             middle_count=0) == (True,
                                                 "state_flip_without_process")

    def test_same_state_not_triggered(self):
        assert should_reread(first_state="present", latest_state="present",
                             middle_count=0) == (False, "same_state")

    def test_process_frames_present_not_triggered(self):
        assert should_reread(first_state="present", latest_state="absent",
                             middle_count=1) == (False, "has_process_frames")

    def test_missing_states_not_triggered(self):
        for first, latest in ((None, "absent"), ("present", None),
                              ("", "absent"), ("present", "  ")):
            assert should_reread(first_state=first, latest_state=latest,
                                 middle_count=0) == (False, "missing_states")

    def test_min_process_frames_is_tunable(self):
        # middle_count=1、阈值 2 → 过程帧仍不足，触发。
        assert should_reread(first_state="present", latest_state="absent",
                             middle_count=1,
                             min_process_frames=2)[0] is True

    def test_non_numeric_middle_count_is_conservative_zero(self):
        # 不是数字按 0 处理（宁多评估不漏），docstring 口径。
        assert should_reread(first_state="present", latest_state="absent",
                             middle_count="n/a")[0] is True


# ---- 2. RereadBudget ----

class TestRereadBudget:
    def test_within_quota_true_then_exhausted_false(self):
        budget = RereadBudget()
        assert budget.can_reread("e1") is True
        assert budget.consume("e1", 8) is True
        assert budget.can_reread("e1") is False
        assert budget.consume("e1", 1) is False
        assert budget.usage("e1") == {"rereads": 1, "frames": 8}

    def test_per_reread_frame_cap(self):
        budget = RereadBudget()
        assert budget.consume("e1", 9) is False     # 超单次帧数定额
        assert budget.usage("e1") == {"rereads": 0, "frames": 0}
        assert budget.consume("e1", 8) is True

    def test_event_keys_isolated(self):
        budget = RereadBudget()
        assert budget.consume("a", 3) is True
        assert budget.can_reread("a") is False
        assert budget.can_reread("b") is True
        assert budget.consume("b", 3) is True

    def test_thread_safety_quota_held(self):
        budget = RereadBudget(max_rereads_per_event=5)
        accepted = []
        lock = threading.Lock()

        def _worker():
            mine = 0
            for _ in range(20):
                if budget.consume("shared", 1):
                    mine += 1
            with lock:
                accepted.append(mine)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert sum(accepted) == 5
        assert budget.usage("shared")["rereads"] == 5


# ---- 3. plan_source_window ----

class TestPlanSourceWindow:
    def test_uniform_sampling_includes_endpoints(self):
        assert plan_source_window(0.0, 10.0, 5) == [0.0, 2.5, 5.0, 7.5, 10.0]

    def test_single_frame_returns_start(self):
        assert plan_source_window(3.0, 9.0, 1) == [3.0]

    def test_duration_clamps_end(self):
        assert plan_source_window(0, 10, 3, duration_s=6.0) == [0.0, 3.0, 6.0]

    def test_negative_start_clamped_to_zero(self):
        assert plan_source_window(-2, 4, 3) == [0.0, 2.0, 4.0]

    def test_invalid_inputs_return_empty(self):
        assert plan_source_window("abc", 5, 3) == []
        assert plan_source_window(0, 10, 0) == []
        assert plan_source_window(0, 10, None) == []


# ---- 4. extract_frames ----

class TestExtractFrames:
    def test_reads_distinct_frames_at_seconds(self, clip):
        result = extract_frames(clip, [0.0, 1.5])
        assert "error" not in result
        first = result[second_key(0.0)]
        mid = result[second_key(1.5)]
        assert isinstance(first, bytes) and isinstance(mid, bytes)
        assert first[:2] == b"\xff\xd8"          # JPEG magic
        assert first != mid                       # 不同秒不同字节

    def test_missing_file_reports_error_honestly(self, tmp_path):
        missing = str(tmp_path / "nope.avi")
        result = extract_frames(missing, [0.0, 1.0])
        assert result[second_key(0.0)] is None
        assert result[second_key(1.0)] is None
        assert result["error"] == "source_missing"

    def test_aligns_keys_with_second_key(self, clip):
        result = extract_frames(clip, [2.5])
        # 2.5s 超出 2 秒片长：如实 None（越界帧不伪造）。
        assert result[second_key(2.5)] is None


# ---- 5. SlowRereadQueue ----

class TestSlowRereadQueue:
    def test_submit_dedup_then_accept_after_completion(self):
        gate = threading.Event()
        calls = []

        def _slow_extract(path, seconds):
            gate.wait(timeout=5)
            calls.append(list(seconds))
            return {second_key(s): _jpeg_bytes() for s in seconds}

        q = SlowRereadQueue(extract_fn=_slow_extract)
        try:
            done = threading.Event()
            job = {"source_path": "x", "seconds": [0.0, 1.0],
                   "on_done": lambda frames: done.set()}
            assert q.submit("e1", job) is True
            assert q.submit("e1", {"source_path": "x", "seconds": [0.0],
                                   "on_done": None}) is False  # 去重
            assert q.stats()["duplicate"] == 1
            gate.set()
            assert done.wait(timeout=5)
            assert calls == [[0.0, 1.0]]
            # 完成后同一键可再次提交（无 pending）。
            assert q.submit("e1", {"source_path": "x", "seconds": [0.0],
                                   "on_done": None}) is True
        finally:
            q.stop()
        assert q.stats()["completed"] >= 1

    def test_queue_full_drops_and_counts(self):
        gate = threading.Event()

        def _slow_extract(path, seconds):
            gate.wait(timeout=5)
            return {}

        q = SlowRereadQueue(maxsize=1, extract_fn=_slow_extract)
        try:
            noop = {"source_path": "x", "seconds": [0.0], "on_done": None}
            assert q.submit("a", dict(noop)) is True     # 工作者处理中
            # 等工作者取走 a（队列腾空；a 被 gate 挡住不会完成）。
            deadline = time.monotonic() + 5
            while q._queue.qsize() > 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert q._queue.qsize() == 0
            assert q.submit("b", dict(noop)) is True     # 队列占位
            assert q.submit("c", dict(noop)) is False    # 满 → 丢弃
            assert q.stats()["dropped"] >= 1
            assert q.stats()["submitted"] >= 2
        finally:
            gate.set()
            q.stop()

    def test_on_done_receives_frames_in_worker_thread(self, clip):
        seen = {}

        def _on_done(frames):
            seen["frames"] = frames
            seen["thread"] = threading.get_ident()

        q = SlowRereadQueue()          # 真 extract_frames + 合成视频
        try:
            assert q.submit("ev", {"source_path": clip,
                                   "seconds": [0.0, 1.5],
                                   "on_done": _on_done}) is True
            deadline = time.monotonic() + 10
            while "frames" not in seen and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            q.stop()
        frames = seen.get("frames")
        assert frames is not None
        assert len(frames) == 2
        assert all(isinstance(f, bytes) and f[:2] == b"\xff\xd8"
                   for f in frames)
        assert frames[0] != frames[1]
        assert seen["thread"] != threading.get_ident()

    def test_extract_error_handed_back_on_job(self):
        def _failing_extract(path, seconds):
            return {second_key(s): None for s in seconds} | {
                "error": "source_unreadable"}

        seen = {}
        q = SlowRereadQueue(extract_fn=_failing_extract)
        try:
            job = {"source_path": "x", "seconds": [0.0],
                   "on_done": lambda frames: seen.setdefault("frames", frames)}
            assert q.submit("e1", job) is True
            deadline = time.monotonic() + 5
            while "frames" not in seen and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            q.stop()
        assert seen["frames"] == [None]
        assert job["extract_error"] == "source_unreadable"

    def test_on_done_exception_does_not_kill_worker(self):
        calls = []

        def _extract(path, seconds):
            calls.append(1)
            return {second_key(s): _jpeg_bytes() for s in seconds}

        q = SlowRereadQueue(extract_fn=_extract)

        def _boom(frames):
            raise RuntimeError("on_done 故障")

        try:
            assert q.submit("bad", {"source_path": "x", "seconds": [0.0],
                                    "on_done": _boom}) is True
            assert q.submit("good", {"source_path": "x", "seconds": [0.0],
                                     "on_done": lambda f: None}) is True
            deadline = time.monotonic() + 5
            while q.stats()["completed"] < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            q.stop()
        assert q.stats()["failed"] == 1
        assert q.stats()["completed"] == 2
        assert len(calls) == 2      # 工作者线程仍在处理后续任务

    def test_stop_rejects_new_submissions(self):
        q = SlowRereadQueue(extract_fn=lambda p, s: {})
        q.stop()
        assert q.submit("e1", {"source_path": "x", "seconds": [0.0],
                               "on_done": None}) is False
        assert q.stats()["dropped"] >= 1
        q.stop()                    # 幂等

    def test_default_queue_is_bounded(self):
        q = SlowRereadQueue(extract_fn=lambda p, s: {})
        try:
            assert q._queue.maxsize == QUEUE_MAXSIZE
        finally:
            q.stop()


# ---- 6. 接线冒烟（stub 依赖，不启动相机/模型） ----

class _UnderstandingStub:
    """理解链替身：只记录 submit 调用，绝不触发真描述。"""

    def __init__(self):
        self.calls = []

    def submit(self, event_id, frame_bgr, **kwargs):
        self.calls.append((event_id, kwargs.get("stage")))
        return True


def _wired_runtime(tmp_path, *, extract_fn=None, provider_enabled=False):
    """最小接线替身：真 EventStore + 真 RereadBudget/SlowRereadQueue，
    其余手工 stub（不构造完整 ConvergenceRuntime，不依赖相机）。"""
    runtime = conv.ConvergenceRuntime.__new__(conv.ConvergenceRuntime)
    runtime.store = EventStore(str(tmp_path / "events.db"))
    runtime._lock = threading.Lock()
    runtime._project_lock = threading.RLock()
    runtime._errors = []
    runtime._media_runs = {}
    runtime.understanding = _UnderstandingStub()
    runtime.understanding_enabled = provider_enabled
    runtime._reread_budget = RereadBudget()
    runtime._reread_queue = SlowRereadQueue(extract_fn=extract_fn)
    runtime._reread_seen = {}
    runtime._reread_skips = {}
    return runtime


def _insert_event(store, event_id="ev1", camera_id="cam1"):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, "run1", 1764633600.0, 1764633602.0,
         "open", "change", 1764633600.0, 1764633602.0))
    store.conn.commit()


def _reread_payload(store, event_id="ev1"):
    row = store.get_event(event_id)
    if row is None:
        return None
    try:
        return (json.loads(row["payload"] or "{}") or {}).get("reread")
    except (TypeError, ValueError):
        return None


def _wait_payload(store, event_id="ev1", timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        block = _reread_payload(store, event_id)
        if block is not None:
            return block
        time.sleep(0.02)
    return None


class TestWiringSmoke:
    def test_same_event_evaluated_once(self, tmp_path):
        calls = []

        def _extract(path, seconds):
            calls.append((path, list(seconds)))
            return {second_key(s): _jpeg_bytes() for s in seconds}

        runtime = _wired_runtime(tmp_path, extract_fn=_extract)
        try:
            for _ in range(3):      # 同事件重复触发评估，只受理一次
                runtime.maybe_enqueue_reread(
                    "ev1", "cam1", first_state="present",
                    latest_state="absent", middle_count=0,
                    source_path="/src/clip.avi", window=(0.0, 2.0))
            deadline = time.monotonic() + 5
            while not calls and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.1)
        finally:
            runtime._reread_queue.stop()
        assert len(calls) == 1      # 只评估（取帧）一次
        assert runtime._reread_budget.usage("ev1")["rereads"] == 1

    def test_l3_closed_saves_evidence_without_description(self, tmp_path,
                                                          clip):
        runtime = _wired_runtime(tmp_path, provider_enabled=False)
        _insert_event(runtime.store)
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path=clip, window=(0.0, 1.5))
            block = _wait_payload(runtime.store)
        finally:
            runtime._reread_queue.stop()
        assert block is not None, "回看结果未入事件 payload"
        assert block["status"] == "completed"
        assert block["trigger"] == "state_flip_without_process"
        assert "未确认" in block["unconfirmed"]
        # 证据：帧证据真落库并关联事件。
        evidence = runtime.store.evidence_of("ev1")
        assert evidence, "L3 关闭时回看帧必须仍作为事件证据保存"
        assert all(row["kind"] == "frame" for row in evidence)
        # L3 关闭：绝不触发描述（理解链一次都没被叫）。
        assert runtime.understanding.calls == []

    def test_l3_open_hands_frames_to_understanding_chain(self, tmp_path):
        # L3 开启时：同一证据面 + stage="reread" 交给现有理解链
        # （描述版本与旧版保留由理解链既有机制承担，这里只断言交棒）。
        runtime = _wired_runtime(tmp_path, provider_enabled=True)
        runtime._media_runs = {"cam1": {"anchor": 1764633600.0}}
        _insert_event(runtime.store)

        def _extract(path, seconds):
            # 每个请求秒都给一张不同内容的 JPEG（内容哈希各不相同）。
            return {second_key(s): _jpeg_bytes(3 + 11 * i)
                    for i, s in enumerate(seconds)}

        runtime._reread_queue.stop()
        runtime._reread_queue = SlowRereadQueue(extract_fn=_extract)
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path="/src/clip.avi",
                window=(0.0, 1.0))
            deadline = time.monotonic() + 5
            while not runtime.understanding.calls \
                    and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            runtime._reread_queue.stop()
        assert runtime.understanding.calls == [("ev1", "reread")]
        evidence = runtime.store.evidence_of("ev1")
        planned = plan_source_window(0.0, 1.0,
                                     runtime._reread_budget
                                     .max_frames_per_reread)
        assert len(evidence) == len(planned)     # 计划的每个采样秒都入证
        block = _reread_payload(runtime.store)
        assert block["status"] == "completed"

    def test_no_trigger_only_counts_in_memory(self, tmp_path):
        runtime = _wired_runtime(tmp_path, extract_fn=lambda p, s: {})
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="present",
                middle_count=0, source_path="/src/clip.avi",
                window=(0.0, 2.0))
        finally:
            runtime._reread_queue.stop()
        assert runtime._reread_skips == {"same_state": 1}
        assert runtime._reread_queue.stats()["submitted"] == 0
        assert _reread_payload(runtime.store) is None  # 未触发不写事件账

    def test_budget_exhausted_records_gap_in_payload(self, tmp_path):
        runtime = _wired_runtime(tmp_path, extract_fn=lambda p, s: {})
        _insert_event(runtime.store)
        assert runtime._reread_budget.consume("ev1", 1) is True  # 预先耗尽
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path="/src/clip.avi",
                window=(0.0, 2.0))
        finally:
            runtime._reread_queue.stop()
        block = _reread_payload(runtime.store)
        assert block is not None
        assert block["status"] == "skipped"
        assert block["reason"] == "budget_exhausted"
        assert "未确认" in block["unconfirmed"]

    def test_no_source_clip_records_gap_honestly(self, tmp_path):
        runtime = _wired_runtime(tmp_path, extract_fn=lambda p, s: {})
        _insert_event(runtime.store)
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path=None, window=(0.0, 2.0))
        finally:
            runtime._reread_queue.stop()
        block = _reread_payload(runtime.store)
        assert block is not None
        assert block["status"] == "skipped"
        assert block["reason"] == "no_source_clip"

    def test_extract_failure_records_unsaved_and_unconfirmed(
            self, tmp_path):
        def _failing_extract(path, seconds):
            return {second_key(s): None for s in seconds} | {
                "error": "source_missing"}

        runtime = _wired_runtime(tmp_path, extract_fn=_failing_extract)
        _insert_event(runtime.store)
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path="/gone/clip.avi",
                window=(0.0, 2.0))
            block = _wait_payload(runtime.store)
        finally:
            runtime._reread_queue.stop()
        assert block["status"] == "failed"
        assert block["unsaved_seconds"], "取不到的秒必须如实入账"
        assert "未确认" in block["unconfirmed"]
        assert runtime.store.evidence_of("ev1") == []   # 无帧不伪造证据

    def test_reread_exception_never_escapes(self, tmp_path):
        runtime = _wired_runtime(tmp_path, extract_fn=lambda p, s: {})
        # 非法 window（无 len）在评估路径里抛 TypeError：必须被吞掉并
        # 记入 _errors，绝不外泄到读帧线程。
        try:
            runtime.maybe_enqueue_reread(
                "ev1", "cam1", first_state="present", latest_state="absent",
                middle_count=0, source_path="/src/clip.avi", window=object())
        finally:
            runtime._reread_queue.stop()
        assert runtime._errors, "异常应被记录而不是外泄"
        assert all(e["stage"] == "slow-reread" for e in runtime._errors)
