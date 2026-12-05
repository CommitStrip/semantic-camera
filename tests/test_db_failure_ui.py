"""问题4：数据库故障时事件页/首页摘要都必须一致降级，不得抛异常。"""

from __future__ import annotations

import os

import pytest


@pytest.fixture()
def empty_state(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    EventStore(db).close()
    s = WorkbenchState(db)
    s.convergence_db = db
    return s


def _broken_state(tmp_path):
    """指向一个无法打开的库路径（目录不存在）。"""
    from scam.server import WorkbenchState
    missing = tmp_path / "no" / "such" / "dir" / "e.db"
    s = WorkbenchState(str(missing))
    s.convergence_db = str(missing)
    return s


def test_healthy_empty_library_shows_empty_state(empty_state):
    from scam import ui_api
    page = ui_api.event_page(empty_state)
    assert page["available"] is True
    assert page["events"] == []
    assert page.get("reason") in (None, "")


def test_broken_db_event_page_returns_available_false(tmp_path):
    from scam import ui_api
    state = _broken_state(tmp_path)
    page = ui_api.event_page(state)
    assert page["available"] is False
    assert page["reason"] == "convergence_unavailable"
    assert page["events"] == []


def test_broken_db_summary_does_not_raise(tmp_path):
    """首页摘要在库打不开时必须正常返回，而不是抛异常。"""
    from scam import ui_api
    state = _broken_state(tmp_path)
    summary = ui_api.today_summary(state)
    assert summary is not None
    assert summary["available"] is False
    assert summary["reason"] == "convergence_unavailable"
    assert summary["total"] is None
    assert summary["camera_total"] is None


def test_recovered_db_works_again(tmp_path):
    """恢复可用后，同一 state 重新指向好库即可看到事件。"""
    from scam.event_store import EventStore
    from scam import ui_api
    db = str(tmp_path / "good.db")
    st = EventStore(db)
    st.open_event("evt1", "cam1", "run1", "obs1", 1700000000.0)
    st.close()
    state = _broken_state(tmp_path)
    assert ui_api.event_page(state)["available"] is False
    state.convergence_db = db
    page = ui_api.event_page(state)
    assert page["available"] is True
    assert [e["event_id"] for e in page["events"]] == ["evt1"]


def test_frontend_handles_unavailable_state():
    """事件页要把 available:false 当故障态，不是空态。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(os.path.join(root, "scam", "ui", "js", "pages",
                            "events.js"), encoding="utf-8").read()
    assert "payload.available === false" in src
    assert "events.unavailable" in src
