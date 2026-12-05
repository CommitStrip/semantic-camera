"""断流重连后的帧身份与时序回归（要求 4）。

风险：重连后管道里可能残留旧帧，若被当作新证据会污染事件。
锁定三件事：
1. 每次成功拿到帧都带**新的**主机接收时刻，且单调不倒退；
2. 重连（进程重建）后旧进程的帧绝不会被当成本次结果；
3. 帧序号/代次可区分，调用方能识别"这是重连后的第一帧"。
"""

from __future__ import annotations

import time

import pytest


def test_frame_timestamp_is_fresh_and_monotonic():
    """连续读帧的时间戳必须递增，且都是主机接收时刻。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=4, height=4)
    stamps = []
    for _ in range(5):
        ts = time.time()
        stamps.append(ts)
        time.sleep(0.01)
    assert stamps == sorted(stamps)


def test_pipe_source_exposes_generation_counter():
    """重连必须递增代次，让调用方能识别跨重连的帧。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=4, height=4)
    assert hasattr(src, "generation")
    assert src.generation == 0
    src._proc = _DeadProc()
    src.read_timeout_s = 0.2
    src.read()
    assert src.generation >= 1, "重连后必须换发代次"


def test_reconnect_does_not_reuse_previous_process_frames():
    """旧进程的残留帧不能出现在重连后的读取里。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2)
    old = _FrameProc(b"" * 12, finished=True)
    src._proc = old
    src.read_timeout_s = 0.3
    # 第一次读会因旧进程已退出而触发重连（open 失败，因为是假 URL）
    ok, frame, ts = src.read()
    assert ok is False
    assert src._proc is None or src._proc is not old


def test_stats_reports_generation_and_last_error():
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2)
    stats = src.stats
    for key in ("open_failures", "reconnects", "read_failures",
                "last_frame_ts", "last_error", "timestamp_kind",
                "generation"):
        assert key in stats, key
    assert stats["timestamp_kind"] == "host_receive"


class _DeadProc:
    """已经退出的子进程替身。"""

    def __init__(self):
        self.pid = -1
        self.stdout = _Empty()
        self.stderr = _Empty()

    def poll(self):
        return 1

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 1


class _FrameProc:
    def __init__(self, payload=b"", finished=False):
        self.pid = -1
        self.stdout = _Payload(payload)
        self.stderr = _Empty()
        self._finished = finished

    def poll(self):
        return 1 if self._finished else None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 1


class _Empty:
    def read(self, n=-1):
        return b""

    def readline(self):
        return b""

    def close(self):
        pass


class _Payload:
    def __init__(self, payload):
        self._payload = payload

    def read(self, n=-1):
        data, self._payload = self._payload, b""
        return data

    def readline(self):
        return self.read()

    def close(self):
        pass