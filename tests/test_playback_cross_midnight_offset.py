"""P1：跨午夜回放必须定位到正确画面（修复前提前 60 秒）。

原缺陷（本轮复现）：录像从 23:59:00 开始、持续 180 秒。
次日打开 00:00:05，Edge 的 video.currentTime 实际为 5 秒，
正确值是 65 秒——值班员看到的是前一天 23:59:05 的画面。

根因：后端裁剪当天时间轴时把 span.start 夹到当天 00:00，
但 offset_start_s 仍是原始值 0，前端按
  currentTime = offset_start_s + (position - span.start)
算出来就少掉被裁掉的那 60 秒。
"""

from __future__ import annotations

import datetime
import os

import pytest


def _spans(tmp_path, *, seg_hour=23, seg_min=59, duration=180.0):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    day = datetime.date(2026, 11, 18)
    seg_start = datetime.datetime.combine(
        day, datetime.time(seg_hour, seg_min)).timestamp()
    st.open_event("mid", "cam1", "run1", "obs1", seg_start)
    st.add_recording_ref("ref1", "mid", "cam1",
                         str(tmp_path / "s.mp4"), seg_start,
                         0.0, duration,
                         seg_start, seg_start + duration)
    st.conn.execute("UPDATE events SET t_last=?, t_end=?, state='closed'"
                    " WHERE event_id='mid'",
                    (seg_start + duration, seg_start + duration))
    st.conn.commit()
    st.close()
    state = WorkbenchState(db)
    state.convergence_db = db
    return state, seg_start


def _current_time(span, probe):
    """复刻前端 positionInSegment：offset_start_s + (at - span.start)。"""
    return span["offset_start_s"] + (probe - span["start"])


def test_first_day_probe_maps_to_file_second_5(tmp_path):
    from scam import ui_api
    state, seg_start = _spans(tmp_path)
    page = ui_api.playback_day(state, day="2026-11-18")
    span = (page.get("coverage") or [None])[0]
    assert span is not None, "首日应有录像覆盖"
    assert abs(_current_time(span, seg_start + 5) - 5.0) < 0.01


def test_next_day_probe_maps_to_file_second_65(tmp_path):
    """次日 00:00:05 必须是文件第 65 秒，不是第 5 秒。"""
    from scam import ui_api
    state, seg_start = _spans(tmp_path)
    page = ui_api.playback_day(state, day="2026-11-19")
    span = (page.get("coverage") or [None])[0]
    assert span is not None, "次日也应有录像覆盖"
    got = _current_time(span, seg_start + 65)
    assert abs(got - 65.0) < 0.01, \
        "跨午夜定位偏移错误：得到 %.1f，应为 65.0" % got


def test_trimmed_span_start_equals_day_boundary(tmp_path):
    """次日覆盖的起点应被裁剪到 00:00（但偏移要同步前移）。"""
    from scam import ui_api
    state, seg_start = _spans(tmp_path)
    page = ui_api.playback_day(state, day="2026-11-19")
    span = (page.get("coverage") or [None])[0]
    day_start = datetime.datetime.combine(
        datetime.date(2026, 11, 19), datetime.time(0, 0)).timestamp()
    assert abs(span["start"] - day_start) < 0.01
    # 裁剪掉 60 秒，偏移必须恰好是 60。
    assert abs(span["offset_start_s"] - 60.0) < 0.01


def test_url_range_matches_trimmed_offset(tmp_path):
    """URL 的 #t= 区间也要用裁剪后的偏移，避免播放器从 0 开始。"""
    from scam import ui_api
    state, _ = _spans(tmp_path)
    page = ui_api.playback_day(state, day="2026-11-19")
    span = (page.get("coverage") or [None])[0]
    assert "#t=60.0" in span["url"], "URL 区间未使用裁剪后偏移: %s" % span["url"]
