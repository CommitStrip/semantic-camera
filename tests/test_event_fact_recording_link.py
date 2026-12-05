# -*- coding: utf-8 -*-
"""事件事实详情与录像的接线合同：

- 旧链路不再导出事件片段 → recording 为 None，详情如实返回空；
- 新界面「相关录像」只消费后端 recordings[].url，没有录像时显示词表里的
  "没有相关录像"，不伪造链接。

进程内驱动（不联网、不启动真实服务）；合成数据不代表真实录像质量。
"""

import scam.db as db
from scam.db import connect
from scam.server import WorkbenchState
from scam.sinks import SqliteSink


def _make_fact(tmp_path, review_id="rv1"):
    """建立带 review_id 的事件事实（不依赖规则引擎）。"""
    db_path = str(tmp_path / "fact.db")
    sink = SqliteSink(db_path)
    conn = connect(db_path)
    try:
        db.open_tracked_object(conn, object_id="o1", camera="cam1",
                               t_start=1.0, cls="person")
        conn.commit()
    finally:
        conn.close()
    sink.open_event_fact(event_id="e1", camera="cam1", object_id="o1",
                         t_start=10.0, cls="person", review_id=review_id)
    return db_path


def test_detail_without_clip_reports_honestly(tmp_path):
    db_path = _make_fact(tmp_path)
    detail = WorkbenchState(db_path).event_fact_detail("e1")
    assert detail["recording"] is None, \
        "未绑定片段的详情必须如实返回 None，不得伪造链接"


def test_page_renders_recording_conditionally():
    """旧页面退场，等价约束落在事件详情模块（components/event-detail.js）。

    详情只消费后端给的 ``recordings[].url``：有录像才渲染链接，没有录像时
    显示词表 ``events.recordingNone`` 的如实说明，前端不自拼录像地址。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    detail = read_ui_js("components/event-detail.js")
    copy = copy_flat()
    assert "const recordings = detail.recordings || [];" in detail
    # 录像链接与导出都直接使用后端返回的 url。
    assert "href: item.url" in detail
    assert "window.open(first.url, '_blank', 'noopener');" in detail
    assert "recordings.length" in detail
    # 无绑定时的如实说明来自词表，不是写死在页面里的。
    assert "t('events.recordingNone')" in detail
    assert copy["events.recordingNone"] == "没有相关录像"
    # 旧界面直拼 /api/recordings/ 的写法随页面退场。
    assert "/api/recordings/" not in detail


# ---- HTTP 层（进程内 Handler 驱动，与既有事件 API 测试同口径，零网络） ----

import io
import json

from scam.server import WorkbenchHandler


class _HandlerProbe(WorkbenchHandler):
    """进程内最小 Handler 驱动：零网络、零线程。"""

    def __init__(self, method, path, state):
        self.command = method
        self.path = path
        self.headers = {"Content-Length": "0"}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
        from types import SimpleNamespace
        return SimpleNamespace(state=self._state)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def body_json(self):
        raw = self.wfile.getvalue()
        start = raw.find(b"{")
        return json.loads(raw[start:]) if start >= 0 else {}


def _get_detail(state, event_id):
    handler = _HandlerProbe("GET", "/api/event-facts/" + event_id, state)
    handler.do_GET()
    return handler.status, handler.body_json()


def test_http_detail_without_clip_has_null_recording(tmp_path):
    db_path = _make_fact(tmp_path)
    status, detail = _get_detail(WorkbenchState(db_path), "e1")
    assert status == 200
    assert detail["recording"] is None
    assert "clip_asset_id" not in detail, "内部字段不得经 HTTP 下发"
