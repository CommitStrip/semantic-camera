"""问题3：跨午夜事件两天都可见；播放头空档必须清空上一事件。"""

from __future__ import annotations

import datetime
import os

import pytest


@pytest.fixture()
def state(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    day = datetime.date(2026, 11, 18)
    t0 = datetime.datetime.combine(day, datetime.time(23, 59)).timestamp()
    t1 = datetime.datetime.combine(day + datetime.timedelta(days=1),
                                   datetime.time(0, 2)).timestamp()
    st.open_event("mid", "cam1", "run1", "obs1", t0)
    st.conn.execute("UPDATE events SET t_last=?, t_end=?, state='closed'"
                    " WHERE event_id='mid'", (t1, t1))
    st.conn.commit()
    st.close()
    s = WorkbenchState(db)
    s.convergence_db = db
    yield s


def test_cross_midnight_visible_on_first_day(state):
    from scam import ui_api
    page = ui_api.playback_day(state, day="2026-11-18")
    assert "mid" in [e["event_id"] for e in page["events"]]


def test_cross_midnight_visible_on_next_day(state):
    from scam import ui_api
    page = ui_api.playback_day(state, day="2026-11-19")
    assert "mid" in [e["event_id"] for e in page["events"]], \
        "跨午夜事件在次日回放里看不到"


def test_event_keeps_original_bounds(state):
    from scam import ui_api
    page = ui_api.playback_day(state, day="2026-11-18")
    row = [e for e in page["events"] if e["event_id"] == "mid"][0]
    assert row["t_end"] > row["t_start"], "跨午夜事件必须保留原始起止"


def test_playhead_logic_requires_end_time():
    """前端 currentEvent 必须同时检查 start 与 end（源码契约）。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(os.path.join(root, "scam", "ui", "js", "pages",
                            "playback.js"), encoding="utf-8").read()
    i = src.index("function currentEvent()")
    body = src[i:i + 700]
    assert "Number(event.t_end" in body or "event.t_end" in body, \
        "currentEvent 必须看结束时间"
    assert "position <= end" in body, "空档必须返回 null"
