"""上一轮遗留缺口的回归：诊断脱敏、读线程回收、generation 下游。"""

from __future__ import annotations

import threading

import pytest


def test_stats_masks_credentials_in_source():
    """子源 stats 里的 source 必须脱敏，不能把凭据/绝对路径带进诊断面。"""
    from scam.source import CameraSource
    src = CameraSource("c1", "rtsp://u:pw@h:554/x?token=abc",
                       source_kind="rtsp")

    class Fake:
        stats = {"source": "rtsp:rtsp://u:pw@h:554/x?token=abc"}

    src._src = Fake()
    masked = src.stats["source"]
    assert "pw" not in masked
    assert "abc" not in masked
    assert "h:554" in masked


def test_stats_masks_url_credentials_not_local_paths():
    """脱敏针对 URL 的凭据与查询串；**本地文件路径不做星号化**——

    那不是凭据，抹掉反而让用户认不出是哪一路（上一轮定了同样的边界）。
    这里锁定这条边界，避免以后误以为所有 source 都会被抹。
    """
    from scam.source import CameraSource
    src = CameraSource("c1", "rtsp://h/x", source_kind="rtsp")

    class Fake:
        stats = {"source": "file:///tmp/clips/clip.mp4"}

    src._src = Fake()
    assert "clip.mp4" in src.stats["source"]


def test_pipe_source_tracks_reader_thread():
    """每次读都可能留下阻塞线程；必须记录并复用检查，不能无限累积。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2)
    assert hasattr(src, "_reader_thread")
    assert src._reader_thread is None


def test_stuck_reader_is_reported_not_ignored():
    """上一个读线程仍卡着时，下一次读必须报错而不是再开一个。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://x/y", width=2, height=2)

    stuck = threading.Event()

    def block():
        stuck.wait(5.0)

    thread = threading.Thread(target=block, daemon=True)
    thread.start()
    src._reader_thread = thread
    src._proc = _StalledProc()
    try:
        ok, frame, ts = src.read()
        assert ok is False
        assert src.last_error in ("read_thread_stuck", "read_timeout",
                                  "stalled", "short_read")
    finally:
        stuck.set()
        src.close()


def test_frame_id_carries_generation():
    """重连后旧帧要与新帧可区分：frame_id 必须带代次。"""
    import inspect
    from scam.vus_adapter import VusObservationAdapter
    src = inspect.getsource(VusObservationAdapter.read_frame)
    assert "generation" in src
    assert "g%d" in src


class _StalledProc:
    def __init__(self):
        self.pid = -1
        self.stdout = _Stalled()
        self.stderr = _Empty()

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _Stalled:
    def read(self, n=-1):
        import time
        time.sleep(3)
        return b""

    def readline(self):
        return self.read()

    def close(self):
        pass


class _Empty:
    def read(self, n=-1):
        return b""

    def readline(self):
        return b""

    def close(self):
        pass