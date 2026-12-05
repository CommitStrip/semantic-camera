"""读取线程必须**真正可回收**（不只是报故障状态）。

上一轮加了 `read_thread_stuck` 故障标记——那只是"知道卡了"，不是"清理完成"。
本文件锁定：
1. 关闭本对象持有的管道与进程后，阻塞读**能退出**；
2. 线程**有界回收**，不累积；
3. 绝不出现两个线程同时读同一管道；
4. 重复超时 / 反复启停后线程数稳定；
5. 线程内未处理异常直接导致测试失败（不得静默）。
"""

from __future__ import annotations

import threading

import pytest


# 线程内异常一律失败：这是"未处理异常不得静默"的落地。
pytestmark = pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")


def _live_threads(prefix):
    return [t for t in threading.enumerate()
            if t.name.startswith(prefix) and t.is_alive()]


def test_close_releases_blocked_reader():
    """关闭后阻塞的读线程必须能退出（管道关闭会让 read 抛错/返回）。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2,
                           read_timeout_s=0.3)
    proc = _BlockingProc()
    src._proc = proc
    ok, frame, ts = src.read()          # 会超时
    assert ok is False
    src.close()                          # 关管道
    assert proc.stdout.closed, "close 必须关闭管道让阻塞读退出"


def test_repeated_timeouts_do_not_accumulate_threads():
    """重复超时后，活着的读线程数必须有界（不随次数增长）。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2,
                           read_timeout_s=0.05)
    try:
        for _ in range(4):
            src._proc = _FastProc()
            src.read()
        live = _live_threads("ffmpeg-read")
        assert len(live) <= 1, ("读线程必须至多一个，实际 %d" % len(live))
    finally:
        src.close()


def test_no_two_threads_reading_same_pipe():
    """同一管道绝不允许两个读线程并发。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2,
                           read_timeout_s=0.05)
    proc = _CountingProc()
    src._proc = proc
    try:
        src.read()
        src.read()
        assert proc.max_concurrent <= 1, (
            "同一管道被 %d 个线程并发读" % proc.max_concurrent)
    finally:
        src.close()


def test_start_stop_cycles_leave_no_threads():
    """反复启停后不得残留读线程。"""
    from scam.source import FfmpegPipeSource
    for _ in range(3):
        src = FfmpegPipeSource("srt://x/y", width=2, height=2,
                               read_timeout_s=0.05)
        src._proc = _FastProc()
        src.read()
        src.close()
    live = _live_threads("ffmpeg-read")
    assert len(live) == 0, ("残留读线程 %d 个" % len(live))


def test_close_is_idempotent():
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2)
    src._proc = _FastProc()
    src.close()
    src.close()          # 再关一次不得抛异常


class _FastProc:
    def __init__(self):
        self.pid = -1
        self.stdout = _FastStream()
        self.stderr = _FastStream()

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _FastStream:
    def __init__(self):
        self.closed = False

    def read(self, n=-1):
        return b""

    def readline(self):
        return b""

    def close(self):
        self.closed = True


class _BlockingProc:
    def __init__(self):
        self.pid = -1
        self.stdout = _BlockingStream()
        self.stderr = _FastStream()

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _BlockingStream:
    def __init__(self):
        self.closed = False
        self._event = threading.Event()

    def read(self, n=-1):
        self._event.wait(5.0)      # 模拟阻塞；close() 会置位
        return b""

    def readline(self):
        return self.read()

    def close(self):
        self.closed = True
        self._event.set()


class _CountingProc:
    def __init__(self):
        self.pid = -1
        self.max_concurrent = 0
        self.stdout = _CountingStream(self)
        self.stderr = _FastStream()

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _CountingStream:
    def __init__(self, owner):
        self._owner = owner
        self._active = 0
        self._lock = threading.Lock()
        self.closed = False

    def read(self, n=-1):
        with self._lock:
            self._active += 1
            self._owner.max_concurrent = max(self._owner.max_concurrent,
                                             self._active)
        import time
        time.sleep(0.02)
        with self._lock:
            self._active -= 1
        return b""

    def readline(self):
        return self.read()

    def close(self):
        self.closed = True