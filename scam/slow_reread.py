"""slow_reread.py —— 解法④第一版：事件进行中的慢队列有预算回看。

对应《Linux五点信息损失解法》④：事件仍在进行中时，若已有画面显示状态
前后不同、中间没有过程帧（轨迹突然中断、在场变不在场、重要判断只有单帧
支持、模块结论矛盾等），在慢队列按预算从原片或录像补那一段时间，交给
现有理解链。新增描述版本时保留旧版和修订原因（版本机制由理解链既有
description_versions 承担，本模块不写描述）。

政策（与解法④原文逐条对齐，接线层 scam/nvr_runtime.maybe_enqueue_reread）：
- 这不是等事件关闭或等文件读完才理解；快系统永不等待慢系统——本模块
  只提供非阻塞投递的有界队列，读帧线程零等待；
- 出厂 L3 仍关闭时，回看结果只作为证据和缺口保存，不因此打开出厂 L3，
  也不触发描述（是否触发描述由接线层按 understanding_enabled 决定）；
- 只有「原先在场」和「后来不在场」两张图时，可以确认状态变化；没拍到
  过程，「谁拿走」必须保持未确认——本模块的触发码
  state_flip_without_process 只声明「状态翻转且缺过程」，绝不声明成因；
- 预算用尽、原片不可用或被遮挡时，保存已知事实，并记录仍未确认的
  问题及原因（如实区分 source_missing / source_unreadable / 逐秒解码
  失败，取不到的秒如实为 None）。

诚实边界：should_reread 是**第一版启发式，真实素材未测**；只覆盖文件
分析源片（实时录像段的定位取帧属解法②范围，本版不做）。本模块不
import PySide6，不做任何会开正式事件的事——on_done 由调用方提供。
"""

from __future__ import annotations

import math
import os
import queue
import sys
import threading

#: 每事件回看次数定额（第一版默认 1：同一事件第一版只回看一次）。
DEFAULT_MAX_REREADS_PER_EVENT = 1

#: 单次回看取帧数定额（第一版默认 8：均匀采样，含首尾）。
DEFAULT_MAX_FRAMES_PER_REREAD = 8

#: 慢队列容量（有界；满则丢弃并计数，绝不阻塞投递方）。
QUEUE_MAXSIZE = 4


def _clean_state(state):
    """状态归一：非空字符串去掉首尾空白后返回；其余（None/空/非串）→ None。"""
    if isinstance(state, str):
        state = state.strip()
        return state or None
    return None


def should_reread(*, first_state, latest_state, middle_count,
                  min_process_frames=1):
    """第一版启发式（**真实素材未测**）：判断是否应对该事件做慢队列回看。

    触发条件（两者同时成立）：
    - 状态前后不同：first_state 与 latest_state 均非空且不相等
      （如 present→absent）；
    - 中间没有过程帧：middle_count < min_process_frames（默认 1）。

    返回 (should, reason)：
    - (True,  "state_flip_without_process") —— 触发；reason 只说明
      「状态翻转且缺过程」，**不**说明是谁/什么造成的（成因必须保持
      未确认，直到真的取回过程帧）；
    - (False, "missing_states")     —— 首末状态任一为空，无从比较；
    - (False, "same_state")         —— 前后状态相同，无需回看；
    - (False, "has_process_frames") —— 中间过程帧已足够，无需回看。

    middle_count 不是数字时按 0 处理（保守：宁可多评估一次也不漏）。
    """
    first = _clean_state(first_state)
    latest = _clean_state(latest_state)
    if not first or not latest:
        return False, "missing_states"
    if first == latest:
        return False, "same_state"
    try:
        middle = int(middle_count)
    except (TypeError, ValueError):
        middle = 0
    if middle < 0:
        middle = 0
    if middle >= int(min_process_frames):
        return False, "has_process_frames"
    return True, "state_flip_without_process"


class RereadBudget:
    """按事件键的回看定额账（线程安全）。

    - max_rereads_per_event：每事件最多回看次数（默认 1）；
    - max_frames_per_reread：单次回看最多取帧数（默认 8）。

    can_reread(event_key) 只查不扣；consume(event_key, frames_used)
    记账并返回是否在定额内：超次数或单次帧数超定额都拒（False，
    账目不变）。不同事件键互相隔离。
    """

    def __init__(self, *, max_rereads_per_event=DEFAULT_MAX_REREADS_PER_EVENT,
                 max_frames_per_reread=DEFAULT_MAX_FRAMES_PER_REREAD):
        self.max_rereads_per_event = max(1, int(max_rereads_per_event))
        self.max_frames_per_reread = max(1, int(max_frames_per_reread))
        self._lock = threading.Lock()
        self._ledgers = {}

    def _entry(self, event_key):
        return self._ledgers.setdefault(
            str(event_key), {"rereads": 0, "frames": 0})

    def can_reread(self, event_key):
        with self._lock:
            entry = self._entry(event_key)
            return entry["rereads"] < self.max_rereads_per_event

    def consume(self, event_key, frames_used):
        """记一次回看与所用帧数；超定额返回 False（不记账）。"""
        try:
            frames = int(frames_used)
        except (TypeError, ValueError):
            frames = 0
        if frames < 0:
            frames = 0
        with self._lock:
            entry = self._entry(event_key)
            if entry["rereads"] + 1 > self.max_rereads_per_event:
                return False
            if frames > self.max_frames_per_reread:
                return False
            entry["rereads"] += 1
            entry["frames"] += frames
            return True

    def usage(self, event_key):
        """只读账目快照（审计/状态用；无该键时返回零账）。"""
        with self._lock:
            entry = self._entry(event_key)
            return dict(entry)


def second_key(value):
    """采样秒的规范键（str）；与 extract_frames 结果键一一对应。"""
    try:
        return str(round(float(value), 3))
    except (TypeError, ValueError):
        return str(value)


def plan_source_window(start_s, end_s, max_frames, duration_s=None):
    """在 [start_s, end_s] 均匀取 max_frames 个采样秒（首尾含）。

    - duration_s 给定时把窗口钳位到媒体时长（end 不超过 duration_s）；
      负起点钳到 0；起终点顺序颠倒时按小→大整理（不猜方向）；
    - max_frames <= 0 或端点不是数字 → 空表（不伪造采样点）；
    - max_frames == 1 → 只取 [start]。

    返回 list[float]（保留 3 位小数，便于结果键稳定）。
    """
    try:
        start = float(start_s)
        end = float(end_s)
    except (TypeError, ValueError):
        return []
    try:
        count = int(max_frames)
    except (TypeError, ValueError):
        return []
    if count <= 0:
        return []
    if end < start:
        start, end = end, start
    start = max(start, 0.0)
    if duration_s is not None:
        try:
            limit = float(duration_s)
        except (TypeError, ValueError):
            limit = None
        if limit is not None and limit >= 0:
            end = min(end, limit)
    if end < start:
        end = start
    if count == 1:
        return [round(start, 3)]
    step = (end - start) / (count - 1)
    return [round(start + i * step, 3) for i in range(count)]


def extract_frames(path, seconds):
    """按秒定位读取源片帧（cv2 CAP_PROP_POS_MSEC），返回 {秒键: JPEG|None}。

    - 只读不写：VideoCapture 在 finally 释放，不落任何文件；
    - 每个请求秒对应一个结果键（second_key 规范）；取到的秒值为 JPEG
      字节，取不到（定位失败/越界/解码失败）如实为 None；
    - 文件缺失 → 全 None 且带 "error": "source_missing"；打不开 →
      "source_unreadable"；全部秒都无效输入 → "invalid_seconds"；
      有效秒一个都没取到 → "decode_failed"（诚实区分原因，不猜）。
    """
    import cv2  # 延迟导入：本模块被纯逻辑用例/入口 import 时不拉 OpenCV。

    requested = []
    for item in (seconds or ()):
        try:
            requested.append((float(item), second_key(item)))
        except (TypeError, ValueError):
            continue
    result = {key: None for _sec, key in requested}
    if not path or not os.path.isfile(str(path)):
        result["error"] = "source_missing"
        return result
    if not requested:
        result["error"] = "invalid_seconds"
        return result
    cap = cv2.VideoCapture(str(path))
    try:
        if not cap.isOpened():
            result["error"] = "source_unreadable"
            return result
        extracted = 0
        for sec, key in requested:
            if not math.isfinite(sec) or sec < 0:
                continue  # 非法秒：该键保持 None（如实），不算解码失败
            cap.set(cv2.CAP_PROP_POS_MSEC, sec * 1000.0)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            ok_enc, buf = cv2.imencode(".jpg", frame)
            if not ok_enc:
                continue
            result[key] = buf.tobytes()
            extracted += 1
        if not extracted:
            result["error"] = "decode_failed"
        return result
    finally:
        cap.release()


class SlowRereadQueue:
    """有界慢队列 + 单工作者线程：异步取帧，绝不阻塞投递方（读帧线程）。

    - submit(event_key, job) 去重：同 event_key 已有待处理任务（排队中
      或执行中）则拒（duplicate 计数）；队列满则丢（dropped 计数）；
      stop() 之后提交一律拒；
    - job = dict(source_path=..., seconds=[...], on_done=callable)。
      工作者线程执行 extract_frames(source_path, seconds)，随后以与
      seconds 对齐的 list[bytes|None] 调 on_done（一次）；取帧失败原因
      如实写回 job["extract_error"]（on_done 只收列表，原因经 job 传）；
    - on_done 由调用方提供——本队列**不做任何会开正式事件的事**，
      送理解/存证据由接线层负责；
    - on_done/取帧的任何异常都吞在工作者线程里（failed 计数），
      绝不向外传播；stop() 有界等待收尾。
    """

    def __init__(self, *, maxsize=QUEUE_MAXSIZE, extract_fn=None):
        self._queue = queue.Queue(maxsize=max(1, int(maxsize)))
        self._extract = extract_fn or extract_frames
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._pending = set()
        self._stats = {"submitted": 0, "completed": 0, "dropped": 0,
                       "duplicate": 0, "failed": 0}
        self._thread = None
        self.start()

    def start(self):
        """启动工作者线程（幂等；daemon=True，解释器退出不阻塞）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._work, name="slow-reread", daemon=True)
            self._thread.start()

    def submit(self, event_key, job):
        """非阻塞投递；返回是否受理。重复键/队列满/已停止 → False。"""
        key = str(event_key)
        with self._lock:
            if self._stop_event.is_set():
                self._stats["dropped"] += 1
                return False
            if key in self._pending:
                self._stats["duplicate"] += 1
                return False
            try:
                self._queue.put_nowait((key, job))
            except queue.Full:
                self._stats["dropped"] += 1
                return False
            self._pending.add(key)
            self._stats["submitted"] += 1
            return True

    def _work(self):
        while not self._stop_event.is_set():
            try:
                key, job = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            failed = False
            try:
                seconds = list(job.get("seconds") or ())
                try:
                    frame_map = self._extract(job.get("source_path"), seconds)
                except Exception as exc:  # noqa: BLE001
                    frame_map = {second_key(s): None for s in seconds}
                    frame_map["error"] = "error:%s" % (type(exc).__name__,)
                try:
                    job["extract_error"] = frame_map.get("error")
                except Exception:  # noqa: BLE001
                    pass
                results = [frame_map.get(second_key(s)) for s in seconds]
                on_done = job.get("on_done")
                if callable(on_done):
                    try:
                        on_done(results)
                    except Exception:  # noqa: BLE001
                        failed = True
            except Exception:  # noqa: BLE001
                failed = True
            finally:
                with self._lock:
                    self._pending.discard(key)
                    self._stats["completed"] += 1
                    if failed:
                        self._stats["failed"] += 1

    def stop(self, timeout=2.0):
        """停止受理并等工作者退出（有界；未处理任务如实丢弃不补做）。"""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def stats(self):
        with self._lock:
            return dict(self._stats)


def main(argv=None):
    """打印模块说明（供守卫孤儿检查；本模块不是产品入口）。"""
    lines = [line for line in __doc__.strip().splitlines() if line.strip()]
    for line in lines[:2]:
        print(line)
    print("用途：解法④慢队列回看的纯逻辑与有界队列；"
          "入口由 scam.nvr_runtime.maybe_enqueue_reread 接线。")
    print("本命令只打印说明，不做任何回看。")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
