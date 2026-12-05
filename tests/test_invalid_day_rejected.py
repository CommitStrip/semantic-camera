"""非法日期必须明确报错，不能退化成"全部日期查询"。

原缺陷：`event_page` 中 `_local_day_bounds(day)` 返回 None 时被静默忽略，
于是 `day=2026-02-30` 得到 available=true + 跨日的全部事件，而同一参数
传给 `playback_day` 得到 invalid_day——两个接口契约不一致。

修复：`event_page` 在 day 存在但非法时返回 reason=invalid_day、events 为空、
available=false，与 `playback_day` 对齐。
"""

from __future__ import annotations

import datetime
import os

import pytest


def _state(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    store = EventStore(db)
    store.open_event("e19", "c1", "run-1", "o1",
                     datetime.datetime(2026, 11, 19, 12, 0).timestamp())
    store.close_event("e19",
                      datetime.datetime(2026, 11, 19, 12, 1).timestamp(),
                      "quiesce_timeout")
    store.open_event("e20", "c2", "run-1", "o2",
                     datetime.datetime(2026, 11, 20, 12, 0).timestamp())
    store.close_event("e20",
                      datetime.datetime(2026, 11, 20, 12, 1).timestamp(),
                      "quiesce_timeout")
    store.close()
    state = WorkbenchState(db)
    state.convergence_db = db
    return state


@pytest.mark.parametrize("bad_day", [
    "2026-02-30",      # 日历上不存在
    "2026-13-01",      # 月份越界
    "not-a-date",      # 格式错误
    "2026/11/19",      # 分隔符错误
    "",                # 空串按"省略"处理，单独在下面验证
])
def test_invalid_day_is_rejected(tmp_path, bad_day):
    from scam import ui_api
    state = _state(tmp_path)
    if bad_day == "":
        page = ui_api.event_page(state, day=bad_day)
        # 空串等价于省略：允许全部日期查询
        assert page["available"] is True
        assert page.get("reason") in (None, "")
        return
    page = ui_api.event_page(state, day=bad_day)
    assert page["reason"] == "invalid_day", page
    assert page["events"] == [], page
    assert page["available"] is False, page


def test_invalid_day_matches_playback_contract(tmp_path):
    """两个接口对同一非法日期的 reason 必须一致。"""
    from scam import ui_api
    state = _state(tmp_path)
    event_reason = ui_api.event_page(state, day="2026-02-30")["reason"]
    playback_reason = ui_api.playback_day(state, day="2026-02-30")["reason"]
    assert event_reason == playback_reason == "invalid_day"


def test_omitting_day_keeps_all_dates_behaviour(tmp_path):
    """省略 day：保留现有全部日期查询行为。"""
    from scam import ui_api
    state = _state(tmp_path)
    page = ui_api.event_page(state)
    ids = sorted(e["event_id"] for e in (page["events"] or []))
    assert ids == ["e19", "e20"], page
    assert page["available"] is True


def test_valid_day_returns_only_matching(tmp_path):
    """合法日期只返回当天记录。"""
    from scam import ui_api
    state = _state(tmp_path)
    page19 = ui_api.event_page(state, day="2026-11-19")
    assert [e["event_id"] for e in (page19["events"] or [])] == ["e19"]
    page20 = ui_api.event_page(state, day="2026-11-20")
    assert [e["event_id"] for e in (page20["events"] or [])] == ["e20"]


def test_invalid_day_http_returns_200_with_invalid_day(tmp_path):
    """真实 HTTP：非法 day 返回 **200**，不是 4xx。

    工作台的错误契约（以 server.py 为准）：
      - `invalid_cursor` → HTTP 400（handler 显式分支）；
      - `invalid_day` / `convergence_unavailable` / `query_failed` → **HTTP 200**，
        由响应体的 available / reason / events 表达。

    本用例通过本地工作台发真实 GET，验证 day=2026-02-30 与 day=not-a-date 都是
    HTTP 200，且响应体同时具备三要素：available=false、reason=invalid_day、
    events=[]。直接调用 Python 函数覆盖不到状态码，故必须走 HTTP。
    """
    import json
    import threading
    import urllib.error
    import urllib.request

    from scam.server import WorkbenchServer

    state = _state(tmp_path)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)

    def get(path):
        try:
            with urllib.request.urlopen(base + path, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:  # 4xx/5xx 也要能读到体
            body = exc.read().decode("utf-8") or "{}"
            return exc.code, json.loads(body)

    try:
        for bad_day in ("2026-02-30", "not-a-date"):
            status, body = get("/api/ui/events?day=" + bad_day)
            assert status == 200, (bad_day, status, body)
            assert body.get("available") is False, (bad_day, body)
            assert body.get("reason") == "invalid_day", (bad_day, body)
            assert body.get("events") == [], (bad_day, body)

        # 对照：合法日期与省略 day 都应是 200 + available=true
        status_ok, body_ok = get("/api/ui/events?day=2026-11-19")
        assert status_ok == 200 and body_ok.get("available") is True
        assert [e["event_id"] for e in body_ok["events"]] == ["e19"]
        status_all, body_all = get("/api/ui/events")
        assert status_all == 200 and body_all.get("available") is True
        assert sorted(e["event_id"] for e in body_all["events"]) == [
            "e19", "e20"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
