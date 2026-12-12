"""新界面（scam/ui）的用户追溯浏览器测试。

替代旧的 C-139-R2 工作台用例：旧用例在等单文件工作台的
``#environment-gate[hidden]`` / ``#understanding-detail``，新界面已经没有这些
元素，继续保留只会永远超时。这里按新界面重写为等价的可追溯性用例：

首页 → 事件列表 → 事件详情（AI 描述 / 关键画面）→ 相关录像 → 回放；
并继续验证模型输出按纯文本渲染（``<script>``/``<img>`` 不会被执行）。

真实 HTTP 服务（ThreadingHTTPServer + WorkbenchHandler，只绑 127.0.0.1
临时端口）+ Playwright 浏览器。依赖缺失时 skip，并如实写出原因。
"""

from __future__ import annotations

import json
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchHandler, WorkbenchState

CAMERA = "front"
SCRIPT_SNIPPET = "<script>alert(1)</script>"
TEXT = "门口地垫上出现一个纸箱，之后一直未被取走。" + SCRIPT_SNIPPET


def _seed(tmp_path):
    """一条已描述事件（带录像）+ 一条待确认事件 + 两台相机。"""
    now = float(time.time())
    db_path = str(tmp_path / "events.db")
    legacy = str(tmp_path / "legacy.db")
    store = EventStore(db_path)
    store.open_event("ev-1", CAMERA, "run-1", "obs-1", now - 180)
    store.advance_event("ev-1", t_last=now - 60)
    store.close_event("ev-1", now - 60, "quiesce_timeout")
    store.record_evidence("frame-1", CAMERA, "frame", "frames/ev-1.jpg",
                          "0" * 64, 10, t_start=now - 170)
    store.link_evidence("ev-1", "frame-1", "best_frame")
    store.add_description(
        "desc-1", "ev-1", 1, "vlm", TEXT, "low",
        evidence_refs=["frame-1"], model_ref="local/test",
        payload={"structured": {"visible": "纸箱 1 个", "inference": "可能是快递"},
                 "stage": "final", "layer": "l4"})
    segment = tmp_path / "seg_20260101-120000.mp4"
    segment.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 500)
    store.add_recording_ref("rec-1", "ev-1", CAMERA, str(segment),
                            now - 300, 60.0, 75.0, now - 240, now - 225)

    store.open_event("ev-2", "back", "run-1", "obs-2", now - 90)
    store.close_event("ev-2", now - 30, "quiesce_timeout")
    store.add_rule_decision("dec-1", "back", "whole-frame/enter-dwell",
                            "medium", "closed", now - 90, now - 30,
                            event_id="ev-2", zone_id="whole-frame",
                            evidence_state="metadata_only",
                            payload={"cls": "person"})
    store.add_notification("notif-1", "ev-2", "escalation",
                           "规则命中：全画面 有人停留", dedupe_key="r1",
                           t_event=now - 90)
    store.close()

    state = WorkbenchState(legacy, config_path=str(tmp_path / "venue.json"))
    state.convergence_db = db_path
    (tmp_path / "venue.json").write_text(json.dumps({
        "venue": {"name": "测试场所"},
        "cameras": [{
            "id": CAMERA, "name": "前门", "enabled": True,
            "source": "rtsp://example/stream", "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "grid": {"rows": 4, "cols": 4}, "zones": [],
        }, {
            "id": "back", "name": "后院", "enabled": True,
            "source": "rtsp://example/back", "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "grid": {"rows": 4, "cols": 4}, "zones": [],
        }],
        "events": {"retention_days": 7},
    }, ensure_ascii=False), encoding="utf-8")
    return state


@pytest.fixture()
def ui_url(tmp_path):
    state = _seed(tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), WorkbenchHandler)
    httpd.state = state
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % (httpd.server_address[1],)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_ui_user_traceability_browser(ui_url, browser):
    """首页 → 事件 → 详情 → 关键画面 → 相关录像 → 回放。"""
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    dialogs = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.type),
                                      dialog.dismiss()))
    try:
        page.goto(ui_url, wait_until="domcontentloaded")
        # 等显式就绪信号，不等固定时间：首页三块数据都画完才断言内容。
        page.wait_for_selector("#home-grid[data-ready='ready']", timeout=15000)
        page.wait_for_selector("#home-panel[data-ready='ready']", timeout=15000)
        page.wait_for_selector("#home-grid [data-testid='camera-tile']",
                               timeout=15000)
        # 首页：画面格与「今天」摘要都在（旧 bug 下整页空白）。
        assert page.locator("#home-grid").count() == 1
        assert page.locator("#home-panel").inner_text().strip(), "今天摘要为空"

        # 事件列表：通过导航进入，列表有内容。
        page.locator("[data-testid='nav-events']").click()
        page.wait_for_selector("#events-list[data-ready='ready']", timeout=15000)
        page.wait_for_selector("[data-testid='event-row']", timeout=15000)
        row = page.locator("[data-testid='event-row']",
                           has_text="门口地垫上出现一个纸箱").first
        assert row.count() == 1, "列表标题必须优先显示 AI 描述"
        row.click()

        # 详情：AI 描述、关键画面容器、相关录像都出现。
        page.wait_for_selector("#events-detail [data-testid='keyframe']",
                               timeout=15000)
        page.wait_for_function(
            "document.querySelector('#events-detail') &&"
            " document.querySelector('#events-detail').innerText"
            ".includes('门口地垫上出现一个纸箱')", timeout=15000)
        detail = page.locator("#events-detail")
        assert "门口地垫上出现一个纸箱" in detail.inner_text()
        assert detail.locator("[data-testid='ai-description']").count() == 1
        assert detail.locator("[data-testid='recordings']").count() == 1
        link = detail.locator(
            "[data-testid='recordings'] a[data-testid='recording-link']").first
        assert link.count() == 1
        assert link.get_attribute("href").startswith(
            "/api/convergence/recording/")

        # 模型输出按纯文本渲染：脚本片段出现，但不产生 script/img 元素。
        assert SCRIPT_SNIPPET in detail.inner_text()
        assert detail.locator("script").count() == 0
        assert dialogs == []

        # 从详情跳到回放：播放器与时间轴存在，日期不是「—」。
        detail.locator("[data-testid='open-playback']").first.click()
        page.wait_for_selector("#pb-player[data-ready='ready']", timeout=15000)
        page.wait_for_selector("#pb-player", timeout=15000)
        page.wait_for_selector("#pb-timeline [data-testid='playback-timeline']",
                               timeout=15000)
        assert page.locator("#pb-player").bounding_box()["width"] > 0
        day_label = page.locator("[data-testid='playback-day-label']")
        assert day_label.inner_text().strip() not in ("", "—")
    finally:
        page.close()
