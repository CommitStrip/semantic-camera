"""第 10 轮：视频接入剩余缺口的回归（先红后绿）。

覆盖四个已定位缺陷：
1. HLS/HTTP-FLV 要求监听时**静默降级为拉流**——必须改成明确报错；
2. SRT 管道在对端连着但不再出数据时会**永久阻塞**——必须能超时/取消；
3. 管道 stderr 未持续排空，ffmpeg 写满 64KB 管道缓冲后**自己卡死**；
4. 脱敏只看凭据段与查询串，**路径里的令牌**仍会泄露。
"""

from __future__ import annotations

import threading
import time

import pytest


# ---- 一、监听模式必须明确报错，不得静默降级 ----

@pytest.mark.parametrize("url", [
    "http://host/live.m3u8?mode=listener",
    "https://host/live.m3u8?listen=1",
    "http://host/live.flv?mode=listener",
])
def test_listen_on_pull_only_protocol_raises(url):
    from scam.stream_protocols import parse_stream_url, ListenNotSupported
    with pytest.raises(ListenNotSupported) as info:
        parse_stream_url(url)
    assert info.value.protocol in ("hls", "http-flv")


def test_listen_supported_protocols_still_parse():
    from scam.stream_protocols import parse_stream_url
    assert parse_stream_url("srt://h:9000?mode=listener").role == "listen"
    assert parse_stream_url("rtmp://h:1935/live/x?listen=1").role == "listen"


def test_config_rejects_listen_on_hls():
    """配置校验阶段就要拦下，不能等到启动后才失败。"""
    from scam.config import validate_venue
    venue = {"cameras": [{
        "id": "c1", "enabled": True, "source_kind": "rtsp",
        "source": "http://host/live.m3u8?mode=listener",
        "detector": {"engine": "onnx", "model": "m.onnx",
                     "conf": 0.3, "classes": ["person"]},
    }]}
    errors = validate_venue(venue)
    assert any("监听" in e for e in errors), errors


# ---- 二、脱敏必须覆盖路径里的令牌 ----

@pytest.mark.parametrize("url,secret", [
    ("rtmp://h/live/SECRETTOKEN123/stream", "SECRETTOKEN123"),
    ("http://h/live/abc123def456/index.m3u8", "abc123def456"),
    ("srt://h:9000/live/TOKEN999xyz", "TOKEN999xyz"),
])
def test_redaction_masks_token_in_path(url, secret):
    from scam.stream_protocols import redact_source
    masked = redact_source(url)
    assert secret not in masked, (secret, masked)


def test_redaction_keeps_harmless_path():
    from scam.stream_protocols import redact_source
    masked = redact_source("rtsp://h:554/Streaming/Channels/101")
    assert "Streaming" in masked and "Channels" in masked


# ---- 三、SRT 管道：对端卡住时必须能超时 ----

def test_pipe_read_times_out_when_peer_stalls():
    """对端连着但不再输出数据：read() 必须超时返回失败，不能永久阻塞。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://127.0.0.1:1/x", width=16, height=16,
                           read_timeout_s=1.0)
    src._proc = _StalledProc()          # 一个永远不出数据的假管道
    started = time.monotonic()
    ok, frame, ts = src.read()
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 5.0, "读必须在超时窗内返回"
    assert src.last_error in ("read_timeout", "stalled")


def test_pipe_read_cancellable_by_stop_event():
    from scam.source import FfmpegPipeSource
    stop = threading.Event()
    src = FfmpegPipeSource("srt://127.0.0.1:1/x", width=16, height=16,
                           stop_event=stop, read_timeout_s=5.0)
    src._proc = _StalledProc()
    threading.Timer(0.4, stop.set).start()
    started = time.monotonic()
    ok, _, _ = src.read()
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 4.0, "停止信号必须能打断读"


# ---- 四、stderr 必须持续排空 ----

def test_stderr_is_drained_continuously():
    """ffmpeg 往 stderr 大量输出时必须被持续读走，否则管道写满会卡死。"""
    from scam.source import FfmpegPipeSource
    src = FfmpegPipeSource("srt://127.0.0.1:1/x", width=16, height=16)
    proc = _NoisyProc()
    src._proc = proc
    src._start_stderr_drain()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and proc.drained < 2 ** 20:
            time.sleep(0.05)
        assert proc.drained >= 2 ** 20, (
            "stderr 必须被持续排空，否则 64KB 管道缓冲写满后 ffmpeg 卡死")
    finally:
        src.close()


class _StalledProc:
    """连着但永不出数据的子进程替身。"""

    def __init__(self):
        self.pid = -1
        self.stdout = _StalledStream()
        self.stderr = _StalledStream()

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _StalledStream:
    def read(self, n=-1):
        time.sleep(3600)
        return b""

    def readline(self):
        time.sleep(3600)
        return b""

    def close(self):
        pass


class _NoisyProc:
    """持续往 stderr 大量输出的子进程替身。"""

    def __init__(self):
        self.pid = -1
        self.drained = 0
        self.stdout = _StalledStream()
        self.stderr = _NoisyStream(self)

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


class _NoisyStream:
    def __init__(self, owner):
        self._owner = owner

    def read(self, n=-1):
        time.sleep(0.01)
        chunk = b"x" * 4096
        self._owner.drained += len(chunk)
        return chunk

    def readline(self):
        return self.read()

    def close(self):
        pass