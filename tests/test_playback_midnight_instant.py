"""午夜零点的瞬时事件必须出现在当天的回放列表里。

原缺陷：`playback_day` 用严格不等 `COALESCE(t_end, t_last) > start`
判断区间重叠。起止均为当天 00:00:00 的瞬时事件满足 t_end == start，
恒为假被排除——事件列表能查到，回放列表却没有。

修复：瞬时事件（起止相同）按"发生时刻落在当天"判断；持续事件继续用区间重叠。
"""

from __future__ import annotations

import datetime
import os

import pytest


def _resolve(state, day_text, event_id):
    """通过"正式存储接口"创建一个事件。"""
    from scam.event_store import EventStore
    t0 = datetime.datetime.fromisoformat(day_text).timestamp()
    return t0


def _state(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    store = EventStore(db)

    midnight_19 = datetime.datetime(2026, 11, 19, 0, 0, 0).timestamp()
    start_18 = datetime.datetime(2026, 11, 18, 23, 59, 0).timestamp()
    end_c = datetime.datetime(2026, 11, 19, 0, 2, 0).timestamp()

    # A：瞬时事件，起止均为 11/19 00:00:00
    store.open_event("A", "cam-a", "run-1", "obs-A", midnight_19)
    store.close_event("A", midnight_19, "quiesce_timeout")
    # B：11/18 23:59 开始，恰在 11/19 00:00 结束
    store.open_event("B", "cam-b", "run-1", "obs-B", start_18)
    store.close_event("B", midnight_19, "quiesce_timeout")
    # C：跨日 11/18 23:59 -> 11/19 00:02
    store.open_event("C", "cam-c", "run-1", "obs-C", start_18)
    store.close_event("C", end_c, "quiesce_timeout")
    store.close()

    state = WorkbenchState(db)
    state.convergence_db = db
    return state, midnight_19, start_18, end_c


def _ids(payload):
    return sorted(e["event_id"] for e in (payload.get("events") or []))


def test_instant_midnight_event_in_list_and_playback(tmp_path):
    """A 在 19 日事件列表与回放列表各出现一次，18 日回放无 A。"""
    from scam import ui_api
    state, _m, _s, _e = _state(tmp_path)
    assert "A" in [e["event_id"]
                   for e in (ui_api.event_page(state, day="2026-11-19")
                             ["events"] or [])]
    assert _ids(ui_api.playback_day(state, day="2026-11-19")) == ["A", "C"]
    assert "A" not in _ids(ui_api.playback_day(state, day="2026-11-18"))


def test_continuous_event_ending_at_midnight_belongs_to_previous_day(tmp_path):
    """B 在 18 日回放里，19 日没有。"""
    from scam import ui_api
    state, _m, _s, _e = _state(tmp_path)
    assert _ids(ui_api.playback_day(state, day="2026-11-18")) == ["B", "C"]
    assert "B" not in _ids(ui_api.playback_day(state, day="2026-11-19"))


def test_cross_midnight_event_visible_both_days(tmp_path):
    """C 两天都在，且返回的起止保留原值。"""
    from scam import ui_api
    state, _m, start_c, end_c = _state(tmp_path)
    for day_text in ("2026-11-18", "2026-11-19"):
        page = ui_api.playback_day(state, day=day_text)
        row = [e for e in page["events"] if e["event_id"] == "C"][0]
        assert abs(float(row["t_start"]) - start_c) < 0.01, row
        assert abs(float(row["t_end"]) - end_c) < 0.01, row


def test_two_days_return_exact_ids(tmp_path):
    """两天各自返回的 ID 完整对照。"""
    from scam import ui_api
    state, _m, _s, _e = _state(tmp_path)
    assert _ids(ui_api.playback_day(state, day="2026-11-18")) == ["B", "C"]
    assert _ids(ui_api.playback_day(state, day="2026-11-19")) == ["A", "C"]
