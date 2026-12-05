"""日期边界：夏令时切换日必须按"当天零点到次日零点"取区间。

原缺陷：`_local_day_bounds` 用"当天零点 + 86400 秒"算结束时间。
夏令时切换日实际只有 23 或 25 小时，固定加 86400 会：
  - 春季前跳（America/New_York 2026-03-08 只有 23 小时）：末尾多算 1 小时，
    把次日 00:00–00:30 的事件算进当天；
  - 秋季回拨（America/New_York 2026-11-01 有 25 小时）：末尾少算 1 小时，
    当天 23:30 的事件查不到。

修复：分别求当天零点与次日零点，返回 [当天零点, 次日零点)。

时区注入说明：Windows 的 C 运行时只读 time.timezone 偏移，不加载 TZ 指定的
时区规则文件（实测 TZ=America/New_York 时 time.tzname 不变、localtime 只偏
7 小时），因此**不能靠改 TZ 环境变量测 DST**。这里通过 `tz=` 参数注入
ZoneInfo，在任意机器上可重复。
"""

from __future__ import annotations

import datetime
import os

import pytest

zoneinfo = pytest.importorskip("zoneinfo")
ZoneInfo = zoneinfo.ZoneInfo

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _state(tmp_path, events):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    store = EventStore(db)
    for event_id, camera, t_start, t_end in events:
        store.open_event(event_id, camera, "run-1", "obs-" + event_id, t_start)
        store.close_event(event_id, t_end, "quiesce_timeout")
    store.close()
    state = WorkbenchState(db)
    state.convergence_db = db
    return state


def _local(tz, year, month, day, hour=0, minute=0):
    return datetime.datetime(year, month, day, hour, minute,
                             tzinfo=tz).timestamp()


@pytest.mark.parametrize("tz_name,day_text,expected_hours", [
    # 春季前跳：当地只有 23 小时
    ("America/New_York", "2026-03-08", 23),
    # 秋季回拨：当地有 25 小时
    ("America/New_York", "2026-11-01", 25),
    # 无夏令时的时区：两天都应是 24 小时
    ("Asia/Shanghai", "2026-03-08", 24),
    ("Asia/Shanghai", "2026-11-01", 24),
])
def test_day_bounds_follow_local_timezone(tz_name, day_text, expected_hours):
    """区间长度必须等于当地当天的真实小时数。"""
    from scam import ui_api
    tz = ZoneInfo(tz_name)
    bounds = ui_api._local_day_bounds(day_text, tz=tz)
    assert bounds is not None, bounds
    start, end, text = bounds
    assert text == day_text
    hours = (end - start) / 3600.0
    assert abs(hours - expected_hours) < 0.01, \
        "%s %s 应为 %d 小时，实际 %.1f" % (tz_name, day_text,
                                            expected_hours, hours)
    # 起止必须正好是当地的两个零点
    start_local = datetime.datetime.fromtimestamp(start, tz)
    end_local = datetime.datetime.fromtimestamp(end, tz)
    assert (start_local.hour, start_local.minute) == (0, 0), start_local
    assert (end_local.hour, end_local.minute) == (0, 0), end_local
    assert end_local.date() == start_local.date() + datetime.timedelta(days=1)


def test_spring_forward_excludes_next_day_event(tmp_path):
    """3/9 00:30 的事件不得出现在 3/8 的结果里。"""
    from scam import ui_api
    tz = ZoneInfo("America/New_York")
    state = _state(tmp_path, [
        ("spring-next", "c1", _local(tz, 2026, 3, 9, 0, 30),
         _local(tz, 2026, 3, 9, 0, 40)),
    ])
    page = ui_api.event_page(state, day="2026-03-08", tz=tz)
    assert [e["event_id"] for e in (page["events"] or [])] == [], page
    page_next = ui_api.event_page(state, day="2026-03-09", tz=tz)
    assert [e["event_id"] for e in (page_next["events"] or [])] == \
        ["spring-next"], page_next
    # 首页为空、次日能查到，已足以证明边界正确。


def test_fall_back_includes_late_evening_event(tmp_path):
    """11/1 23:30 的事件必须能在当天查到（回拨日有 25 小时）。"""
    from scam import ui_api
    tz = ZoneInfo("America/New_York")
    state = _state(tmp_path, [
        ("fall-late", "c2", _local(tz, 2026, 11, 1, 23, 30),
         _local(tz, 2026, 11, 1, 23, 40)),
    ])
    page = ui_api.event_page(state, day="2026-11-01", tz=tz)
    assert [e["event_id"] for e in (page["events"] or [])] == ["fall-late"], page


def test_playback_day_respects_dst_bounds(tmp_path):
    """回放查询用同一区间：两天各自的返回 ID 必须正确。"""
    from scam import ui_api
    tz = ZoneInfo("America/New_York")
    state = _state(tmp_path, [
        ("spring-next", "c1", _local(tz, 2026, 3, 9, 0, 30),
         _local(tz, 2026, 3, 9, 0, 40)),
        ("fall-late", "c2", _local(tz, 2026, 11, 1, 23, 30),
         _local(tz, 2026, 11, 1, 23, 40)),
    ])
    assert [e["event_id"]
            for e in (ui_api.playback_day(state, day="2026-03-08",
                                          tz=tz)["events"] or [])] == []
    assert [e["event_id"]
            for e in (ui_api.playback_day(state, day="2026-03-09",
                                          tz=tz)["events"] or [])] == \
        ["spring-next"]
    assert [e["event_id"]
            for e in (ui_api.playback_day(state, day="2026-11-01",
                                          tz=tz)["events"] or [])] == \
        ["fall-late"]


def test_shanghai_both_days_are_24_hours(tmp_path):
    """无夏令时时区两个日期都覆盖 24 小时。"""
    from scam import ui_api
    tz = ZoneInfo("Asia/Shanghai")
    for day_text in ("2026-03-08", "2026-11-01"):
        bounds = ui_api._local_day_bounds(day_text, tz=tz)
        assert abs((bounds[1] - bounds[0]) / 3600.0 - 24.0) < 0.01
