"""额外流协议接入回归：RTMP / HLS / HTTP-FLV / SRT。

现状（改动前）：
- config 只接受 source_kind ∈ {rtsp, file, camera}；
- 采集走 vus 或 cv2.VideoCapture；cv2 内置 FFmpeg **不带 SRT**；
- 没有"协议 URL 是否被真正支持"的判定，接受 URL ≠ 支持协议。

本文件锁定：
1. 四种协议 URL 被识别为网络流，并归一成能驱动采集的形象；
2. 拉流 / 监听角色区分（listen 参数只对 SRT/RTMP 有意义）；
3. 凭据与查询参数**绝不**出现在脱敏输出里；
4. 连接失败给出可分类原因，不是笼统 bool；
5. 重试有界退避且可取消，不遗 ffmpeg 进程。
"""

from __future__ import annotations

import pytest


# ---- 一、协议识别 ----

@pytest.mark.parametrize("url,expect", [
    ("rtmp://host/live/stream", "rtmp"),
    ("rtmps://host/live/stream", "rtmp"),
    ("http://host/live.m3u8", "hls"),
    ("https://host/live.m3u8?token=x", "hls"),
    ("http://host/live.flv", "http-flv"),
    ("https://host:8443/x.flv", "http-flv"),
    ("srt://host:9000?mode=caller", "srt"),
    ("rtsp://host/stream", "rtsp"),
])
def test_protocol_detection(url, expect):
    from scam.stream_protocols import detect_protocol
    assert detect_protocol(url) == expect


@pytest.mark.parametrize("url", ["", None, "not a url", "ftp://x/y",
                                  r"c:\video.mp4"])
def test_protocol_detection_rejects_unknown(url):
    from scam.stream_protocols import detect_protocol
    assert detect_protocol(url) is None


# ---- 二、拉流 / 监听角色 ----

def test_listen_role_only_for_srt_and_rtmp():
    from scam.stream_protocols import parse_stream_url
    srt = parse_stream_url("srt://0.0.0.0:9000?mode=listener")
    assert srt.is_listen is True
    assert srt.role == "listen"
    rtmp = parse_stream_url("rtmp://0.0.0.0:1935/live/x")
    assert rtmp.supports_listen is True
    hls = parse_stream_url("http://host/x.m3u8")
    assert hls.supports_listen is False
    assert hls.role == "pull"


def test_default_role_is_pull():
    from scam.stream_protocols import parse_stream_url
    assert parse_stream_url("srt://host:9000").role == "pull"


# ---- 三、凭据脱敏（硬要求）----

@pytest.mark.parametrize("url,secrets", [
    ("rtmp://user:secret123@host/live/x?token=abc", ["secret123", "abc"]),
    ("http://h/live.m3u8?sig=DEADBEEF&exp=1", ["DEADBEEF"]),
    ("srt://h:9000?passphrase=p@ss", ["p@ss"]),
])
def test_redaction_hides_credentials(url, secrets):
    from scam.stream_protocols import redact_source
    masked = redact_source(url)
    for secret in secrets:
        assert secret not in masked, (secret, masked)


def test_redaction_keeps_host_and_protocol():
    from scam.stream_protocols import redact_source
    masked = redact_source("rtmp://user:pw@cam.example.com:1935/live/s")
    assert masked.startswith("rtmp://")
    assert "cam.example.com" in masked


# ---- 四、失败原因可分类 ----

def test_failure_reasons_are_enumerated():
    from scam.stream_protocols import FAILURE_REASONS
    for reason in ("unreachable", "auth_failed", "timeout",
                   "protocol_unsupported", "no_frame"):
        assert reason in FAILURE_REASONS


# ---- 五、重试有界且可取消 ----

def test_backoff_is_bounded_and_cancellable():
    import threading
    from scam.stream_protocols import Backoff
    stop = threading.Event()
    backoff = Backoff(initial_s=0.01, max_s=0.05, stop_event=stop)
    assert backoff.next_delay() <= 0.05
    # 累计到上限后不再增长
    for _ in range(20):
        last = backoff.next_delay()
    assert last <= 0.05
    # 取消后 wait 立即返回 False
    stop.set()
    assert backoff.wait() is False