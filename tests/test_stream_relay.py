"""通用中继接入接口回归：计划构造、脱敏、进程生命周期。

不建云平台：本文件只验证**接入面**与进程纪律；真实链路验证见
tests/test_stream_relay_live.py（本机 ffmpeg 模拟中继）。
"""

from __future__ import annotations

import pytest


def _plan(up="srt://127.0.0.1:9000?mode=caller",
          down="rtmp://127.0.0.1:1935/live/out"):
    from scam.stream_relay import RelayPlan
    return RelayPlan(upstream_url=up, downstream_url=down)


def test_plan_records_both_protocols():
    plan = _plan()
    assert plan.upstream_protocol == "srt"
    assert plan.downstream_protocol == "rtmp"


def test_plan_describe_is_redacted():
    from scam.stream_relay import RelayPlan
    plan = RelayPlan(
        upstream_url="srt://u:pw@h:9000/live/TOKEN123456?passphrase=zzz",
        downstream_url="rtmp://h/live/out?key=SECRET99")
    text = str(plan.describe())
    for secret in ("pw", "TOKEN123456", "zzz", "SECRET99"):
        assert secret not in text, (secret, text)


def test_bad_upstream_rejected():
    from scam.stream_relay import RelayError, RelayPlan
    with pytest.raises(RelayError) as info:
        RelayPlan(upstream_url="ftp://x/y",
                  downstream_url="rtmp://h/live/o")
    assert info.value.code == "bad_upstream"


def test_bad_downstream_rejected():
    from scam.stream_relay import RelayError, RelayPlan
    with pytest.raises(RelayError) as info:
        RelayPlan(upstream_url="srt://h:9000", downstream_url="nope")
    assert info.value.code == "bad_downstream"


def test_build_args_copies_and_sets_format():
    from scam.stream_relay import RelayProcess
    proc = RelayProcess(_plan())
    args = proc.build_args("ffmpeg")
    assert "-c" in args and "copy" in args
    assert "-f" in args and "flv" in args
    assert args[-1] == "rtmp://127.0.0.1:1935/live/out"


def test_stop_without_start_is_safe():
    from scam.stream_relay import RelayProcess
    proc = RelayProcess(_plan())
    outcome = proc.stop()
    assert outcome["stopped"] is False


def test_missing_ffmpeg_reports_explicitly():
    from scam.stream_relay import RelayError, RelayProcess
    proc = RelayProcess(_plan(), ffmpeg=None)
    proc._ffmpeg_path = lambda: None
    with pytest.raises(RelayError) as info:
        proc.start()
    assert info.value.code == "ffmpeg_missing"