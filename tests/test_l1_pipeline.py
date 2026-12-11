"""l1_pipeline L1 中间层调度测试（合同 C-132 F2/F3：生命周期与失败分类）。

覆盖：加载阻塞不阻提交且槽容量恒 2N / 推理阻塞期间槽不增长 / 替换·合并·过期
策略逐计数 / 跨相机公平轮转 / 缓冲区污染隔离（字节比较）/ 结果槽替换与 TTL
过期 / ok·empty·model_unavailable·infer_failed 四态互斥 / close 常规路径
True+stopped+槽结果清空+线程退出+幂等 / close 超时 False+stop_incomplete+可
观测状态不清空+禁重启+解阻塞后自收敛 stopped / 关闭中返回不发布
（discarded_closing）与 closing·stopped 两态拒提交 / 六类失败分类矩阵（加载·
推理异常·迭代器中途异常·None·非 list 顶层·元素非法）/ C-132 新计数键
（rejected_closed·discarded_closing）/ close 幂等无线程泄漏。

C-133 增补（R3 外部停止同权 + T2 进展信号）：
- 外部 stop_event.set() 与 close 同权：worker 退出→终态 stopped（外部
  stop 路径也收敛）→submit 恒拒（rejected_closed）、无人消费队列不残留、
  禁重启；未启动即停止→stopped 且无 worker；阻塞推理中置 stop_event→
  close() 如实 stop_incomplete→解除后收敛 stopped、迟到结果不发布。
- oldest_unfinished_age_ms：空→None；槽内/在途任务年龄随时钟增长、
  新提交不重置；合并/替换按剩余未完结算；产出/过期出槽后→None。

C-132 合同修正：C-131 个别用例断言"close 后 submit 仍 True"属错误合同，
已改为"恒 False + rejected_closed 计数"（见
test_submit_policy_counters_and_patrol_rules 末段）。

同步全部用 Event + 条件轮询（步长 10ms，上限 5s），无长 sleep；
禁 subprocess / eval / f-string SQL / `..` 路径。
"""

import threading
import time

import numpy as np

from scam.l1_pipeline import L1Pipeline, L1Task

POLL_STEP_S = 0.01
WAIT_S = 5.0

DET = {"cls": "person", "conf": 0.9,
       "bbox": [0.1, 0.1, 0.2, 0.2], "cx": 0.2, "cy": 0.2}
STATUS_SET = {"ok", "empty", "model_unavailable", "infer_failed"}
COUNTER_KEYS = {
    "submitted", "merged_start", "replaced_latest", "patrol_skipped",
    "dropped_expired", "results_produced", "results_superseded",
    "ok", "empty", "model_unavailable", "infer_failed",
    "rejected_closed", "discarded_closing",
    "queued_ms_last", "queued_ms_max", "infer_ms_last", "infer_ms_max",
    # C154/M2（只增）：保护位容量 + 保护位接留 + 真正无法留存帧的显式丢弃
    "latest_protected_slots", "protected_retained", "dropped_oldest_latest",
}
# M2 之前的冻结计数键（原样保留：集合必须仍包含它们，只允许新增）
COUNTER_KEYS_BEFORE_M2 = {
    "submitted", "merged_start", "replaced_latest", "patrol_skipped",
    "dropped_expired", "results_produced", "results_superseded",
    "ok", "empty", "model_unavailable", "infer_failed",
    "rejected_closed", "discarded_closing",
    "queued_ms_last", "queued_ms_max", "infer_ms_last", "infer_ms_max",
}
# 相机快照在 M2 之前的冻结字段（原样保留，只允许新增）
CAMERA_FIELDS_BEFORE_M2 = ("pending", "in_flight", "last_status",
                           "last_detections", "last_result_age_ms")
LIFECYCLE_SET = {"running", "closing", "stop_incomplete", "stopped"}


# ---- 同步与构造辅助 ------------------------------------------------------

def wait_until(pred, timeout=WAIT_S):
    """条件轮询：满足即真；超时返回末次判定（不靠长 sleep）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(POLL_STEP_S)
    return bool(pred())


def wait_result(pipeline, camera_id, timeout=WAIT_S):
    """轮询取走该相机结果；超时返回 None。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = pipeline.take_result(camera_id)
        if res is not None:
            return res
        time.sleep(POLL_STEP_S)
    return None


def make_frame(value=7, w=8, h=6):
    """合成帧：整幅单一字节值（可作相机身份标记，也可字节比较）。"""
    return np.full((h, w, 3), value, dtype=np.uint8)


def make_task(cam="a", frame_id=1, reason="latest", value=7, frame=None):
    if frame is None:
        frame = make_frame(value)
    return L1Task(camera_id=cam, run_id="r1", frame_id=frame_id,
                  t_capture_ms=1000.0 * frame_id, frame_bgr=frame,
                  reason=reason,
                  change_boxes=([[0, 0, 4, 4]] if reason == "change_start" else []),
                  gate_w=8, gate_h=6, config_version=1, prev_available=True)


class StubDetector:
    """具备 .detect(frame)->dets 与 .classes 的最小检测器；hook 可阻塞/记录。"""

    def __init__(self, dets=None, hook=None, classes=("person", "car")):
        self.classes = list(classes)
        self._dets = list(dets) if dets is not None else []
        self._hook = hook

    def detect(self, frame_bgr):
        if self._hook is not None:
            self._hook(frame_bgr)
        return list(self._dets)


class ScriptedDetector:
    """按调用次序回放各次 detect 的返回（末次重复）；用于 ok→empty 序列。"""

    def __init__(self, dets_per_call, classes=("person", "car")):
        self.classes = list(classes)
        self._calls = list(dets_per_call)
        self._i = 0
        self._lock = threading.Lock()

    def detect(self, frame_bgr):
        with self._lock:
            i = min(self._i, len(self._calls) - 1)
            self._i += 1
        dets = self._calls[i]
        return list(dets) if dets else []


def blocking_hook(events):
    """第 i 次 detect 阻塞在第 i 个 Event 上：逐调用精确放行，杜绝结果槽竞速。"""
    lock = threading.Lock()
    state = {"i": 0}

    def hook(frame_bgr):
        with lock:
            i = state["i"]
            state["i"] = i + 1
        assert events[i].wait(WAIT_S), "detect 阻塞点未被测试放行"

    return hook


# ---- 加载阻塞 ------------------------------------------------------------

def test_load_block_does_not_block_submit_and_capacity_constant():
    """加载阻塞期间 submit 即返、槽容量恒 2N；释放后产出且保留最早变化帧。"""
    gate = threading.Event()
    releases = [threading.Event() for _ in range(3)]
    calls = []

    def factory():
        calls.append(1)
        assert gate.wait(WAIT_S), "worker 不应在加载期放弃工厂调用"
        return StubDetector(dets=[DET], hook=blocking_hook(releases))

    p = L1Pipeline(factory, stop_event=threading.Event())
    try:
        p.start()
        t0 = time.monotonic()
        assert p.submit(make_task("a", frame_id=1, reason="change_start")) is True
        assert time.monotonic() - t0 < 2.0, "submit 被检测器加载阻塞"
        # 等任务离槽、worker 停在工厂内：此后 change_start 槽为空，计数确定
        assert wait_until(lambda: p.snapshot()["cameras"]["a"]["in_flight"])
        assert p.snapshot()["state"] == "loading"
        for i in range(2, 12):          # 加载阻塞期洪灌：容量必须恒为 2N（N=1）
            p.submit(make_task("a", frame_id=i, reason="change_start"))
            p.submit(make_task("a", frame_id=i, reason="latest"))
        snap = p.snapshot()
        assert snap["cameras"]["a"]["pending"] == 2
        c = snap["counters"]
        assert c["submitted"] == 12 and c["merged_start"] == 9
        assert c["replaced_latest"] == 9 and c["results_produced"] == 0
        gate.set()
        releases[0].set()               # 放行第一帧（worker 随后停在下一阻塞点）
        res1 = wait_result(p, "a")
        assert res1 is not None and res1.status == "ok"
        assert res1.frame_id == 1, "必须优先消费最早的 change_start 帧"
        releases[1].set()
        res2 = wait_result(p, "a")
        assert res2 is not None and res2.frame_id == 2
        releases[2].set()
        res3 = wait_result(p, "a")
        assert res3 is not None and res3.frame_id == 11
        assert calls == [1], "工厂只应被调用一次"
        snap = p.snapshot()
        assert snap["state"] == "ready" and snap["classes"] == ["person", "car"]
    finally:
        gate.set()
        for e in releases:
            e.set()
        p.close()


# ---- 推理阻塞 ------------------------------------------------------------

def test_infer_block_slots_bounded_and_stop_joins_clean():
    """推理阻塞期间槽不增长；stop 后 join 干净、无线程泄漏。"""
    releases = [threading.Event(), threading.Event()]

    p = L1Pipeline(lambda: StubDetector(hook=blocking_hook(releases)),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        assert p.submit(make_task("a", frame_id=1, reason="change_start")) is True
        assert wait_until(lambda: p.snapshot()["cameras"]["a"]["in_flight"])
        for i in range(2, 12):          # 推理阻塞期洪灌：槽不得增长
            assert p.submit(make_task("a", frame_id=i, reason="latest")) is True
        snap = p.snapshot()
        assert snap["cameras"]["a"]["pending"] == 1
        assert snap["cameras"]["a"]["in_flight"] is True
        c = snap["counters"]
        assert c["submitted"] == 11 and c["replaced_latest"] == 9
        assert c["merged_start"] == 0 and c["results_produced"] == 0
        releases[0].set()               # 放行第一帧；worker 停在第 2 个阻塞点
        res = wait_result(p, "a")
        assert res is not None and res.frame_id == 1
        releases[1].set()
        res2 = wait_result(p, "a")
        assert res2 is not None and res2.frame_id == 11
        p.stop_event.set()              # stop 后 worker 应自行退出
    finally:
        for e in releases:
            e.set()
        assert p.close() is True
    assert not p._thread.is_alive()
    assert not any(t.name == "scam-l1" for t in threading.enumerate())
    assert p.take_result("a") is None


# ---- 替换 / 合并 / patrol 策略（不起 worker，计数确定性） ------------------

def test_submit_policy_counters_and_patrol_rules():
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    try:
        assert p.submit(make_task("a", frame_id=1, reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=2, reason="change_start")) is False
        assert p.submit(make_task("a", frame_id=3, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=4, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=5, reason="patrol")) is False
        c = p.snapshot()["counters"]
        assert c["submitted"] == 3
        assert c["merged_start"] == 1
        assert c["replaced_latest"] == 1
        assert c["patrol_skipped"] == 1
        assert p.has_pending("a") is True
        assert p.has_pending("b") is False
    finally:
        assert p.close() is True        # 未 start 过也成立（无 worker 可等）
    assert p.has_pending("a") is False          # close 清空槽、释放帧引用
    assert p.take_result("a") is None
    # C-132 修正（原 C-131 断言 submit 为 True 属错误合同）：关闭后恒拒
    assert p.submit(make_task("a", frame_id=6, reason="patrol")) is False
    c = p.snapshot()["counters"]
    assert c["patrol_skipped"] == 1 and c["submitted"] == 3
    assert c["rejected_closed"] == 1


def test_snapshot_structure_initial_and_after_submit():
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event(),
                   model_name="nanodet-plus")
    try:
        snap = p.snapshot()
        assert snap["state"] == "idle"
        assert snap["lifecycle"] == "running"
        assert snap["model"] == "nanodet-plus"
        assert snap["classes"] == []
        assert snap["cameras"] == {}
        assert set(snap["counters"]) == COUNTER_KEYS
        # M2 之前的冻结计数键必须仍全部在位（只允许新增，不允许改名/删除）
        assert COUNTER_KEYS_BEFORE_M2 <= set(snap["counters"])
        assert all(v == 0 for v in snap["counters"].values())
        assert p.submit(make_task("a", frame_id=1, reason="patrol")) is True
        cam = p.snapshot()["cameras"]["a"]
        # M2 之前的冻结字段必须原样保留
        assert tuple(cam) == CAMERA_FIELDS_BEFORE_M2 + (
            "material_tasks", "dispositions")
        assert {k: cam[k] for k in CAMERA_FIELDS_BEFORE_M2} == {
            "pending": 1, "in_flight": False, "last_status": None,
            "last_detections": None, "last_result_age_ms": None}
        # C154/M2 新增字段：逐槽身份（帧号/原因/提交时刻/持有字节）与终态账
        tasks = cam["material_tasks"]
        assert tasks["change_start"] is None
        assert tasks["latest"]["frame_id"] == 1
        assert tasks["latest"]["reason"] == "patrol"
        assert tasks["latest"]["bytes"] == 8 * 6 * 3
        assert tasks["protected_latest"] is None
        assert tasks["pending_latest"] == 1
        assert tasks["held_bytes"] == 8 * 6 * 3
        assert cam["dispositions"] == {}
    finally:
        p.close()


# ---- 跨相机公平轮转 --------------------------------------------------------

def test_two_camera_fair_rotation():
    events = [threading.Event() for _ in range(4)]
    served = []
    lock = threading.Lock()
    state = {"i": 0}

    def hook(frame_bgr):
        with lock:
            served.append(int(frame_bgr[0, 0, 0]))   # 帧字节值即相机身份
            i = state["i"]
            state["i"] = i + 1
        events[i].wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, value=1))
        p.submit(make_task("b", frame_id=1, value=2))
        assert wait_until(lambda: list(served) == [1])
        events[0].set()
        assert wait_until(lambda: list(served) == [1, 2])
        p.submit(make_task("a", frame_id=2, value=1))
        p.submit(make_task("b", frame_id=2, value=2))
        events[1].set()
        assert wait_until(lambda: list(served) == [1, 2, 1])
        events[2].set()
        assert wait_until(lambda: list(served) == [1, 2, 1, 2])
        events[3].set()
        assert wait_until(
            lambda: p.snapshot()["counters"]["results_produced"] == 4)
        ra = p.take_result("a")
        rb = p.take_result("b")
        assert ra is not None and rb is not None
        assert (ra.frame_id, rb.frame_id) == (2, 2)
        assert int(ra.frame_bgr[0, 0, 0]) == 1
        assert int(rb.frame_bgr[0, 0, 0]) == 2
        c = p.snapshot()["counters"]
        assert c["empty"] == 4 and c["results_superseded"] == 2
    finally:
        for e in events:
            e.set()
        p.close()


# ---- 缓冲区污染隔离 --------------------------------------------------------

def test_buffer_pollution_isolation():
    """提交后原地改写源头缓冲，结果帧字节必须与提交时刻完全一致。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        original = make_frame(value=7)
        task = make_task("a", frame_id=1, frame=original.copy())  # sink 侧提交即复制
        pristine = task.frame_bgr.tobytes()
        assert p.submit(task) is True
        original[:] = 255                       # 提交后原地污染源头缓冲
        assert entered.wait(WAIT_S)
        release.set()
        res = wait_result(p, "a")
        assert res is not None
        assert res.frame_bgr.tobytes() == pristine, "结果帧被源头缓冲污染"
    finally:
        release.set()
        p.close()


# ---- 结果槽替换与 TTL 过期 --------------------------------------------------

def test_result_slot_replacement():
    releases = [threading.Event(), threading.Event()]
    calls = {"n": 0}
    lock = threading.Lock()

    def hook(frame_bgr):
        with lock:
            i = calls["n"]
            calls["n"] = i + 1
        releases[i].wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1))
        assert wait_until(lambda: p.snapshot()["cameras"]["a"]["in_flight"])
        p.submit(make_task("a", frame_id=2))
        releases[0].set()
        releases[1].set()               # 期间不取走结果1 → 结果2 落槽即替换
        res = wait_result(p, "a")
        assert res is not None and res.frame_id == 2
        assert p.take_result("a") is None
        c = p.snapshot()["counters"]
        assert c["results_produced"] == 2 and c["results_superseded"] == 1
    finally:
        for e in releases:
            e.set()
        p.close()


def test_task_ttl_expiry_drops_pending():
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(),
                   task_ttl_s=0.05, poll_timeout_s=0.02)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        assert entered.wait(WAIT_S)     # worker 忙于第一帧
        task = make_task("a", frame_id=2, reason="latest")
        task.t_submit_mono_ms -= (p.task_ttl_s * 1000.0 + 500.0)  # 回拨制造过期
        assert p.submit(task) is True
        release.set()
        res = wait_result(p, "a")
        assert res is not None and res.frame_id == 1
        assert wait_until(
            lambda: p.snapshot()["counters"]["dropped_expired"] == 1)
        assert p.has_pending("a") is False
        assert p.snapshot()["cameras"]["a"]["pending"] == 0
    finally:
        release.set()
        p.close()


# ---- 四态互斥：ok / empty / model_unavailable / infer_failed --------------

def test_status_ok_and_empty_mutually_exclusive():
    det = ScriptedDetector([[DET], []])
    p = L1Pipeline(lambda: det, stop_event=threading.Event())
    try:
        p.start()
        p.submit(make_task("a", frame_id=1))
        res = wait_result(p, "a")
        assert res.status == "ok" and res.error_code is None
        assert res.status in STATUS_SET and (res.error_code is None) == (
            res.status in ("ok", "empty"))
        assert len(res.detections) == 1
        assert set(res.detections[0]) == {"cls", "conf", "bbox", "cx", "cy"}
        assert res.classes == ["person", "car"]
        assert res.queued_ms >= 0.0 and res.infer_ms >= 0.0
        assert res.frame_bgr.shape == (6, 8, 3)
        p.submit(make_task("a", frame_id=2))
        res2 = wait_result(p, "a")
        assert res2.status == "empty" and res2.detections == []
        assert res2.error_code is None
    finally:
        p.close()
    c = p.snapshot()["counters"]
    assert c["ok"] == 1 and c["empty"] == 1
    assert c["model_unavailable"] == 0 and c["infer_failed"] == 0


def test_status_model_unavailable_and_load_backoff_retry():
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("first load fails")
        return StubDetector(dets=[DET])

    p = L1Pipeline(factory, stop_event=threading.Event(),
                   load_backoff_s=0.3, poll_timeout_s=0.02)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1))
        r1 = wait_result(p, "a")
        assert r1.status == "model_unavailable"
        assert r1.error_code == "detector_load_failed"
        assert r1.detections == []
        p.submit(make_task("a", frame_id=2))
        r2 = wait_result(p, "a")
        assert r2.status == "model_unavailable"  # backoff 窗口内直接产出，不堆积
        assert calls["n"] == 1, "backoff 窗口内不应重试工厂"
        assert p.snapshot()["state"] == "model_unavailable"
        time.sleep(0.4)                  # 等 backoff（0.3s）过期
        p.submit(make_task("a", frame_id=3))
        r3 = wait_result(p, "a")
        assert r3.status == "ok" and calls["n"] == 2, "backoff 后应重试工厂"
        assert p.snapshot()["state"] == "ready"
    finally:
        p.close()
    c = p.snapshot()["counters"]
    assert c["model_unavailable"] == 2 and c["ok"] == 1


def test_status_infer_failed_isolated():
    class BoomDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            raise RuntimeError("infer boom")

    p = L1Pipeline(lambda: BoomDetector(), stop_event=threading.Event())
    try:
        p.start()
        p.submit(make_task("a", frame_id=1))
        res = wait_result(p, "a")
        assert res.status == "infer_failed"
        assert res.error_code == "detector_infer_failed"
        assert res.detections == []
        assert p.snapshot()["state"] == "ready"   # 推理失败不影响模型就绪态
    finally:
        p.close()
    c = p.snapshot()["counters"]
    assert c["infer_failed"] == 1 and c["ok"] == 0 and c["empty"] == 0


def test_unprocessed_task_visible_and_result_absent():
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        p.submit(make_task("a", frame_id=2, reason="latest"))   # 排队在槽内
        assert entered.wait(WAIT_S)
        cam = p.snapshot()["cameras"]["a"]
        assert cam["pending"] == 1 and cam["in_flight"] is True
        assert cam["last_status"] is None and cam["last_result_age_ms"] is None
        assert p.take_result("a") is None        # 未处理 → 无结果
        assert p.has_pending("a") is True
    finally:
        release.set()
        p.close()
    assert p.snapshot()["lifecycle"] == "stopped"
    assert p.snapshot()["cameras"] == {}     # close 已清空槽（帧引用释放）


# ---- close 常规路径（C-132 F2）---------------------------------------------

def test_close_normal_path_stopped_clears_and_idempotent():
    """常规 close：True + lifecycle=stopped + 未消费结果一并清空 + 幂等。"""
    p = L1Pipeline(lambda: StubDetector(dets=[DET]),
                   stop_event=threading.Event())
    p.start()
    assert any(t.name == "scam-l1" for t in threading.enumerate())
    assert p.submit(make_task("a", frame_id=1)) is True
    res = wait_result(p, "a")
    assert res is not None and res.status == "ok"
    assert p.submit(make_task("a", frame_id=2)) is True
    assert wait_until(
        lambda: p.snapshot()["counters"]["results_produced"] == 2)  # 不消费
    assert p.close(timeout_s=2.0) is True
    snap = p.snapshot()
    assert snap["lifecycle"] == "stopped"
    assert snap["cameras"] == {}                 # 槽与未取走的结果已清空
    assert p.take_result("a") is None
    assert p.has_pending("a") is False
    assert not p._thread.is_alive()
    assert p.close() is True                     # 幂等，仍 True
    assert p.snapshot()["lifecycle"] == "stopped"
    assert p.submit(make_task("a", frame_id=3)) is False   # stopped 态恒拒
    c = p.snapshot()["counters"]
    assert c["results_produced"] == 2
    assert c["rejected_closed"] == 1 and c["submitted"] == 2
    assert not any(t.name == "scam-l1" for t in threading.enumerate())


def test_close_timeout_stop_incomplete_observable_then_converges():
    """推理阻塞时 close 超时：False + stop_incomplete + 状态不清空 + 禁重启；
    先 close 后放行，worker 真实退出后自收敛 stopped、资源清空、无线程泄漏。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(dets=[DET], hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        assert p.submit(make_task("a", frame_id=1)) is True
        assert entered.wait(WAIT_S)              # worker 已停在 detect 内部
        assert p.close(timeout_s=0.3) is False   # 推理未返回 → 超时
        snap = p.snapshot()
        assert snap["lifecycle"] == "stop_incomplete"
        assert snap["cameras"]["a"]["in_flight"] is True  # 可观测状态不被清空
        try:
            p.start()
            raise AssertionError("stop_incomplete 后 start 应抛 RuntimeError")
        except RuntimeError:
            pass
        assert p.submit(make_task("a", frame_id=2)) is False
        assert p.snapshot()["counters"]["rejected_closed"] == 1
        release.set()                   # 顺序约束：必须先 close 再解除阻塞
        assert wait_until(lambda: p.snapshot()["lifecycle"] == "stopped")
        snap = p.snapshot()
        assert snap["cameras"] == {}             # 收敛后槽/结果已真实清空
        assert p.take_result("a") is None
        c = snap["counters"]
        assert c["discarded_closing"] == 1 and c["ok"] == 0
        assert p.close() is True                 # 二次 close 确认收敛
        try:
            p.start()
            raise AssertionError("stopped 后 start 应抛 RuntimeError")
        except RuntimeError:
            pass
    finally:
        release.set()
        p.close()
    assert not p._thread.is_alive()
    assert not any(t.name == "scam-l1" for t in threading.enumerate())


def test_close_discards_result_and_rejects_in_closing_and_stopped():
    """关闭中 detect 返回不发布（discarded_closing+1、结果槽无新结果）；
    rejected_closed 在 closing 与 stopped 两态下都拒。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(dets=[DET], hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    done = []
    try:
        p.start()
        assert p.submit(make_task("a", frame_id=1)) is True
        assert entered.wait(WAIT_S)              # worker 已停在 detect 内部
        closer = threading.Thread(
            target=lambda: done.append(p.close(timeout_s=WAIT_S)), daemon=True)
        closer.start()
        assert wait_until(lambda: p.snapshot()["lifecycle"] == "closing")
        assert p.snapshot()["cameras"]["a"]["in_flight"] is True
        assert p.submit(make_task("a", frame_id=2)) is False   # closing 态拒
        assert p.snapshot()["counters"]["rejected_closed"] == 1
        release.set()                   # detect 返回，但关闭请求已受理
        closer.join(WAIT_S)
        assert done == [True]
        snap = p.snapshot()
        assert snap["lifecycle"] == "stopped"
        assert p.take_result("a") is None        # 结果槽无新结果
        c = snap["counters"]
        assert c["discarded_closing"] == 1 and c["ok"] == 0
        assert c["results_produced"] == 0
        assert p.submit(make_task("a", frame_id=3)) is False   # stopped 态拒
        assert p.snapshot()["counters"]["rejected_closed"] == 2
    finally:
        release.set()
        p.close()
    assert not p._thread.is_alive()


# ---- R3：外部 stop_event 与 close 同权（C-133）-----------------------------

def test_external_stop_event_converges_stopped_and_rejects():
    """外部停止路径：worker 真实退出→终态 stopped（不只 close 路径收敛）、
    无人消费队列不残留、submit 恒拒（rejected_closed）、close 幂等、禁重启。"""
    p = L1Pipeline(lambda: StubDetector(dets=[DET]),
                   stop_event=threading.Event())
    p.start()
    assert any(t.name == "scam-l1" for t in threading.enumerate())
    assert p.submit(make_task("a", frame_id=1)) is True
    res = wait_result(p, "a")
    assert res is not None and res.status == "ok"
    p.stop_event.set()
    assert wait_until(lambda: p.snapshot()["lifecycle"] == "stopped")
    assert not p._thread.is_alive()
    assert not any(t.name == "scam-l1" for t in threading.enumerate())
    snap = p.snapshot()
    assert snap["cameras"] == {}            # 槽/结果已随 worker 退出清空
    assert p.take_result("a") is None and p.has_pending("a") is False
    for i in range(3):                      # 此后 submit 恒拒（统一码）
        assert p.submit(make_task("a", frame_id=10 + i)) is False
    c = p.snapshot()["counters"]
    assert c["rejected_closed"] == 3 and c["submitted"] == 1
    assert c["ok"] == 1 and c["results_produced"] == 1
    assert p.close() is True                # 幂等：再 close 仍 True/stopped
    assert p.snapshot()["lifecycle"] == "stopped"
    assert p.submit(make_task("a", frame_id=20)) is False
    assert p.snapshot()["counters"]["rejected_closed"] == 4
    try:
        p.start()
        raise AssertionError("已终止实例 start 应抛 RuntimeError")
    except RuntimeError:
        pass


def test_stop_event_before_start_stopped_without_worker():
    """未启动即外部停止：submit 拒、lifecycle=stopped、无 worker 残留。"""
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    p.stop_event.set()
    assert p.submit(make_task("a", frame_id=1)) is False
    snap = p.snapshot()
    assert snap["lifecycle"] == "stopped"
    c = snap["counters"]
    assert c["rejected_closed"] == 1 and c["submitted"] == 0
    assert snap["cameras"] == {}            # 从未入槽
    # M2：拒收终态照样留痕，但**不建相机槽**（不冒充"有在槽任务"）
    assert snap["refused_dispositions"] == {"rejected_closed": 1}
    assert not any(t.name == "scam-l1" for t in threading.enumerate())
    assert p.oldest_unfinished_age_ms("a") is None
    assert p.close() is True                # 之后再 close 幂等收敛
    assert p.snapshot()["lifecycle"] == "stopped"
    try:
        p.start()
        raise AssertionError("stop 后 start 应抛 RuntimeError")
    except RuntimeError:
        pass


def test_external_stop_during_infer_stop_incomplete_then_converge():
    """阻塞推理中置 stop_event：close() 如实判 stop_incomplete、在途任务
    可观测不被隐藏；解除后 worker 退出、迟到结果不得成为有效结果、收敛
    stopped。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(dets=[DET], hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        assert p.submit(make_task("a", frame_id=1)) is True
        assert entered.wait(WAIT_S)              # worker 已停在 detect 内部
        assert p.snapshot()["cameras"]["a"]["in_flight"] is True
        p.stop_event.set()                       # 外部停止（推理仍阻塞）
        assert p.submit(make_task("a", frame_id=2)) is False  # 立即恒拒
        assert p.snapshot()["counters"]["rejected_closed"] == 1
        assert p.close(timeout_s=0.3) is False   # 推理未返回 → 超时
        snap = p.snapshot()
        assert snap["lifecycle"] == "stop_incomplete"
        assert snap["cameras"]["a"]["in_flight"] is True   # 不被隐藏
        assert p.oldest_unfinished_age_ms("a") is not None  # 在途仍可观测
        try:
            p.start()
            raise AssertionError("stop_incomplete 后 start 应抛 RuntimeError")
        except RuntimeError:
            pass
        release.set()
        assert wait_until(lambda: p.snapshot()["lifecycle"] == "stopped")
        snap = p.snapshot()
        assert snap["cameras"] == {}             # 收敛后槽/结果真实清空
        assert p.take_result("a") is None        # 迟到结果未发布
        c = snap["counters"]
        assert c["discarded_closing"] == 1 and c["ok"] == 0
        assert c["results_produced"] == 0
        assert p.close() is True
    finally:
        release.set()
        p.close()
    assert not p._thread.is_alive()
    assert not any(t.name == "scam-l1" for t in threading.enumerate())


# ---- T2：进展信号 oldest_unfinished_age_ms（C-133）--------------------------

def test_oldest_unfinished_age_none_when_empty_and_grows_in_slot():
    """空→None；槽内任务年龄随时钟增长；出槽（close 清空）后→None。"""
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    try:
        assert p.oldest_unfinished_age_ms("a") is None
        assert p.oldest_unfinished_age_ms("never_seen") is None
        p.submit(make_task("a", frame_id=1, reason="latest"))
        age1 = p.oldest_unfinished_age_ms("a")
        assert age1 is not None and age1 < 50.0
        time.sleep(0.08)
        age2 = p.oldest_unfinished_age_ms("a")
        assert age2 is not None and age2 >= age1 + 60.0, "年龄应随时钟增长"
        assert age2 < 2000.0, "年龄量级应为真实流逝时间"
        assert p.close() is True        # 未启动也无 worker，直接收敛
        assert p.oldest_unfinished_age_ms("a") is None   # 出槽即不算
    finally:
        p.close()


def test_oldest_unfinished_age_merge_and_replace_settlement():
    """合并（拒收）任务不计年龄、不重置锚定；替换后按剩余未完结算。"""
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    try:
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        age_cs = p.oldest_unfinished_age_ms("a")
        assert age_cs is not None and age_cs < 50.0
        time.sleep(0.08)
        # 合并：第二个 change_start 被拒——不入槽、不得重置最老年龄
        assert p.submit(
            make_task("a", frame_id=2, reason="change_start")) is False
        c = p.snapshot()["counters"]
        assert c["merged_start"] == 1 and c["submitted"] == 1
        age_after_merge = p.oldest_unfinished_age_ms("a")
        assert age_after_merge >= age_cs + 60.0, "被拒任务不得重置最老年龄"
        # 替换（另一相机隔离验证）：旧 latest 出槽，年龄按新任务重算
        p.submit(make_task("b", frame_id=1, reason="latest"))
        time.sleep(0.08)
        age_b1 = p.oldest_unfinished_age_ms("b")
        assert age_b1 is not None and age_b1 >= 60.0
        assert p.submit(make_task("b", frame_id=2, reason="latest")) is True
        age_b2 = p.oldest_unfinished_age_ms("b")
        assert age_b2 is not None and age_b2 < 50.0, "替换后按剩余未完结算"
    finally:
        p.close()


def test_oldest_unfinished_age_inflight_grows_and_cleared_after_production():
    """在途（推理中）任务计入年龄且持续增长；持续提交不重置；产出后→None。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        assert entered.wait(WAIT_S)      # 任务在途：change_start 槽已空
        assert p.snapshot()["cameras"]["a"]["pending"] == 0
        age1 = p.oldest_unfinished_age_ms("a")
        assert age1 is not None, "在途任务必须计入未完结"
        time.sleep(0.08)
        age2 = p.oldest_unfinished_age_ms("a")
        assert age2 >= age1 + 60.0, "在途年龄应随时钟增长"
        for i in range(2, 7):            # 持续提交（latest 替换）不重置
            assert p.submit(make_task("a", frame_id=i, reason="latest")) is True
        time.sleep(0.02)
        age3 = p.oldest_unfinished_age_ms("a")
        assert age3 >= age2, "新提交不得重置进展计时"
        release.set()
        # 全部产出后：无未完结任务（已产出结果不算）
        assert wait_until(lambda: p.oldest_unfinished_age_ms("a") is None)
        assert wait_until(
            lambda: p.snapshot()["counters"]["results_produced"] == 2)
        res = wait_result(p, "a")
        assert res is not None and res.frame_id == 6   # 保留最新 latest
        assert p.oldest_unfinished_age_ms("a") is None
    finally:
        release.set()
        p.close()
    assert p.oldest_unfinished_age_ms("a") is None


def test_oldest_unfinished_age_excludes_finished_and_expired():
    """过期任务以出槽为准：未清理时仍算（物理在槽），TTL 清理后→None。"""
    release = threading.Event()
    entered = threading.Event()

    def hook(frame_bgr):
        entered.set()
        assert release.wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(),
                   task_ttl_s=0.05, poll_timeout_s=0.02)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        assert entered.wait(WAIT_S)
        # 回拨制造过期：尚未被 _next_task 清理=仍在槽内=未完结，照实计入
        task = make_task("a", frame_id=2, reason="latest")
        task.t_submit_mono_ms -= (p.task_ttl_s * 1000.0 + 500.0)
        assert p.submit(task) is True
        age = p.oldest_unfinished_age_ms("a")
        assert age is not None and age > p.task_ttl_s * 1000.0
        release.set()
        assert wait_until(
            lambda: p.snapshot()["counters"]["dropped_expired"] == 1)
        assert wait_until(lambda: p.oldest_unfinished_age_ms("a") is None)
        assert p.has_pending("a") is False
    finally:
        release.set()
        p.close()
    assert p.oldest_unfinished_age_ms("a") is None


# ---- 失败分类矩阵（C-132 F2：每个任务必有分类终态）-------------------------

def test_task_failure_classification_matrix():
    """加载抛错=model_unavailable；detect 抛错/迭代器中途抛错=infer_failed
    (detector_infer_failed)；None/非 list 顶层/元素非法=infer_failed
    (detector_output_invalid)；正常空 list=empty、正常 list=ok。"""

    def bad_factory():
        raise RuntimeError("load boom")

    class RaiseDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            raise RuntimeError("infer boom")

    class MidIterBoomDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            def gen():
                yield DET
                raise RuntimeError("mid-iteration boom")
            return gen()

    class NoneDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            return None

    class DictDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            return {"cls": "person", "conf": 0.9}

    class MissingKeyDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            return [{"cls": "person", "conf": 0.9}]     # 缺 bbox

    class NonDictElementDetector:
        classes = ["person"]

        def detect(self, frame_bgr):
            return ["person"]                            # 元素非 dict

    def run(factory):
        p = L1Pipeline(factory, stop_event=threading.Event())
        try:
            p.start()
            assert p.submit(make_task("a", frame_id=1)) is True
            res = wait_result(p, "a")
            assert res is not None and res.status in STATUS_SET
            return res, p.snapshot()
        finally:
            assert p.close() is True

    cases = [
        ("load_fail", bad_factory, "model_unavailable", "detector_load_failed"),
        ("detect_raise", lambda: RaiseDetector(),
         "infer_failed", "detector_infer_failed"),
        ("mid_iter_raise", lambda: MidIterBoomDetector(),
         "infer_failed", "detector_infer_failed"),
        ("return_none", lambda: NoneDetector(),
         "infer_failed", "detector_output_invalid"),
        ("return_dict", lambda: DictDetector(),
         "infer_failed", "detector_output_invalid"),
        ("element_missing_key", lambda: MissingKeyDetector(),
         "infer_failed", "detector_output_invalid"),
        ("element_not_dict", lambda: NonDictElementDetector(),
         "infer_failed", "detector_output_invalid"),
    ]
    for name, factory, status, code in cases:
        res, snap = run(factory)
        assert res.status == status, name
        assert res.error_code == code, name
        assert res.detections == [], name
        c = snap["counters"]
        assert c[status] == 1, name
        assert c["ok"] == 0 and c["empty"] == 0, name
        assert c["results_produced"] == 1, name

    res, snap = run(lambda: StubDetector(dets=[]))    # 正常空 list → empty
    assert res.status == "empty" and res.error_code is None
    assert res.detections == [] and snap["counters"]["empty"] == 1

    res, snap = run(lambda: StubDetector(dets=[DET]))  # 正常 list → ok
    assert res.status == "ok" and res.error_code is None
    assert len(res.detections) == 1 and snap["counters"]["ok"] == 1


# ---- close 幂等与无线程泄漏 --------------------------------------------------

def test_close_is_idempotent_and_no_thread_leak():
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    p.start()
    assert any(t.name == "scam-l1" for t in threading.enumerate())
    p.submit(make_task("a", frame_id=1))
    assert wait_result(p, "a") is not None
    assert p.close() is True
    p.close()                                    # 幂等
    assert not p._thread.is_alive()
    assert not any(t.name == "scam-l1" for t in threading.enumerate())
    assert p.take_result("a") is None
    assert p.has_pending("a") is False
    snap = p.snapshot()
    assert snap["lifecycle"] == "stopped"
    assert snap["cameras"] == {}                 # 槽与结果已清空（帧引用释放）
    assert snap["counters"]["results_produced"] == 1


# ---- M2：关键材料服务策略（有界保护位 + 逐任务终态账）----------------------
#
# 背景（可核验）：聚合判据要求材料包 prev/cur/nxt 三帧**都有**事实链快照
# （scam/event_progress.py:511-556），缺任一帧即 frame_binding_missing。
# 旧策略下 `latest` 只有一个待服务位：下一次 `latest` 提交即把上一帧挤掉，
# 于是"连续两帧只有一帧有结论"成为稳态（实测见 work/c154-dsh/f1f3/
# COMPARE-F1F3.txt：11/11 frame_binding_missing）。
#
# M2 新增（**默认关闭**，`latest_protected_slots=0` 时逐字节保持既有合同）：
# `latest` 待服务位从 1 个变为 1 + latest_protected_slots 个；满位时最早的一帧
# 出队，并按参数决定"进保护位（protected_retained）"还是"显式丢弃
# （dropped_oldest_latest）"。容量恒为常量，与帧数无关；submit 仍不阻塞。
#
# 本节用例先红后绿：先证明旧行为下连续两帧不可能同时有结论（红），
# 再证明开启保护位后成立（绿）。

M2_COUNTER_KEYS = {
    "protected_retained", "dropped_oldest_latest",
    "latest_protected_slots",
}
M2_DISPOSITION_CODES = {
    "served", "merged_start", "patrol_skipped", "protected_retained",
    "dropped_oldest_latest", "dropped_expired", "rejected_closed",
    "discarded_closing",
}


def m2_pipeline(depth, detector=None, **kwargs):
    """M2 用例统一构造：显式给出保护位深度。"""
    return L1Pipeline(detector or (lambda: StubDetector()),
                      stop_event=threading.Event(),
                      latest_protected_slots=depth, **kwargs)


def m2_slot_ids(p, camera="a"):
    """只读：该相机各槽位当前持有的帧号（含保护位）。"""
    row = p.snapshot()["cameras"][camera]["material_tasks"]
    return (row["change_start"]["frame_id"] if row["change_start"] else None,
            row["latest"]["frame_id"] if row["latest"] else None,
            (row["protected_latest"]["frame_id"]
             if row["protected_latest"] else None))


def run_gated_collect(p, frames, want=3):
    """确定性采集三帧结论：**逐帧放行** worker。

    - 先闸住 `_next_task`，提交全部帧（此时三帧都停在槽内，状态确定）；
    - 每放行一次就等该帧的结果落槽并立刻取走（下一个任务因此不会被取走，
      结果槽也不会被后继结果覆盖）；
    - 全部帧提交完毕、结果取完之后才 `close()`。

    这样"某策略能否让三帧都有结论"完全由槽位策略决定，不受采集竞速影响。
    """
    per_frame = [threading.Event() for _ in range(want + 2)]

    def factory():
        return StubDetector(dets=[DET])

    p.detector_factory = factory
    pick = {"i": 0}
    original_next = p._next_task

    def gated_next():
        index = pick["i"]
        pick["i"] = index + 1
        if index < len(per_frame):
            per_frame[index].wait(WAIT_S)
        return original_next()

    p._next_task = gated_next
    p.start()
    results = []
    try:
        for fid, reason in frames:
            assert p.submit(make_task("a", frame_id=fid, reason=reason)) is True
        for event in per_frame[:want]:
            event.set()
            got = wait_result_locked(p, "a", timeout=WAIT_S)
            if got is not None:
                results.append(got)
        if len(results) < want:
            # 剩余推理机会（旧策略可能少一帧结论）：继续放行直到取不到
            for event in per_frame[want:]:
                event.set()
            extra = wait_result_locked(p, "a", timeout=0.5)
            if extra is not None:
                results.append(extra)
    finally:
        for event in per_frame:
            event.set()
    p.close()
    return sorted(r.frame_id for r in results), results


def wait_result_locked(p, camera_id, timeout=WAIT_S):
    """取该相机结果：只等"槽内还有未取任务"的窗口，避免空等 5 秒。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = p.take_result(camera_id)
        if res is not None:
            return res
        if p.has_pending(camera_id) is False and not p.snapshot()[
                "cameras"].get(camera_id, {}).get("in_flight"):
            return None
        time.sleep(POLL_STEP_S)
    return None


def test_m2_default_off_keeps_old_two_slot_contract():
    """默认（不传参）= 0：逐字节保持既有单 latest 位语义，且新键存在。"""
    p = L1Pipeline(lambda: StubDetector(), stop_event=threading.Event())
    try:
        assert p.snapshot()["counters"]["latest_protected_slots"] == 0
        assert p.submit(make_task("a", frame_id=1, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=2, reason="latest")) is True
        snap = p.snapshot()
        c = snap["counters"]
        assert c["submitted"] == 2 and c["replaced_latest"] == 1
        assert c["protected_retained"] == 0
        assert c["dropped_oldest_latest"] == 0
        assert snap["cameras"]["a"]["pending"] == 1
        assert m2_slot_ids(p) == (None, 2, None)
    finally:
        p.close()


def test_m2_before_policy_loses_one_of_two_consecutive_frames():
    """**先红证据（行为级）**：M2 之前的 `latest` 单待服务位策略下，连续材料帧
    无法齐备——这正是 `frame_binding_missing` 的直接机制。

    同一个采集器（闸住 worker → 三帧全部入槽 → 放行并逐条取走结果）跑两种
    策略：
    - `_LegacyLatestPipeline`：在 `submit` 里就地还原 M2 之前的替换语义
      （`latest` 入槽即替换旧任务，被替换帧不留终态身份）；
    - 现策略 `latest_protected_slots=1`：被替换帧进保护位。
    检测器不阻塞，两条路径的产出速率一致，因此差异只来自槽位策略。
    """

    class _LegacyLatestPipeline(L1Pipeline):
        """M2 之前的 latest 槽语义（仅用于对照，不参与生产）。"""

        def submit(self, task):
            if task.reason == "latest":
                with self._lock:
                    if self._close_evt.is_set() or self.stop_event.is_set():
                        self._refresh_lifecycle_locked()
                        self.counters["rejected_closed"] += 1
                        return False
                    cam = task.camera_id
                    if cam not in self._slots:
                        self._slots[cam] = self._new_camera_slots()
                        self._in_flight.setdefault(cam, None)
                        self._last_status.setdefault(cam, None)
                    slot = self._slots[cam]
                    if slot["latest"] is not None:
                        self.counters["replaced_latest"] += 1
                    slot["latest"] = task
                    slot["latest_tasks"] = [task]
                    self.counters["submitted"] += 1
                return True
            return super().submit(task)

    def frames_with_conclusion(pipeline):
        """确定性采集：worker 阻塞在第 1 次推理 ⇒ 三帧全部停在槽内；随后起
        收集线程、放行闸门，并**逐次**放行后续推理（每次都等结果被取走），
        因此三帧的结论都不会被后继结果覆盖。"""
        return run_gated_collect(pipeline,
                                 ((1, "change_start"), (3, "latest"),
                                  (4, "latest")))[0]

    legacy = _LegacyLatestPipeline(lambda: StubDetector(dets=[DET]),
                                   stop_event=threading.Event(),
                                   task_ttl_s=30.0)
    try:
        legacy_frames = frames_with_conclusion(legacy)
    finally:
        legacy.close()
    # **先红证据**：旧策略下提交了三帧，拿到的结论必然少于 3；被替换的帧不留
    # 终态身份（`replaced_latest` 只记一次事件），后续绑定解析因此
    # `frame_binding_missing`。
    assert len(legacy_frames) < 3, (
        "先红证据失效：M2 之前的策略本应丢掉 [1,3,4] 中的帧，实测 {}"
        .format(legacy_frames))
    assert legacy_frames[-1] == 4, (
        "最新优先语义必须保留（后到者仍被服务），实测 {}".format(legacy_frames))

    protected = L1Pipeline(lambda: StubDetector(dets=[DET]),
                           stop_event=threading.Event(),
                           latest_protected_slots=1, task_ttl_s=30.0)
    try:
        protected_frames = frames_with_conclusion(protected)
    finally:
        protected.close()
    assert protected_frames == [1, 3, 4], (
        "M2 之后：连续材料帧必须三帧齐备，实测 {}".format(protected_frames))


def test_m2_protected_slot_keeps_consecutive_material_frames():
    """开启保护位：`[1,3,4]` 这种连续材料帧三帧都能拿到结论，且身份不串。"""
    gate = threading.Event()
    releases = [threading.Event() for _ in range(3)]

    def factory():
        assert gate.wait(WAIT_S), "工厂未被放行"
        return StubDetector(dets=[DET], hook=blocking_hook(releases))

    p = L1Pipeline(factory, stop_event=threading.Event(),
                   latest_protected_slots=1, task_ttl_s=30.0)
    try:
        # 先提交三帧（worker 未启动、工厂被闸住）⇒ 槽内状态完全确定
        assert p.submit(make_task("a", frame_id=1,
                                  reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=3, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=4, reason="latest")) is True
        snap = p.snapshot()
        assert snap["counters"]["latest_protected_slots"] == 1
        # 后到者进队首（最新优先不变）；被挤出的那一帧**留在保护位**
        assert m2_slot_ids(p) == (1, 4, 3)
        assert snap["cameras"]["a"]["pending"] == 3
        assert snap["counters"]["protected_retained"] == 1
        assert snap["counters"]["dropped_oldest_latest"] == 0
        assert snap["counters"]["replaced_latest"] == 1
        assert snap["cameras"]["a"]["material_tasks"]["held_bytes"] == 3 * 8 * 6 * 3

        p.start()
        gate.set()
        assert wait_until(lambda: p.snapshot()["cameras"]["a"]["in_flight"])
        results, collector = start_collector(p, want=3)
        for event in releases:                 # 逐次放行三次推理
            event.set()
            time.sleep(0.02)
        collector.join(WAIT_S)
        assert len(results) == 3, "三帧必须都能拿到结论"
        assert [r.frame_id for r in results] == [1, 4, 3], \
            "服务顺序=变化起点优先、其后最新优先"
        # 结论身份严格对应本帧（不借邻帧结果）
        for r in results:
            assert (r.run_id, r.config_version) == ("r1", 1)
        assert [len(r.detections) for r in results] == [1, 1, 1]
    finally:
        gate.set()
        for e in releases:
            e.set()
        p.close()


def start_collector(p, camera="a", want=1, gate=None):
    """启动结果收集线程（逐条取走，避免结果槽被后继结果覆盖）。

    `gate` 给出时：收集线程先等闸门打开才开始取——保证"闸门之前产出的结果"
    不会在收集开始前就被下一次产出覆盖（确定性用例需要）。
    """
    results = []

    def collect():
        if gate is not None:
            gate.wait(WAIT_S)
        deadline = time.monotonic() + WAIT_S
        while len(results) < want and time.monotonic() < deadline:
            item = p.take_result(camera)
            if item is not None:
                results.append(item)
            else:
                time.sleep(POLL_STEP_S)

    thread = threading.Thread(target=collect)
    thread.start()
    return results, thread


def test_m2_protected_slot_is_bounded_and_explicitly_drops():
    """保护位满：真正无法留存的那一帧**显式**出队并计数；容量不随帧数增长。"""
    p = m2_pipeline(1)
    try:
        for fid in (3, 4):
            assert p.submit(make_task("a", frame_id=fid, reason="latest")) is True
        snap = p.snapshot()
        c = snap["counters"]
        assert c["submitted"] == 2 and c["replaced_latest"] == 1
        assert c["protected_retained"] == 1
        assert c["dropped_oldest_latest"] == 0, "还有空位时不得记丢弃"
        assert snap["cameras"]["a"]["pending"] == 2
        assert m2_slot_ids(p) == (None, 4, 3)
        # 第三帧：保护位被顶替，被顶替的那一帧真正无法留存 → 显式计数
        assert p.submit(make_task("a", frame_id=5, reason="latest")) is True
        c = p.snapshot()["counters"]
        assert c["submitted"] == 3
        assert c["replaced_latest"] == 2
        assert c["protected_retained"] == 2
        assert c["dropped_oldest_latest"] == 1
        assert p.snapshot()["cameras"]["a"]["pending"] == 2, "保护位不得增长"
        assert m2_slot_ids(p) == (None, 5, 4)
        for fid in (6, 7, 8, 9):
            assert p.submit(make_task("a", frame_id=fid,
                                      reason="latest")) is True
        snap = p.snapshot()
        assert snap["cameras"]["a"]["pending"] == 2
        assert snap["cameras"]["a"]["material_tasks"]["pending_latest"] == 1
        assert m2_slot_ids(p) == (None, 9, 8)
        assert snap["counters"]["submitted"] == 7
    finally:
        p.close()


def test_m2_two_camera_no_starvation_under_pressure():
    """多相机屏障：一台相机持续变化不得饿死另一台；服务序列交替。"""
    releases = [threading.Event() for _ in range(4)]
    served = []
    lock = threading.Lock()
    state = {"i": 0}

    def hook(frame_bgr):
        with lock:
            served.append(int(frame_bgr[0, 0, 0]))   # 帧字节值即相机身份
            i = state["i"]
            state["i"] = i + 1
        releases[i].wait(WAIT_S)

    p = L1Pipeline(lambda: StubDetector(hook=hook),
                   stop_event=threading.Event(), latest_protected_slots=1,
                   task_ttl_s=30.0)
    try:
        p.start()
        p.submit(make_task("a", frame_id=1, value=1))
        p.submit(make_task("b", frame_id=1, value=2))
        assert wait_until(lambda: list(served) == [1])
        # A 相机持续压力：保护位让连续两帧 A 都留在槽内，B 仍不被挡住
        p.submit(make_task("a", frame_id=2, value=1))
        p.submit(make_task("a", frame_id=3, value=1))
        p.submit(make_task("b", frame_id=2, value=2))
        # A 相机再压：B 的任务在没有保护位时会被 A 的新帧顶掉
        p.submit(make_task("a", frame_id=4, value=1))
        releases[0].set()
        assert wait_until(lambda: list(served) == [1, 2], timeout=WAIT_S)
        releases[1].set()
        assert wait_until(lambda: len(served) >= 3)
        releases[2].set()
        assert wait_until(lambda: len(served) >= 4)
        releases[3].set()
        assert wait_until(
            lambda: p.snapshot()["counters"]["results_produced"] >= 4)
        assert 2 in served, "B 相机的任务不得被 A 的持续变化饿死"
        ra = p.take_result("a")
        rb = p.take_result("b")
        assert rb is not None, "B 必须有结果"
        assert int(rb.frame_bgr[0, 0, 0]) == 2
        if ra is not None:
            assert int(ra.frame_bgr[0, 0, 0]) == 1
    finally:
        for e in releases:
            e.set()
        p.close()


def test_m2_every_submit_has_terminal_disposition():
    """账目闭合：每次提交与每个被位移帧都恰好一个终态。

    保护位开启时 `change_start` 的第二次提交**真的被留下**（进保护位），
    因此如实返回 True 并计入 `protected_retained`；`merged_start` 仍如实
    记录"发生过一次合并位移"。默认关闭时行为与现合同一致（返回 False）。
    """
    p = m2_pipeline(1)
    try:
        assert p.submit(make_task("a", frame_id=1,
                                  reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=2,
                                  reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=3, reason="patrol")) is False
        assert p.submit(make_task("a", frame_id=4, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=5, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=6, reason="latest")) is True
        snap = p.snapshot()
        c = snap["counters"]
        assert c["submitted"] == 4
        assert c["merged_start"] == 1
        assert c["patrol_skipped"] == 1
        assert c["replaced_latest"] == 2
        assert c["protected_retained"] == 3
        assert c["dropped_oldest_latest"] == 2
        assert m2_slot_ids(p) == (2, 6, 5)
        assert snap["cameras"]["a"]["pending"] == 3
        disp = snap["cameras"]["a"]["dispositions"]
        assert set(disp) <= M2_DISPOSITION_CODES
        assert "merged_start" not in disp, \
            "位移帧被留下时不留 merged_start（一次提交只有一个终态）"
        assert disp["patrol_skipped"] == 1
        assert disp["protected_retained"] == 3
        assert disp["dropped_oldest_latest"] == 2
        # 6 次调用：4 次受理（1 次位移帧留用 + 3 次 latest）+ 2 次拒收
        # （1 次巡检让位 + 1 次被顶替帧丢弃）
        assert sum(disp.values()) == 6
    finally:
        p.close()


def test_m2_change_start_retry_frames_are_retained_when_enabled():
    """**生产实测形状**：变化期内门控反复发 `change_start`，相邻材料帧间隔 2。

    默认（关闭）：后到的 `change_start` 被合并并**返回 False**，
    `merged_start` 累加（现合同不变）。
    开启保护位：被位移的那一帧进共享保护位，`protected_retained` 累加，
    该帧仍能被服务（因此"相邻两帧都有结论"成立）。
    """
    off = L1Pipeline(lambda: StubDetector(dets=[DET]),
                     stop_event=threading.Event(), task_ttl_s=30.0)
    try:
        assert off.submit(make_task("a", frame_id=110,
                                    reason="change_start")) is True
        assert off.submit(make_task("a", frame_id=112,
                                    reason="change_start")) is False
        assert off.snapshot()["counters"]["merged_start"] == 1
        assert off.snapshot()["cameras"]["a"]["pending"] == 1
    finally:
        off.close()

    on = L1Pipeline(lambda: StubDetector(dets=[DET]),
                    stop_event=threading.Event(), latest_protected_slots=1,
                    task_ttl_s=30.0)
    try:
        assert on.submit(make_task("a", frame_id=110,
                                   reason="change_start")) is True
        assert on.submit(make_task("a", frame_id=112,
                                   reason="change_start")) is True
        snap = on.snapshot()
        assert snap["counters"]["merged_start"] == 1
        assert snap["counters"]["protected_retained"] == 1
        assert snap["counters"]["dropped_oldest_latest"] == 0
        assert m2_slot_ids(on) == (112, None, 110)
        assert snap["cameras"]["a"]["pending"] == 2
        got, _results = run_gated_collect(on, ((110, "change_start"),
                                               (112, "change_start")), want=2)
        assert got == [110, 112], "位移帧必须仍能被服务，实测 {}".format(got)
    finally:
        on.close()


def test_m2_expired_protected_tasks_settle_and_release():
    """过期/停止都有明确终态：TTL 清理清空保护位并计数、释放引用。"""
    p = L1Pipeline(lambda: StubDetector(),
                   stop_event=threading.Event(), latest_protected_slots=1,
                   task_ttl_s=0.05, poll_timeout_s=0.02)
    gate = threading.Event()
    try:
        original_next = p._next_task

        def gated_next():
            gate.wait(WAIT_S)                # 闸住 worker：槽内状态完全确定
            return original_next()

        p._next_task = gated_next
        p.start()
        p.submit(make_task("a", frame_id=1, reason="change_start"))
        for fid in (2, 3):                   # 最新位 + 保护位
            assert p.submit(make_task("a", frame_id=fid,
                                      reason="latest")) is True
        assert m2_slot_ids(p) == (1, 3, 2)
        # 回拨在槽任务，制造确定性过期（不靠 sleep 竞速）
        backdate = p.task_ttl_s * 1000.0 + 500.0
        p._slots["a"]["latest"].t_submit_mono_ms -= backdate
        p._slots["a"]["protected_latest"].t_submit_mono_ms -= backdate
        gate.set()
        assert wait_until(
            lambda: p.snapshot()["counters"]["dropped_expired"] == 2)
        assert m2_slot_ids(p) == (None, None, None)
        snap = p.snapshot()
        assert snap["cameras"]["a"]["material_tasks"]["held_bytes"] == 0, \
            "过期出槽必须释放帧引用"
        disp = snap["cameras"]["a"]["dispositions"]
        assert disp["dropped_expired"] == 2
        assert disp["protected_retained"] == 1
        assert disp.get("dropped_oldest_latest", 0) == 0
        assert disp.get("served", 0) <= 1, "闸住期间最多只有一帧在途"
        assert sum(disp.values()) == 3 + disp.get("served", 0)
        assert p.close() is True
        assert p.snapshot()["cameras"] == {}
    finally:
        gate.set()
        p.close()


def test_m2_unserved_task_never_becomes_empty_result():
    """未获结论保持 unknown：被顶替/过期的任务**不产出** empty 结论。"""
    p = m2_pipeline(1, task_ttl_s=0.05, poll_timeout_s=0.02)
    gate = threading.Event()
    try:
        original_next = p._next_task

        def gated_next():
            gate.wait(WAIT_S)                # 闸住 worker：先做无服务断言
            return original_next()

        p._next_task = gated_next
        p.start()
        for fid in (1, 2, 3, 4, 5):          # 5 次 latest：无任何结论产出
            assert p.submit(make_task("a", frame_id=fid,
                                      reason="latest")) is True
        snap = p.snapshot()
        c = snap["counters"]
        assert c["submitted"] == 5
        assert c["results_produced"] == 0
        assert c["empty"] == 0 and c["ok"] == 0, "未服务任务不得被写成 empty"
        disp = snap["cameras"]["a"]["dispositions"]
        assert disp["protected_retained"] == 4
        assert disp["dropped_oldest_latest"] == 3
        assert sum(disp.values()) == 7
        assert not ({"served", "merged_start", "patrol_skipped",
                     "dropped_expired", "rejected_closed",
                     "discarded_closing"} & set(disp))
        # 回拨在槽任务后放行：过期出槽同样不得产出 empty
        backdate = p.task_ttl_s * 1000.0 + 500.0
        for key in ("latest", "protected_latest"):
            p._slots["a"][key].t_submit_mono_ms -= backdate
        gate.set()
        assert wait_until(
            lambda: p.snapshot()["counters"]["dropped_expired"] == 2)
        snap = p.snapshot()
        c = snap["counters"]
        assert c["empty"] == 0 and c["ok"] == 0
        assert c["results_produced"] == 0, "被丢弃的帧一帧结论都不该有"
        assert m2_slot_ids(p) == (None, None, None)
        disp = snap["cameras"]["a"]["dispositions"]
        assert set(disp) == {"protected_retained", "dropped_oldest_latest",
                             "dropped_expired"}
        assert "served" not in disp
    finally:
        gate.set()
        p.close()


def test_m2_protected_task_identity_not_crossed():
    """保护位任务的身份严格对应：结果 frame/run/config 与提交一致。"""
    gate = threading.Event()
    releases = [threading.Event() for _ in range(3)]

    def factory():
        assert gate.wait(WAIT_S), "工厂未被放行"
        return StubDetector(dets=[DET], hook=blocking_hook(releases))

    p = L1Pipeline(factory, stop_event=threading.Event(),
                   latest_protected_slots=1, task_ttl_s=30.0)
    try:
        assert p.submit(make_task("a", frame_id=1,
                                  reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=4, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=6, reason="latest")) is True
        assert m2_slot_ids(p) == (1, 6, 4)
        results, collector = start_collector(p, want=3)
        p.start()
        gate.set()
        for event in releases:
            event.set()
            time.sleep(0.02)
        collector.join(WAIT_S)
        assert len(results) == 3, "三帧必须都能拿到结论"
        assert [r.frame_id for r in results] == [1, 6, 4]
        for r, fid in zip(results, (1, 6, 4)):
            assert (r.camera_id, r.run_id, r.config_version) == ("a", "r1", 1)
            assert r.t_capture_ms == 1000.0 * fid, "结论必须绑定本帧采集时间"
        # 身份不串：三个结果各自持有自己那一帧的采集时间
        assert len({r.t_capture_ms for r in results}) == 3
    finally:
        gate.set()
        for e in releases:
            e.set()
        p.close()


def test_m2_oldest_unfinished_age_counts_protected_slot():
    """T2 进展信号：保护位计入最老未完结；出槽即不算。"""
    p = m2_pipeline(1)
    try:
        assert p.oldest_unfinished_age_ms("a") is None
        p.submit(make_task("a", frame_id=1, reason="latest"))
        age1 = p.oldest_unfinished_age_ms("a")
        assert age1 is not None and age1 < 50.0
        time.sleep(0.08)
        p.submit(make_task("a", frame_id=2, reason="latest"))
        age2 = p.oldest_unfinished_age_ms("a")
        assert age2 is not None and age2 >= age1 + 60.0, \
            "保护位里的最早任务仍须计入未完结"
        assert p.close() is True
        assert p.oldest_unfinished_age_ms("a") is None
    finally:
        p.close()


def test_m2_protected_slot_validates_depth_and_keeps_change_start_priority():
    """参数校验；change_start 优先与 patrol 让位语义不被保护位破坏。"""
    for bad in (-1, 2, 1.5, True, "1"):
        try:
            m2_pipeline(bad).close()
        except ValueError:
            pass
        else:
            raise AssertionError("非法 latest_protected_slots 必须被拒绝: %r"
                                 % (bad,))
    p = m2_pipeline(1)
    try:
        assert p.submit(make_task("a", frame_id=1,
                                  reason="change_start")) is True
        assert p.submit(make_task("a", frame_id=2, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=3, reason="latest")) is True
        assert p.submit(make_task("a", frame_id=4, reason="patrol")) is False
        assert m2_slot_ids(p) == (1, 3, 2)
        assert p.snapshot()["counters"]["patrol_skipped"] == 1
    finally:
        p.close()
