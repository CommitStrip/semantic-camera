"""Linux 原生桌面壳（scam/linux_desktop.py）单元测试与合同对拍。

全程在 QT_QPA_PLATFORM=offscreen 下运行，不依赖显示服务器，不连网。
其中 States 测试采用「抽样对拍，非全量」策略，对照 scam/ui/js/lib/states.js
源码注释逐条校验关键分支（就绪 / 离线 / 检测不可用 / 待确认 / 失败 / 未知）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scam import linux_desktop as ld
from tests.ui_assets import copy_flat


@pytest.fixture(scope="session")
def qt_app():
    """在首次 import PySide6 之前设置 QT_QPA_PLATFORM=offscreen。"""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_copy_parser_matches_ui_assets_copy_flat():
    """① _load_copy 解析结果与 tests/ui_assets.copy_flat 全量键集对拍一致。

    注：ui_assets.copy_flat() 为按行解析，遇到 copy.js 中跨行 ``+ '...'`` 拼接
    只保留首行；_load_copy() 完整拼接多行字符串，因此首行前缀必然完全一致。
    """
    parsed = ld._load_copy()
    flat_desktop = ld._flatten_copy(parsed)
    flat_ref = copy_flat()

    assert set(flat_desktop.keys()) == set(flat_ref.keys())
    for key, expected in flat_ref.items():
        actual = flat_desktop[key]
        assert actual == expected or actual.startswith(expected), (
            f"copy mismatch at {key}: {actual!r} vs {expected!r}"
        )


def test_nav_five_items_and_no_advanced(qt_app):
    """② 导航 5 项标签与 test_workbench_layout 合同一致（5 项、无「高级」）。"""
    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        assert tuple(win.nav_buttons.keys()) == (
            "home",
            "events",
            "playback",
            "devices",
            "settings",
        )
        assert len(win.nav_buttons) == 5
        labels = [btn.text() for btn in win.nav_buttons.values()]
        copy_dict = ld._load_copy()
        expected_labels = [
            copy_dict["nav"]["home"],
            copy_dict["nav"]["events"],
            copy_dict["nav"]["playback"],
            copy_dict["nav"]["devices"],
            copy_dict["nav"]["settings"],
        ]
        assert labels == expected_labels
        assert all("高级" not in label for label in labels)
        for key in ("home", "events", "playback", "devices", "settings"):
            assert win.nav_buttons[key].isEnabled() is True
    finally:
        win.close()


def test_main_window_offscreen_geometry_and_flags(qt_app):
    """③ MainWindow offscreen 实例化：frameless flag、导航宽 72、顶栏高 56、栈页存在。"""
    from PySide6.QtCore import Qt

    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        assert bool(win.windowFlags() & Qt.WindowType.FramelessWindowHint)
        assert win.nav_rail.width() == 72
        assert win.topbar.height() == 56
        assert win.content_stack.count() >= 2
        assert win.content_stack.widget(0) is win.home_page
        assert win.content_stack.widget(1) is win.not_ready_page
        assert win.title_label.text() == ld._load_copy()["app"]["name"]
    finally:
        win.close()


def test_states_sampling_against_states_js():
    """④ States 关键映射抽样对拍（抽样对拍，非全量，对照 states.js 源码语义）。"""
    copy_dict = ld._load_copy()
    states = ld.States(copy_dict)

    # 摄像头：detector_unavailable 必须先于 online 判断（即使 online=True）
    assert (
        states.camera_status_of({"state": "detector_unavailable", "online": True})
        == "detector_unavailable"
    )
    # 摄像头：在线 / 卡顿 / 离线 / 停用
    assert states.camera_status_of({"state": "online", "online": True}) == "online"
    assert states.camera_status_of({"state": "online", "online": False}) == "stalled"
    assert states.camera_status_of({"state": "offline", "online": False}) == "offline"
    assert states.camera_status_of({"enabled": False, "state": "online"}) == "disabled"
    assert states.camera_status_of(None) == "offline"

    # 事件：pending / confirmed / open(analyzing) / failed / delivered / 未知
    assert states.event_status_of({"pending": True}) == "pending"
    assert states.event_status_of({"confirmed": True}) == "confirmed"
    assert states.event_status_of({"state": "open"}) == "analyzing"
    assert states.event_status_of({"state": "open", "queued": True}) == "queued"
    assert (
        states.event_status_of(
            {"understanding": {"state": "not_described", "reason": "provider_unavailable"}}
        )
        == "failed"
    )
    assert states.event_status_of("closed", delivered=True) == "delivered"
    assert states.event_status_of("some_unseen_state") == "unknown"

    # status_pill：正常 / 离线 / 待确认 / 未知 key 显式走「状态未知」
    bg_ok, fg_ok, txt_ok = states.status_pill("app", "ok")
    assert txt_ok == copy_dict["state"]["app"]["allNormal"]
    assert fg_ok == "#3DBA6F" and bg_ok

    bg_off, fg_off, txt_off = states.status_pill("camera", "offline")
    assert txt_off == copy_dict["state"]["camera"]["offline"]
    assert fg_off == "#F0524F" and bg_off

    _, _, txt_pend = states.status_pill("event", "pending")
    assert txt_pend == copy_dict["state"]["event"]["pending"]

    _, fg_unk, txt_unk = states.status_pill("event", "nonexistent_key")
    assert txt_unk == copy_dict["state"]["event"]["unknown"]
    assert fg_unk == "#8A929C"


def test_desktop_api_parsing_with_fake_payloads():
    """⑤ DesktopApi 注入假 payload（不连网）：ready 三态、cameras 白名单、today_summary。"""

    def make_api(routes: dict[str, tuple[int, object]]):
        def _requester(method: str, path: str) -> tuple[int, bytes]:
            assert method == "GET"
            if path not in routes:
                raise OSError("connection refused")
            status, payload = routes[path]
            if isinstance(payload, bytes):
                return status, payload
            return status, json.dumps(payload).encode("utf-8")

        return ld.DesktopApi(requester=_requester)

    # ready 三态：ready / starting / unavailable
    assert (
        make_api({"/api/ready": (200, {"ready": True, "database": True, "runtime": True})})
        .ready()["status"]
        == "ready"
    )
    assert (
        make_api(
            {"/api/ready": (503, {"ready": False, "starting": True, "stage": "loading"})}
        )
        .ready()["status"]
        == "starting"
    )
    assert make_api({}).ready()["status"] == "unavailable"

    # cameras 白名单子集过滤（剔除未知敏感字段如 rtsp_url / password）
    cam_api = make_api(
        {
            "/api/ui/cameras": (
                200,
                [
                    {
                        "id": "front",
                        "name": "门口",
                        "state": "online",
                        "online": True,
                        "enabled": True,
                        "has_frame": True,
                        "rtsp_url": "rtsp://secret:pass@10.0.0.1/stream",
                        "internal_secret": "do-not-leak",
                    }
                ],
            )
        }
    )
    cams = cam_api.cameras()
    assert len(cams) == 1
    assert cams[0]["id"] == "front"
    assert "rtsp_url" not in cams[0]
    assert "internal_secret" not in cams[0]
    assert set(cams[0].keys()).issubset(set(ld.CAMERA_WHITELIST_FIELDS))

    # today_summary：by_hour 长度 24、by_category 五分类
    summary_api = make_api(
        {
            "/api/summary/today": (
                200,
                {
                    "available": True,
                    "day": "2026-12-02",
                    "total": 5,
                    "pending": 1,
                    "online": 2,
                    "camera_total": 2,
                    "by_hour": [0] * 10 + [3, 2],
                    "by_category": {"person": 3, "vehicle": 2},
                },
            )
        }
    )
    summary = summary_api.today_summary()
    assert summary["available"] is True
    assert isinstance(summary["by_hour"], list) and len(summary["by_hour"]) == 24
    assert summary["by_hour"][10] == 3 and summary["by_hour"][23] == 0
    assert set(summary["by_category"].keys()) == {
        "object",
        "vehicle",
        "animal",
        "person",
        "scene",
    }
    assert summary["by_category"]["person"] == 3
    assert summary["by_category"]["animal"] == 0


def test_source_forbids_webengine_and_system_tray():
    """⑥ 禁令自检：scam/linux_desktop.py 源码不得出现禁用组件字样。"""
    src = Path(ld.__file__).read_text(encoding="utf-8")
    assert "QtWebEngine" not in src
    assert "QSystemTrayIcon" not in src


def test_desktop_api_events_page_and_detail():
    """⑦ DesktopApi.events_page 与 event_detail：查询参数透传、容错与字段子集过滤。"""
    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path.startswith("/api/ui/events?"):
            return (
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "event_id": "ev-1",
                                "camera_name": "门口",
                                "state": "pending",
                                "category": "person",
                                "text": "门口出现人员",
                                "t_start": "2026-12-02T09:10:00",
                                "internal_token": "secret",
                            }
                        ],
                        "next_cursor": "abc",
                    }
                ).encode("utf-8"),
            )
        if path == "/api/ui/events":
            return 200, json.dumps({}).encode("utf-8")
        if path == "/api/ui/events/ev-1":
            return (
                200,
                json.dumps(
                    {
                        "analysis": "门口有人停留约 5 秒",
                        "recordings": [{"id": "rec-1", "duration_s": 12}],
                        "unexpected": "drop-me",
                    }
                ).encode("utf-8"),
            )
        return 404, b""

    api = ld.DesktopApi(requester=_requester)

    # items / next_cursor 缺失容错
    empty_page = api.events_page()
    assert empty_page == {"items": [], "next_cursor": None}

    # 带 cursor 与筛选参数
    page = api.events_page(
        cursor="abc",
        camera="front",
        category="person",
        state="pending",
        day="today",
    )
    assert "cursor=abc" in seen_paths[-1]
    assert "camera=front" in seen_paths[-1]
    assert "category=person" in seen_paths[-1]
    assert "state=pending" in seen_paths[-1]
    assert "day=today" in seen_paths[-1]
    assert page["next_cursor"] == "abc"
    assert len(page["items"]) == 1
    assert set(page["items"][0].keys()) == set(ld.EVENT_CARD_FIELDS)
    assert "internal_token" not in page["items"][0]

    # event_detail 仅保留实际存在的块，不编造缺键
    detail = api.event_detail("ev-1")
    assert set(detail.keys()) == {"analysis", "recordings"}
    assert detail["analysis"] == "门口有人停留约 5 秒"
    assert len(detail["recordings"]) == 1


def test_events_page_filters_present_and_default_labels(qt_app):
    """⑧ 事件页四筛选 QComboBox 在场且首项文案正确，筛选变更重置 cursor 重新拉取。"""
    from urllib.parse import parse_qs, urlparse
    from PySide6.QtWidgets import QComboBox

    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path == "/api/ui/cameras":
            return 200, json.dumps([]).encode("utf-8")
        if path.startswith("/api/ui/events"):
            return 200, json.dumps({"items": [], "next_cursor": None}).encode("utf-8")
        return 404, b""

    copy_dict = ld._load_copy()
    api = ld.DesktopApi(requester=_requester)
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=api, copy=copy_dict)
    try:
        page.populate_cameras()
        for combo in (
            page.date_filter,
            page.camera_filter,
            page.category_filter,
            page.status_filter,
        ):
            assert isinstance(combo, QComboBox)

        assert page.date_filter.itemText(0) == copy_dict["events"]["filterDateAll"]
        assert page.camera_filter.itemText(0) == copy_dict["events"]["filterCameraAll"]
        assert (
            page.category_filter.itemText(0)
            == copy_dict["events"]["filterCategoryAll"]
        )
        assert page.status_filter.itemText(0) == copy_dict["events"]["filterStatusAll"]
        status_texts = [
            page.status_filter.itemText(i) for i in range(page.status_filter.count())
        ]
        assert status_texts == [
            copy_dict["events"]["filterStatusAll"],
            copy_dict["events"]["filterStatusPending"],
            copy_dict["events"]["filterStatusConfirmed"],
            copy_dict["events"]["filterStatusUnfinished"],
        ]

        # 筛选变更：触发 events_page 且不携带旧 cursor
        page._cursor = "stale-cursor"
        page.status_filter.setCurrentIndex(1)
        assert seen_paths[-1].startswith("/api/ui/events")
        qs = parse_qs(urlparse(seen_paths[-1]).query)
        assert qs.get("state") == ["pending"]
        assert "cursor" not in qs
    finally:
        page.close()


def test_events_page_list_and_load_more_pagination(qt_app):
    """⑨ 事件列表渲染、点击加载更多透传 cursor='abc'、next_cursor=None 时隐藏按钮。"""
    from urllib.parse import parse_qs, urlparse

    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path.startswith("/api/ui/events"):
            qs = parse_qs(urlparse(path).query)
            if qs.get("cursor") == ["abc"]:
                return (
                    200,
                    json.dumps(
                        {
                            "items": [
                                {
                                    "event_id": "ev-3",
                                    "camera_name": "后门",
                                    "state": "confirmed",
                                    "category": "vehicle",
                                    "text": "车辆经过",
                                    "t_start": "2026-12-02T09:15:00",
                                }
                            ],
                            "next_cursor": None,
                        }
                    ).encode("utf-8"),
                )
            return (
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "event_id": "ev-1",
                                "camera_name": "门口",
                                "state": "pending",
                                "category": "person",
                                "text": "门口出现人员",
                                "t_start": "2026-12-02T09:10:00",
                            },
                            {
                                "event_id": "ev-2",
                                "camera_name": "院子",
                                "state": None,
                                "category": None,
                                "text": None,
                                "t_start": "2026-12-02T09:11:00",
                            },
                        ],
                        "next_cursor": "abc",
                    }
                ).encode("utf-8"),
            )
        return 404, b""

    copy_dict = ld._load_copy()
    api = ld.DesktopApi(requester=_requester)
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=api, copy=copy_dict)
    try:
        page.show()
        page.load_events()

        assert page.event_list.count() == 2
        assert (
            page.event_list.item(0).text()
            == "12-02 09:10 · 门口 · person · pending\n门口出现人员"
        )
        assert page.event_list.item(1).text() == "12-02 09:11 · 院子"
        assert page.load_more_btn.text() == copy_dict["events"]["loadMore"]
        assert page.load_more_btn.isVisible() is True

        page.load_more_btn.click()
        last_qs = parse_qs(urlparse(seen_paths[-1]).query)
        assert last_qs.get("cursor") == ["abc"]
        assert page.event_list.count() == 3
        assert page.load_more_btn.isVisible() is False
        assert page.no_more_label.isVisible() is False
    finally:
        page.close()


def test_events_page_detail_blocks_and_select_hint(qt_app):
    """⑩ 详情面板按 EVENT_DETAIL_BLOCKS 只画存在块，analysis 截断 400 字，无选中显示 selectHint。"""

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if path == "/api/ui/events":
            return (
                200,
                json.dumps(
                    {
                        "items": [
                            {
                                "event_id": "ev-1",
                                "camera_name": "门口",
                                "state": "pending",
                                "category": "person",
                                "text": "门口出现人员",
                                "t_start": "2026-12-02T09:10:00",
                            }
                        ],
                        "next_cursor": None,
                    }
                ).encode("utf-8"),
            )
        if path == "/api/ui/events/ev-1":
            return (
                200,
                json.dumps(
                    {
                        "analysis": "A" * 450,
                        "recordings": [{"id": "rec-1"}, {"id": "rec-2"}],
                    }
                ).encode("utf-8"),
            )
        return 404, b""

    copy_dict = ld._load_copy()
    api = ld.DesktopApi(requester=_requester)
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=api, copy=copy_dict)
    try:
        page.show()
        page.load_events()

        # 无选中时显示 selectHint
        assert page.event_list.currentRow() == -1
        assert page.detail_hint_label.isVisible() is True
        assert page.detail_hint_label.text() == copy_dict["events"]["selectHint"]
        assert page.detail_blocks == {}

        # 选中事件后只呈现 analysis 与 recordings 两块
        page.event_list.setCurrentRow(0)
        assert list(page.detail_blocks.keys()) == ["analysis", "recordings"]
        assert page.detail_hint_label.isVisible() is False
        assert page.detail_blocks["analysis"].text() == "A" * 400
        assert page.detail_blocks["recordings"].text() == (
            copy_dict["events"]["relatedRecording"] + " · 2"
        )

        # 取消选中回到 selectHint
        page.event_list.setCurrentItem(None)
        assert page.detail_hint_label.isVisible() is True
        assert page.detail_blocks == {}
    finally:
        page.close()


def test_main_window_events_nav_enabled_and_stack_switch(qt_app):
    """⑪ 「事件」导航项已启用且可与首页在 QStackedWidget 之间切换。"""
    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        assert win.nav_buttons["events"].isEnabled() is True
        assert isinstance(win.events_page, ld.get_events_page_class())
        assert win.content_stack.currentWidget() is win.home_page

        win.nav_buttons["events"].click()
        assert win.content_stack.currentWidget() is win.events_page
        assert win.nav_buttons["events"].property("active") == "true"
        assert win.nav_buttons["home"].property("active") == "false"

        win.nav_buttons["home"].click()
        assert win.content_stack.currentWidget() is win.home_page
        assert win.nav_buttons["home"].property("active") == "true"
        assert win.nav_buttons["events"].property("active") == "false"
    finally:
        win.close()


def test_playback_page_instantiation_tracks_and_event_list(qt_app):
    """⑫ 回放页实例化：日期选择默认当天、时间轴两轨在场、当天事件列表在场，且主窗导航可切换。"""
    from PySide6.QtCore import QDate
    from PySide6.QtWidgets import QDateEdit, QListWidget, QWidget

    copy_dict = ld._load_copy()
    PlaybackPage = ld.get_playback_page_class()
    page = PlaybackPage(copy=copy_dict)
    try:
        assert isinstance(page.date_edit, QDateEdit)
        assert page.date_edit.date() == QDate.currentDate()
        assert isinstance(page.timeline.events_track, QWidget)
        assert isinstance(page.timeline.recording_track, QWidget)
        assert isinstance(page.event_list, QListWidget)
    finally:
        page.close()

    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        assert win.nav_buttons["playback"].isEnabled() is True
        assert isinstance(win.playback_page, PlaybackPage)
        win.nav_buttons["playback"].click()
        assert win.content_stack.currentWidget() is win.playback_page
        assert win.nav_buttons["playback"].property("active") == "true"
    finally:
        win.close()


def test_playback_page_renders_timeline_segments_gaps_and_events(qt_app):
    """⑬ 注入 2 available 段 + 1 缺口段 + 2 事件：断言轨块数、缺口表示、同行渲染与空态文案。"""
    copy_dict = ld._load_copy()
    PlaybackPage = ld.get_playback_page_class()
    page = PlaybackPage(copy=copy_dict)
    base_ts = 1764633600.0  # 2025-12-02 00:00:00 UTC
    payload = {
        "day": "2026-12-02",
        "start": base_ts,
        "end": base_ts + 3600.0,
        "camera": "front",
        "available": True,
        "coverage": [
            {
                "start": base_ts,
                "end": base_ts + 1200.0,
                "ref_id": "rec-1",
                "available": True,
                "reason": None,
                "offset_start_s": 0.0,
                "offset_end_s": 1200.0,
                "url": "/api/convergence/recording/rec-1#t=0.0,1200.0",
            },
            {
                "start": base_ts + 1200.0,
                "end": base_ts + 2400.0,
                "ref_id": "rec-gap",
                "available": False,
                "reason": "camera_offline",
                "offset_start_s": 0.0,
                "offset_end_s": 1200.0,
                "url": None,
            },
            {
                "start": base_ts + 2400.0,
                "end": base_ts + 3600.0,
                "ref_id": "rec-2",
                "available": True,
                "reason": None,
                "offset_start_s": 10.0,
                "offset_end_s": 1210.0,
                "url": "/api/convergence/recording/rec-2#t=10.0,1210.0",
            },
        ],
        "events": [
            {
                "event_id": "ev-1",
                "camera_name": "门口",
                "state": "pending",
                "pending": True,
                "category": "person",
                "text": "门口出现人员",
                "t_start": base_ts + 300.0,
                "t_end": base_ts + 360.0,
            },
            {
                "event_id": "ev-2",
                "camera_name": "门口",
                "state": "confirmed",
                "pending": False,
                "category": "vehicle",
                "text": "门口车辆经过",
                "t_start": base_ts + 2600.0,
                "t_end": base_ts + 2640.0,
            },
        ],
    }
    try:
        page.show()
        page.apply_timeline(payload, fetch_frames=False)

        assert len(page.timeline.coverage_blocks) == 3
        assert len(page.timeline.available_blocks) == 2
        assert len(page.timeline.gap_blocks) == 1
        gap_block = page.timeline.gap_blocks[0]
        assert gap_block.is_gap is True
        assert gap_block.property("segment_kind") == "gap"
        assert gap_block.reason == "camera_offline"
        assert copy_dict["playback"]["legendGap"] in gap_block.toolTip()

        assert len(page.timeline.event_blocks) == 2
        assert page.event_list.count() == 2
        assert (
            page.event_list.item(0).text()
            == __import__("datetime").datetime.fromtimestamp(
                base_ts + 300.0
            ).strftime("%m-%d %H:%M") + " · 门口 · person · pending\n门口出现人员"
        )
        assert page.empty_state_label.isVisible() is False

        # 当天无录像且无事件时如实显示 COPY 空态文案
        page.apply_timeline(
            {
                "day": "2026-12-02",
                "start": base_ts,
                "end": base_ts + 3600.0,
                "available": True,
                "coverage": [],
                "events": [],
            },
            fetch_frames=False,
        )
        assert page.empty_state_label.isVisible() is True
        assert copy_dict["playback"]["noRecording"] in page.empty_state_label.text()
        assert copy_dict["playback"]["eventListEmpty"] in page.empty_state_label.text()
    finally:
        page.close()


def test_playback_page_degraded_mode_without_media_backend(qt_app):
    """⑭ 无 QMediaPlayer 后端时自动降级为关键帧静帧展示，页面完整渲染且降级说明可见。"""
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage

    # 构造一张 4x4 内存 PNG 作为事件关键帧响应
    img = QImage(4, 4, QImage.Format.Format_ARGB32)
    img.fill(QColor("#3DBA6F"))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    png_bytes = bytes(buf.data())

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if path == "/api/convergence/keyframe/kf-1":
            return 200, png_bytes
        return 404, b""

    copy_dict = ld._load_copy()
    api = ld.DesktopApi(requester=_requester)
    PlaybackPage = ld.get_playback_page_class()
    page = PlaybackPage(
        api=api,
        copy=copy_dict,
        media_backend_factory=lambda _parent: (None, None, None, "backend_unavailable"),
    )
    base_ts = 1764633600.0
    payload = {
        "day": "2026-12-02",
        "start": base_ts,
        "end": base_ts + 3600.0,
        "camera": "front",
        "available": True,
        "coverage": [
            {
                "start": base_ts,
                "end": base_ts + 1800.0,
                "available": True,
                "reason": None,
                "offset_start_s": 0.0,
                "offset_end_s": 1800.0,
                "url": "/api/convergence/recording/rec-1#t=0.0,1800.0",
            }
        ],
        "events": [
            {
                "event_id": "ev-kf",
                "camera_name": "门口",
                "state": "confirmed",
                "category": "person",
                "text": "关键帧事件",
                "t_start": base_ts + 100.0,
                "t_end": base_ts + 120.0,
                "thumb_url": "/api/convergence/keyframe/kf-1",
            }
        ],
    }
    try:
        page.show()
        page.apply_timeline(payload)

        assert page.player_degraded is True
        assert page.media_player is None
        assert page.play_btn.isEnabled() is False
        assert page.degraded_notice_label.isVisible() is True
        assert copy_dict["playback"]["noVideoSupport"] in page.degraded_notice_label.text()
        assert page.still_frame_label.isVisible() is True
        pix = page.still_frame_label.pixmap()
        assert pix is not None and not pix.isNull()
        assert len(page.timeline.coverage_blocks) == 1
        assert len(page.timeline.event_blocks) == 1
        assert page.event_list.count() == 1
    finally:
        page.close()


def test_desktop_api_playback_timeline_parsing_and_missing_coverage():
    """⑮ DesktopApi.playback_timeline：路径透传、字段解析与 coverage 缺键容错返回空列表。"""
    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path == "/api/playback/timeline?day=2026-12-02":
            return (
                200,
                json.dumps(
                    {
                        "day": "2026-12-02",
                        "start": 1000.0,
                        "end": 4600.0,
                        "available": True,
                        "events": [
                            {
                                "event_id": "ev-1",
                                "camera_name": "门口",
                                "state": "pending",
                                "category": "person",
                                "text": "门口出现人员",
                                "t_start": 1200.0,
                                "t_end": 1230.0,
                            }
                        ],
                        "coverage": [
                            {
                                "start": 1000.0,
                                "end": 2200.0,
                                "ref_id": "rec-1",
                                "available": True,
                                "reason": None,
                                "offset_start_s": 5.0,
                                "offset_end_s": 1205.0,
                                "url": "/api/convergence/recording/rec-1#t=5.0,1205.0",
                            },
                            {
                                "start": 2200.0,
                                "end": 2800.0,
                                "ref_id": "rec-2",
                                "available": False,
                                "reason": "recording_missing",
                                "offset_start_s": 0.0,
                                "offset_end_s": 600.0,
                                "url": None,
                            },
                        ],
                    }
                ).encode("utf-8"),
            )
        if path == "/api/playback/timeline?day=2026-12-01":
            # coverage 与 events 键均缺失
            return 200, json.dumps({"day": "2026-12-01", "available": True}).encode("utf-8")
        if path == "/api/playback/timeline?day=2026-11-30":
            # coverage 为非法类型 None
            return (
                200,
                json.dumps({"day": "2026-11-30", "coverage": None, "events": None}).encode(
                    "utf-8"
                ),
            )
        return 404, b""

    api = ld.DesktopApi(requester=_requester)

    tl = api.playback_timeline("2026-12-02")
    assert seen_paths[-1] == "/api/playback/timeline?day=2026-12-02"
    assert tl["available"] is True
    assert len(tl["events"]) == 1
    assert tl["events"][0]["event_id"] == "ev-1"
    assert len(tl["coverage"]) == 2
    assert tl["coverage"][0]["available"] is True
    assert tl["coverage"][0]["offset_start_s"] == 5.0
    assert tl["coverage"][0]["offset_end_s"] == 1205.0
    assert tl["coverage"][0]["url"] == "/api/convergence/recording/rec-1#t=5.0,1205.0"
    assert tl["coverage"][1]["available"] is False
    assert tl["coverage"][1]["reason"] == "recording_missing"

    # coverage 缺键容错返回空列表
    missing_cov = api.playback_timeline("2026-12-01")
    assert missing_cov["coverage"] == []
    assert missing_cov["events"] == []

    # coverage=None 容错返回空列表
    null_cov = api.playback_timeline("2026-11-30")
    assert null_cov["coverage"] == []
    assert null_cov["events"] == []

    # 404 容错返回空列表
    not_found = api.playback_timeline("1999-01-01")
    assert not_found["coverage"] == []
    assert not_found["events"] == []
    assert not_found["available"] is False


class _DevicesStubApi:
    """设备页/设置页测试桩：注入行数据并记录 POST 调用。"""

    def __init__(self, rows=None, view=None, runs=None):
        self.rows = rows if rows is not None else []
        self.view = view if view is not None else {}
        self.posts: list[tuple[str, Any]] = []
        # 文件分析运行（解法⑤设置页块）
        self.runs = list(runs or [])
        self.reanalyze_result = (200, {"ok": True, "state": "closed"})
        self.reanalyze_calls: list[dict] = []
        self.analyze_runs_calls: list[str] = []

    def cameras(self):
        return [dict(r) for r in self.rows]

    def ready(self):
        return {"status": "ready", "ready": True}

    def frame_bytes(self, cam):
        return None

    def update_camera(self, payload):
        self.posts.append(("update", payload))
        return 200, {"ok": True}

    def delete_camera(self, camera_id):
        self.posts.append(("delete", camera_id))
        return 200, {"ok": True}

    def create_camera(self, payload):
        self.posts.append(("create", payload))
        return 200, {"ok": True}

    def probe_camera(self, payload):
        self.posts.append(("probe", payload))
        return 200, {"ok": True, "width": 1280, "height": 720}

    def zones(self, camera_id):
        return {"zones": [{"id": "z1", "name": "门口", "cells": [1, 2, 3]}]}

    def settings_view(self):
        return dict(self.view)

    def save_settings(self, payload):
        self.posts.append(("settings", payload))
        return 200, {"ok": True}

    def storage_usage(self):
        return {"path": "/data", "used": 1024, "free": 2048, "cached": True}

    def rules_view(self):
        return {"rules": list(self.view.get("rules") or [])}

    def venue_facts(self):
        return {"facts": list(self.view.get("facts") or [])}

    def analyze_runs(self, path):
        self.analyze_runs_calls.append(path)
        return {"camera_id": "file-abc12345", "runs": [dict(r) for r in self.runs]}

    def reanalyze(self, path, camera_id=None):
        self.reanalyze_calls.append({"path": path, "camera_id": camera_id})
        return self.reanalyze_result


def test_devices_page_counts_cards_and_meta(qt_app):
    """⑮ 设备页：分状态计数行（online/detector_unavailable/offline/disabled 分开）+ 卡片数 + meta 文案。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    rows = [
        {"id": "cam-a", "name": "门口", "named": True, "state": "online",
         "online": True, "recording": True, "today_events": 3},
        {"id": "cam-b", "name": None, "named": False,
         "state": "detector_unavailable", "online": True,
         "detector_unavailable": True, "detector_detail": "模型缺失",
         "today_events": 0},
        {"id": "cam-c", "name": "后院", "named": True, "state": "offline",
         "online": False, "today_events": 0},
        {"id": "cam-d", "name": "车库", "named": True, "state": "disabled",
         "enabled": False, "today_events": 0},
    ]
    page = DevicesPage(_DevicesStubApi(rows), ld.States(copy_dict))
    try:
        page.reload_rows()
        assert page.count_label.text() == copy_dict["devices"]["countLine"].format(
            total=4
        )
        detail = page.count_detail_label.text()
        assert copy_dict["devices"]["countOnline"].format(n=1) in detail
        assert (
            copy_dict["devices"]["countDetectorUnavailable"].format(n=1) in detail
        )
        assert copy_dict["devices"]["countOffline"].format(n=1) in detail
        assert copy_dict["devices"]["countDisabled"].format(n=1) in detail
        assert page.grid.count() == 4
    finally:
        page.close()


def test_devices_page_empty_state(qt_app):
    """⑯ 零相机：如实显示 devices.empty + emptyHint，不画卡片。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    page = DevicesPage(_DevicesStubApi([]), ld.States(copy_dict))
    try:
        page.reload_rows()
        assert page.grid.count() == 0
        assert copy_dict["devices"]["empty"] in page.body_label.text()
        assert copy_dict["devices"]["emptyHint"] in page.body_label.text()
    finally:
        page.close()


def test_devices_detail_save_and_delete(qt_app):
    """⑰ 详情对话框：保存走 update（含 enabled），删除带确认走 delete；关注区域只读列表。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    row = {"id": "cam-a", "name": "门口", "named": True, "state": "online",
           "online": True, "source_kind": "network", "today_events": 1}
    api = _DevicesStubApi([row])
    page = DevicesPage(api, ld.States(copy_dict))
    page.reload_rows()
    page.confirm_delete = False  # 测试注入：跳过 QMessageBox 阻塞
    try:
        dialog = page._build_detail_dialog(page.rows[0])
        from PySide6.QtWidgets import QLineEdit

        name_input = dialog.findChild(QLineEdit)
        assert name_input is not None and name_input.text() == "门口"
        page._save_camera(dialog, "cam-a", "门口改名", True)
        assert ("update", {"id": "cam-a", "name": "门口改名", "enabled": True}) in api.posts
        page._delete_camera(dialog, "cam-a")
        assert ("delete", "cam-a") in api.posts
    finally:
        page.close()


def test_devices_add_wizard_four_steps(qt_app):
    """⑱ 添加向导 4 步：来源→连接测试（探针成功解锁下一步）→命名→完成（create）。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    api = _DevicesStubApi([])
    page = DevicesPage(api, ld.States(copy_dict))
    try:
        wizard = page._build_add_wizard()
        refs = wizard._wizard_refs
        assert copy_dict["devicesAdd"]["stepOf"].format(i=1, n=4) in refs["step_bar"].text()
        refs["address_input"].setText("rtsp://example/stream")
        refs["advance"]()  # 步 1→2：自动连接测试
        assert ("probe", {"source_kind": "rtsp",
                          "source": "rtsp://example/stream"}) in api.posts
        assert refs["next_btn"].isEnabled() is True
        refs["advance"]()  # 步 2→3
        refs["name_input"].setText("门口")
        refs["advance"]()  # 步 3→4：create
        assert ("create", {"id": "门口", "name": "门口", "enabled": True,
                           "source_kind": "rtsp",
                           "source": "rtsp://example/stream"}) in api.posts
        assert copy_dict["devicesAdd"]["stepOf"].format(i=4, n=4) in refs["step_bar"].text()
        assert refs["next_btn"].isEnabled() is False
    finally:
        page.close()


def test_settings_page_six_sections_and_save_roundtrip(qt_app):
    """⑲ 设置页六分区齐全；save 只发 storage/notify 白名单字段（真实往返）。"""
    copy_dict = ld._load_copy()
    SettingsPage = ld.get_settings_page_class()
    view = {
        "storage": {"record_enabled": True, "retention_days": 14,
                    "record_cap_gb": None, "recording_root": "/data/rec"},
        "notify": {"push": "objects", "webhook": False, "mqtt": False},
        "understanding": {"mode": "local", "provider": None, "model": None,
                          "consent": False},
        "cameras": [],
    }
    api = _DevicesStubApi(view=view)
    page = SettingsPage(api, ld.States(copy_dict))
    try:
        page.load_settings()
        assert page.section_list.count() == 6
        for key in ("understanding", "storage", "notify", "rules", "facts", "general"):
            assert page._section_forms[key] is not None
        assert page._retention_spin.value() == 14
        assert page._record_enabled.isChecked() is True
        assert page._push_buttons["objects"].isChecked() is True
        # 通知级别 chip 点击 → 真实写 notify.push
        page._push_buttons["auto"].click()
        # 存储三字段一并真实写（record_enabled/retention_days/record_cap_gb）
        # （record_enabled 用 blockSignals 注入，避免触发「变更即保存+重载」）
        page._retention_spin.setValue(30)
        page._record_enabled.blockSignals(True)
        page._record_enabled.setChecked(False)
        page._record_enabled.blockSignals(False)
        page._cap_gb_spin.setValue(50)
        page._save_storage_fields()
        settings_posts = [p for kind, p in api.posts if kind == "settings"]
        assert settings_posts[-1]["storage"] == {
            "record_enabled": False,
            "retention_days": 30,
            "record_cap_gb": 50,
        }
        assert any(
            p.get("notify") == {"push": "auto"}
            for kind, p in api.posts
            if kind == "settings"
        )
        # 规则/场所常识空态走 copy.js；通用区 aboutLine 用词表
        assert copy_dict["settings"]["rulesEmpty"] in page._rules_list_label.text()
        assert copy_dict["settings"]["factsEmpty"] in page._facts_list_label.text()
        assert copy_dict["settings"]["aboutLine"] == "语义摄像头 · Linux NVR 版"
    finally:
        page.close()


def test_main_window_devices_settings_nav_switch(qt_app):
    """⑳ 主窗导航：设备/设置项启用，点击切换栈并触发首载。"""
    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        win.nav_buttons["devices"].click()
        assert win.content_stack.currentWidget() is win.devices_page
        assert win.devices_page.has_loaded is True
        win.nav_buttons["settings"].click()
        assert win.content_stack.currentWidget() is win.settings_page
        assert win.settings_page.has_loaded is True
        assert win.nav_buttons["devices"].property("active") == "false"
        assert win.nav_buttons["settings"].property("active") == "true"
    finally:
        win.close()


def _form_label_texts(form) -> list[str]:
    from PySide6.QtWidgets import QLabel

    texts: list[str] = []
    for i in range(form.count()):
        item = form.itemAt(i)
        if item is None:
            continue
        w = item.widget()
        if isinstance(w, QLabel):
            texts.append(w.text())
    return texts


def test_settings_understanding_off_hides_cloud_fields(qt_app):
    """㉑ 画面理解 mode=off：表单不含 provider/apiKey/限额/同意行。"""
    copy_dict = ld._load_copy()
    SettingsPage = ld.get_settings_page_class()
    view = {
        "storage": {"record_enabled": False, "retention_days": 30,
                    "record_cap_gb": None, "recording_root": "/data/rec"},
        "notify": {"push": "auto", "webhook": False, "mqtt": False},
        "understanding": {"mode": "off", "model": None, "key_saved": False,
                          "consent": False},
        "cameras": [],
    }
    api = _DevicesStubApi(view=view)
    page = SettingsPage(api, ld.States(copy_dict))
    try:
        page.load_settings()
        texts = _form_label_texts(page._section_forms["understanding"])
        joined = "\n".join(texts)
        assert copy_dict["settings"]["provider"] not in joined
        assert copy_dict["settings"]["apiKey"] not in joined
        assert copy_dict["settings"]["limitHour"] not in joined
        assert copy_dict["settings"]["limitDay"] not in joined
        assert copy_dict["settings"]["consent"] not in joined
    finally:
        page.close()


def test_settings_understanding_cloud_fields_and_consent_copy(qt_app):
    """㉒ 画面理解 mode=cloud：展开云端只读字段，同意行用 ✓+consent+consentOnce 且不误用 apiKeySaved/notMeasured。"""
    copy_dict = ld._load_copy()
    SettingsPage = ld.get_settings_page_class()
    view = {
        "storage": {"record_enabled": False, "retention_days": 30,
                    "record_cap_gb": None, "recording_root": "/data/rec"},
        "notify": {"push": "auto", "webhook": False, "mqtt": False},
        "understanding": {"mode": "cloud", "model": None, "key_saved": False,
                          "consent": True},
        "cameras": [],
    }
    api = _DevicesStubApi(view=view)
    page = SettingsPage(api, ld.States(copy_dict))
    try:
        page.load_settings()
        texts = _form_label_texts(page._section_forms["understanding"])
        assert any(copy_dict["settings"]["provider"] in t for t in texts)
        assert any(copy_dict["settings"]["apiKey"] in t for t in texts)
        consent_rows = [t for t in texts if copy_dict["settings"]["consent"] in t]
        assert len(consent_rows) == 1
        consent_text = consent_rows[0]
        assert consent_text.startswith("✓")
        assert copy_dict["settings"]["apiKeySaved"] not in consent_text
        assert copy_dict["common"]["notMeasured"] not in consent_text
    finally:
        page.close()


def test_settings_notify_has_no_send_test_button(qt_app):
    """㉓ 通知分区无「发送测试」假按钮。"""
    from PySide6.QtWidgets import QPushButton

    copy_dict = ld._load_copy()
    SettingsPage = ld.get_settings_page_class()
    view = {
        "storage": {"record_enabled": False, "retention_days": 30,
                    "record_cap_gb": None, "recording_root": "/data/rec"},
        "notify": {"push": "auto", "webhook": False, "mqtt": False},
        "understanding": {"mode": "off", "model": None, "key_saved": False,
                          "consent": False},
        "cameras": [],
    }
    api = _DevicesStubApi(view=view)
    page = SettingsPage(api, ld.States(copy_dict))
    try:
        page.load_settings()
        buttons = page.findChildren(QPushButton)
        assert not any(btn.text() == copy_dict["settings"]["sendTest"] for btn in buttons)
        assert not hasattr(page, "_send_test")
    finally:
        page.close()


def test_desktop_api_four_new_methods_parsing_and_injection():
    """㉔ DesktopApi.source_playback/coverage_at/analyze_runs/reanalyze：解析与注入。"""
    seen_paths: list[str] = []
    posts: list[tuple[str, bytes, dict]] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path == "/api/ui/events/ev-9/source_playback":
            return (
                200,
                json.dumps(
                    {
                        "event_id": "ev-9",
                        "playback_available": True,
                        "reason_kind": "recorded",
                        "reason": "",
                        "media_offset_s": None,
                        "source_ref": None,
                        "recording_intervals": [
                            {
                                "offset_start_s": 12.0,
                                "offset_end_s": 24.0,
                                "url": "/api/convergence/recording/rec-1",
                            },
                            "bad-row",
                        ],
                    }
                ).encode("utf-8"),
            )
        if path.startswith("/api/ui/coverage/at?"):
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(path).query)
            if float(qs["ts"][0]) == 100.0:
                return (
                    200,
                    json.dumps(
                        {
                            "camera_id": "front",
                            "ts": 100.0,
                            "layers": [
                                {"kind": "observe_change", "start": 90.0, "end": 110.0},
                                "bad-layer",
                                {"kind": "detect_run"},
                            ],
                            "reason": "",
                        }
                    ).encode("utf-8"),
                )
            return 404, b""
        if path == "/api/ui/analyze/runs?path=%2Fmovies%2Fa.mp4":
            return (
                200,
                json.dumps(
                    {
                        "camera_id": "file-abc12345",
                        "runs": [
                            {
                                "run_id": "analyze:abc:r2",
                                "run_index": 2,
                                "config_fingerprint": "fp-1",
                                "state": "closed",
                                "source_state": "available",
                            }
                        ],
                    }
                ).encode("utf-8"),
            )
        return 404, b""

    def _poster(path: str, body: bytes, payload: dict) -> tuple[int, bytes]:
        posts.append((path, body, payload))
        return 200, json.dumps({"run_id": "analyze:abc:r2", "state": "closed"}).encode(
            "utf-8"
        )

    api = ld.DesktopApi(requester=_requester)

    # source_playback：字段规范化 + 非法行剔除
    sp = api.source_playback("ev-9")
    assert sp is not None
    assert sp["event_id"] == "ev-9"
    assert sp["playback_available"] is True
    assert sp["reason_kind"] == "recorded"
    assert sp["media_offset_s"] is None
    assert sp["recording_intervals"] == [
        {
            "offset_start_s": 12.0,
            "offset_end_s": 24.0,
            "url": "/api/convergence/recording/rec-1",
        }
    ]
    assert "/api/ui/events/ev-9/source_playback" in seen_paths[-1]

    # source_playback：404 / 空 event_id 如实返回 None
    assert api.source_playback("missing") is None
    assert api.source_playback("") is None

    # coverage_at：camera_id/ts 透传 + 非法层剔除 + 空 reason → None
    cov = api.coverage_at("front", 100.0)
    assert "camera_id=front" in seen_paths[-1]
    assert "ts=100.0" in seen_paths[-1]
    assert cov["camera_id"] == "front"
    assert cov["ts"] == 100.0
    assert len(cov["layers"]) == 2
    assert cov["layers"][0] == {"kind": "observe_change", "start": 90.0, "end": 110.0}
    assert cov["layers"][1] == {"kind": "detect_run", "start": None, "end": None}
    assert cov["reason"] is None
    # coverage_at：404 如实空层
    empty_cov = api.coverage_at("front", 1.0)
    assert empty_cov["layers"] == []

    # analyze_runs：path 透传（URL 编码）+ 行透传
    runs_payload = api.analyze_runs("/movies/a.mp4")
    assert seen_paths[-1] == "/api/ui/analyze/runs?path=%2Fmovies%2Fa.mp4"
    assert runs_payload["camera_id"] == "file-abc12345"
    assert len(runs_payload["runs"]) == 1
    assert runs_payload["runs"][0]["run_index"] == 2
    # analyze_runs：空路径与 404 如实空
    assert api.analyze_runs("") == {"camera_id": None, "runs": []}
    assert api.analyze_runs("/nope")["runs"] == []

    # reanalyze：POST 注入（poster）；camera_id 省略时不发键
    api2 = ld.DesktopApi(poster=_poster)
    status, data = api2.reanalyze("/movies/a.mp4")
    assert status == 200 and data["run_id"] == "analyze:abc:r2"
    assert posts[0][0] == "/api/ui/analyze/reanalyze"
    assert posts[0][2] == {"path": "/movies/a.mp4"}
    api2.reanalyze("/movies/a.mp4", camera_id="file-abc12345")
    assert posts[1][2] == {"path": "/movies/a.mp4", "camera_id": "file-abc12345"}


def test_desktop_api_source_frame_and_unattached_parsing_and_injection():
    """㉛ DesktopApi.source_frame/unattached_observations：注入解析（ok/失败两
    分支）与 source_playback 富化字段（event_media_offset_s / has_event_offset）。"""
    import base64

    from urllib.parse import parse_qs, urlparse

    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path == "/api/ui/analyze/source_frame?source_ref=%2Fmovies%2Fa.mp4&offset_s=7.5":
            return (
                200,
                json.dumps(
                    {
                        "ok": True,
                        "image_base64": base64.b64encode(b"frame-bytes").decode("ascii"),
                        "width": 640,
                        "height": 480,
                        "offset_s": 7.5,
                    }
                ).encode("utf-8"),
            )
        if path == (
            "/api/ui/analyze/source_frame?source_ref=%2Fmovies%2Fa.mp4&offset_s=99999.0"
        ):
            return (
                200,
                json.dumps({"ok": False, "reason_kind": "offset_beyond_media"}).encode(
                    "utf-8"
                ),
            )
        if path == (
            "/api/ui/analyze/source_frame?source_ref=%2Fmovies%2Fa.mp4&offset_s=-1.0"
        ):
            return 400, json.dumps({"error": "invalid offset_s"}).encode("utf-8")
        if path.startswith("/api/ui/observations/unattached?"):
            qs = parse_qs(urlparse(path).query)
            if (
                qs.get("camera_id") == ["front"]
                and float(qs["from_ts"][0]) == 100.0
                and float(qs["to_ts"][0]) == 200.0
            ):
                return (
                    200,
                    json.dumps(
                        {
                            "observations": [
                                {
                                    "observation_id": "obs-1",
                                    "camera_id": "front",
                                    "kind": "person",
                                    "observed_at": 1764633010.0,
                                    "object_ref": "obj-9",
                                    "media_offset_s": 7.5,
                                },
                                "bad-row",
                            ],
                            "count": 2,
                        }
                    ).encode("utf-8"),
                )
            if qs.get("camera_id") == ["front"]:
                return 400, json.dumps({"error": "invalid time filter"}).encode("utf-8")
            return 404, b""
        if path == "/api/ui/events/ev-rich/source_playback":
            return (
                200,
                json.dumps(
                    {
                        "event_id": "ev-rich",
                        "playback_available": True,
                        "reason_kind": "recorded",
                        "reason": "",
                        "media_offset_s": 42.0,
                        "event_media_offset_s": 7.5,
                        "has_event_offset": True,
                        "source_ref": "/movies/a.mp4",
                        "recording_intervals": [],
                    }
                ).encode("utf-8"),
            )
        raise OSError("connection refused")

    api = ld.DesktopApi(requester=_requester)

    # source_frame 成功：base64 → 解码 bytes + 元数据透传
    ok = api.source_frame("/movies/a.mp4", 7.5)
    assert ok["ok"] is True
    assert ok["image"] == b"frame-bytes"
    assert ok["width"] == 640 and ok["height"] == 480
    assert ok["offset_s"] == 7.5
    assert (
        seen_paths[-1]
        == "/api/ui/analyze/source_frame?source_ref=%2Fmovies%2Fa.mp4&offset_s=7.5"
    )

    # source_frame 失败：offset_beyond_media 原码透传
    beyond = api.source_frame("/movies/a.mp4", 99999.0)
    assert beyond == {
        "ok": False,
        "reason_kind": "offset_beyond_media",
        "status": 200,
    }

    # source_frame：后端 400（非法 offset）→ error 原文透传
    bad = api.source_frame("/movies/a.mp4", -1.0)
    assert bad["ok"] is False
    assert bad["reason_kind"] == "invalid offset_s"
    assert bad["status"] == 400

    # source_frame：桌面侧非法 offset（float() 失败）→ 不发请求直接结构化失败
    before = len(seen_paths)
    invalid = api.source_frame("/movies/a.mp4", "abc")
    assert invalid == {"ok": False, "reason_kind": "invalid_offset", "status": 0}
    assert len(seen_paths) == before

    # source_frame：网络失败 → unavailable
    unav = api.source_frame("/movies/none.mp4", 1.0)
    assert unav == {"ok": False, "reason_kind": "unavailable", "status": 0}

    # unattached_observations：dict 行保留、非法行剔除、count 以实际行数计
    rows = api.unattached_observations("front", from_ts=100.0, to_ts=200.0)
    assert rows["ok"] is True
    assert rows["count"] == 1
    assert rows["observations"][0]["object_ref"] == "obj-9"
    assert "camera_id=front" in seen_paths[-1]

    # unattached_observations：非法时间（400）→ ok=False
    bad_rows = api.unattached_observations("front", from_ts=1.0, to_ts=2.0)
    assert bad_rows == {"ok": False, "observations": [], "count": 0}

    # unattached_observations：网络失败 → ok=False（失败如实，不伪装空窗）
    err_rows = api.unattached_observations("back", from_ts=1.0, to_ts=2.0)
    assert err_rows == {"ok": False, "observations": [], "count": 0}

    # source_playback 富化：事件级偏移与 has_event_offset 规范化
    sp = api.source_playback("ev-rich")
    assert sp is not None
    assert sp["event_media_offset_s"] == 7.5
    assert sp["has_event_offset"] is True
    assert sp["media_offset_s"] == 42.0


def _make_events_page_with_source_playback(
    qt_app,
    source_payload,
    card_extra=None,
    extra_routes=None,
    detail_payload=None,
):
    """构造带一条事件（2026-12-02T09:10:00）与注入 source_playback 响应的页面。

    card_extra：并入事件列表卡片的额外字段（如 camera / t_last，供「未归属
    对象观察」查询）。extra_routes：callable(path) -> (status, payload) | None，
    优先于内置路由（供 source_frame / observations/unattached 注入）。
    detail_payload：/api/ui/events/ev-1 详情响应体（None=默认
    {"analysis": ...}；供按段拆问等 payload 块透传测试）。
    """

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if extra_routes is not None:
            handled = extra_routes(path)
            if handled is not None:
                status, payload = handled
                if isinstance(payload, bytes):
                    return status, payload
                return status, json.dumps(payload).encode("utf-8")
        if path == "/api/ui/events":
            card = {
                "event_id": "ev-1",
                "camera_name": "门口",
                "state": "pending",
                "category": "person",
                "text": "门口出现人员",
                "t_start": "2026-12-02T09:10:00",
            }
            if card_extra:
                card.update(card_extra)
            return (
                200,
                json.dumps({"items": [card], "next_cursor": None}).encode("utf-8"),
            )
        if path == "/api/ui/events/ev-1":
            body = (
                dict(detail_payload)
                if detail_payload is not None
                else {"analysis": "门口有人停留"}
            )
            return (
                200,
                json.dumps(body).encode("utf-8"),
            )
        if path == "/api/ui/events/ev-1/source_playback":
            return 200, json.dumps(source_payload).encode("utf-8")
        return 404, b""

    api = ld.DesktopApi(requester=_requester)
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=api, copy=ld._load_copy())
    page.show()
    page.load_events()
    page.event_list.setCurrentRow(0)
    return page


def test_events_detail_source_playback_recorded_interval_and_jump(qt_app):
    """㉕ recorded：区间行 + 「在回放中查看」按钮；点击把事件日与当日秒位交给回放切换钩子。"""
    copy_dict = ld._load_copy()
    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [
                {
                    "offset_start_s": 12.0,
                    "offset_end_s": 24.0,
                    "url": "/api/convergence/recording/rec-1",
                },
                {
                    "offset_start_s": 30.0,
                    "offset_end_s": 41.0,
                    "url": "/api/convergence/recording/rec-2",
                },
            ],
        },
    )
    try:
        label = page._source_playback_label
        assert label is not None
        assert "12–24" in label.text()
        assert "30–41" in label.text()
        buttons = page._source_playback_buttons
        assert len(buttons) == 1
        assert buttons[0].text() == copy_dict["events"]["openInPlayback"]

        # 点击 → 经 MainWindow 注入钩子把事件日与当日秒位交给回放切换机制
        # （事件 t_start=2026-12-02T09:10:00 → 当日秒位 9*3600+10*60=33000）
        jumped: list = []
        page.request_open_in_playback = (
            lambda day, seconds_in_day=None: jumped.append((day, seconds_in_day))
        )
        buttons[0].click()
        assert jumped == [("2026-12-02", 9 * 3600 + 10 * 60)]
    finally:
        page.close()


def test_events_detail_source_playback_not_recorded_and_missing_reason(qt_app):
    """㉖ not_recorded → desktop.reasonNotRecorded；source_missing → desktop.reasonSourceMissing。"""
    copy_dict = ld._load_copy()
    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
    )
    try:
        label = page._source_playback_label
        assert label is not None
        assert label.text() == copy_dict["desktop"]["reasonNotRecorded"]
        assert page._source_playback_buttons == []
    finally:
        page.close()

    # source_missing：命中 desktop.reason* 词表中文（不再显示后端 reason 原文）
    page2 = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "source_missing",
            "reason": "源片已被移动或删除",
            "media_offset_s": 42.0,
            "source_ref": None,
            "recording_intervals": [],
        },
    )
    try:
        label2 = page2._source_playback_label
        assert label2 is not None
        assert label2.text() == copy_dict["desktop"]["reasonSourceMissing"]
        assert page2._source_playback_buttons == []
    finally:
        page2.close()


def test_events_detail_source_playback_reason_three_states_use_desktop_copy(qt_app):
    """㉖补充 source_missing / source_replaced / source_unreadable 三态 → desktop.reason* 中文文案。"""
    copy_dict = ld._load_copy()
    cases = (
        ("source_missing", "desktop.reasonSourceMissing"),
        ("source_replaced", "desktop.reasonSourceReplaced"),
        ("source_unreadable", "desktop.reasonSourceUnreadable"),
    )
    for reason_kind, copy_key in cases:
        page = _make_events_page_with_source_playback(
            qt_app,
            {
                "event_id": "ev-1",
                "playback_available": False,
                "reason_kind": reason_kind,
                "reason": "backend raw reason text",
                "media_offset_s": 42.0,
                "source_ref": None,
                "recording_intervals": [],
            },
        )
        try:
            label = page._source_playback_label
            assert label is not None
            assert label.text() == copy_dict["desktop"][copy_key.split(".")[1]]
            assert page._source_playback_buttons == []
        finally:
            page.close()


def test_events_detail_source_playback_unknown_reason_kind_keeps_raw_text(qt_app):
    """㉖补充未知 reason_kind：如实显示后端 reason 原文（缺失时显示原码），不编造中文。"""
    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "weird_reason",
            "reason": "backend raw reason text",
            "media_offset_s": 42.0,
            "source_ref": None,
            "recording_intervals": [],
        },
    )
    try:
        assert page._source_playback_label.text() == "backend raw reason text"
    finally:
        page.close()

    page2 = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "weird_reason",
            "reason": None,
            "media_offset_s": 42.0,
            "source_ref": None,
            "recording_intervals": [],
        },
    )
    try:
        assert page2._source_playback_label.text() == "weird_reason"
    finally:
        page2.close()


def _pump_until(condition, timeout_s: float = 10.0) -> bool:
    """泵 Qt 事件循环直至 condition 成立（工作线程信号回主线程场景用）。"""
    from PySide6.QtWidgets import QApplication

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


def _make_png_bytes() -> bytes:
    """构造一张 4x4 内存 PNG（offscreen 可解码，供 base64→QPixmap 全链路）。"""
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage

    img = QImage(4, 4, QImage.Format.Format_ARGB32)
    img.fill(QColor("#4C9AFF"))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def test_events_detail_source_playback_analyze_offset_and_open(qt_app):
    """㉗ analyze 运行：偏移行（common.seconds，event_media_offset_s 优先于
    run 级 media_offset_s）+ desktop.sourceOffsetNote 说明 + 「定位到源片偏移」
    按钮（工作线程 GET source_frame → QPixmap 显示 + offset 标注）+
    desktop.openSource 次要动作（注入 opener）。"""
    import base64

    from urllib.parse import parse_qs, urlparse

    copy_dict = ld._load_copy()
    png_bytes = _make_png_bytes()
    frame_paths: list[str] = []

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            frame_paths.append(path)
            return (
                200,
                {
                    "ok": True,
                    "image_base64": base64.b64encode(png_bytes).decode("ascii"),
                    "width": 4,
                    "height": 4,
                    "offset_s": 7.5,
                },
            )
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": 42.0,
            "event_media_offset_s": 7.5,
            "has_event_offset": True,
            "source_ref": "/movies/a.mp4",
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        label = page._source_playback_label
        assert label is not None
        # 偏移行：事件级 event_media_offset_s=7.5 优先，不回退 run 级 42.0
        assert copy_dict["common"]["seconds"].format(n=7.5) in label.text()
        assert copy_dict["common"]["seconds"].format(n=42) not in label.text()
        assert copy_dict["desktop"]["sourceOffsetNote"] in label.text()

        buttons = page._source_playback_buttons
        assert len(buttons) == 2
        # 主动作：定位取帧按钮（COPY.desktop 缺键 → 英文短语，见缺口登记）
        assert buttons[0].text() == ld.SOURCE_FRAME_LOCATE_LABEL
        assert buttons[0].toolTip() == copy_dict["desktop"]["sourceOffsetNote"]
        # 次要动作：保留系统播放器打开源片
        assert buttons[1].text() == copy_dict["desktop"]["openSource"]
        assert buttons[1].toolTip() == copy_dict["desktop"]["sourceOffsetNote"]

        # 点击定位 → 工作线程 GET source_frame，参数取事件级偏移 7.5
        buttons[0].click()
        view = page._source_frame_view
        assert view is not None
        assert view.isVisible() is True
        assert view.text() == copy_dict["common"]["loading"]
        ok = _pump_until(
            lambda: (
                page._source_frame_view.pixmap() is not None
                and not page._source_frame_view.pixmap().isNull()
            )
        )
        assert ok is True
        assert len(frame_paths) == 1
        qs = parse_qs(urlparse(frame_paths[0]).query)
        assert qs.get("source_ref") == ["/movies/a.mp4"]
        assert float(qs["offset_s"][0]) == 7.5
        # 成功显示时附 offset 标注（sourceOffsetNote + 秒值）
        note = page._source_frame_note
        assert note is not None and note.isVisible() is True
        assert copy_dict["desktop"]["sourceOffsetNote"] in note.text()
        assert copy_dict["common"]["seconds"].format(n=7.5) in note.text()

        # 次要动作：系统播放器打开源片（注入 opener，不真开）
        opened: list = []
        page._url_opener = lambda url: (opened.append(url) or True)
        buttons[1].click()
        assert len(opened) == 1
        assert opened[0].toString() == "file:///movies/a.mp4"
    finally:
        page.close()


def test_events_detail_analyze_locate_falls_back_to_run_offset(qt_app):
    """㉗补充 无事件级偏移时回退 run 级 media_offset_s，GET 参数取该回退值。"""
    from urllib.parse import parse_qs, urlparse

    frame_paths: list[str] = []

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            frame_paths.append(path)
            return 200, {"ok": False, "reason_kind": "source_missing"}
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": 42.0,
            "source_ref": "/movies/a.mp4",
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        buttons = page._source_playback_buttons
        assert len(buttons) == 2
        buttons[0].click()
        ok = _pump_until(lambda: bool(frame_paths) and page._source_frame_view.text())
        assert ok is True
        qs = parse_qs(urlparse(frame_paths[0]).query)
        assert float(qs["offset_s"][0]) == 42.0
        assert page._source_frame_view.text() == (
            ld._load_copy()["desktop"]["reasonSourceMissing"]
        )
    finally:
        page.close()


def test_events_detail_analyze_locate_failure_reason_states(qt_app):
    """㉗补充 source_frame 失败三态如实显示：source_missing/source_unreadable
    走 desktop.reason*，offset_beyond_media 走授权键 desktop.
    reasonOffsetBeyondMedia（解法④⑤延伸批换键，英文常量仅作键缺失回退），
    未知 reason_kind 用原码。"""
    copy_dict = ld._load_copy()
    cases = (
        ("source_missing", copy_dict["desktop"]["reasonSourceMissing"]),
        ("source_unreadable", copy_dict["desktop"]["reasonSourceUnreadable"]),
        ("offset_beyond_media", copy_dict["desktop"]["reasonOffsetBeyondMedia"]),
        ("weird_reason", "weird_reason"),
    )
    for reason_kind, expected in cases:

        def _routes(path: str, _rk=reason_kind):
            if path.startswith("/api/ui/analyze/source_frame?"):
                return 200, {"ok": False, "reason_kind": _rk}
            return None

        page = _make_events_page_with_source_playback(
            qt_app,
            {
                "event_id": "ev-1",
                "playback_available": True,
                "reason_kind": "recorded",
                "reason": "",
                "media_offset_s": 42.0,
                "event_media_offset_s": 7.5,
                "has_event_offset": True,
                "source_ref": "/movies/a.mp4",
                "recording_intervals": [],
            },
            extra_routes=_routes,
        )
        try:
            buttons = page._source_playback_buttons
            assert len(buttons) == 2
            buttons[0].click()
            ok = _pump_until(
                lambda: page._source_frame_view.text() == expected
            )
            assert ok is True, f"reason_kind={reason_kind}"
            # 失败时不显示 offset 标注
            assert (
                page._source_frame_note.isVisible() is False
            )
        finally:
            page.close()


def test_events_detail_analyze_locate_bad_status_shows_raw_error(qt_app):
    """㉗补充 非法 offset（后端 400 {"error":...}）：如实显示后端 error 原文。"""

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            return 400, {"error": "invalid offset_s"}
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": 42.0,
            "source_ref": "/movies/a.mp4",
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        buttons = page._source_playback_buttons
        buttons[0].click()
        ok = _pump_until(lambda: page._source_frame_view.text() == "invalid offset_s")
        assert ok is True
    finally:
        page.close()


def test_events_detail_analyze_locate_decode_failure_shows_unreadable(qt_app):
    """㉗补充 base64→QPixmap 解码失败（QPixmap 构造注入 None）：如实显示 error.unreadable。"""
    copy_dict = ld._load_copy()

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            return (
                200,
                {"ok": True, "image_base64": "AAAA", "width": 4, "height": 4, "offset_s": 7.5},
            )
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": 42.0,
            "source_ref": "/movies/a.mp4",
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        page._make_pixmap = lambda data: None
        buttons = page._source_playback_buttons
        buttons[0].click()
        ok = _pump_until(
            lambda: page._source_frame_view.text() == copy_dict["error"]["unreadable"]
        )
        assert ok is True
    finally:
        page.close()


def test_events_detail_analyze_locate_stale_response_dropped(qt_app):
    """㉗补充 迟到旧取帧响应按序号丢弃：不覆盖新请求结果，也不串到别的事件。"""
    copy_dict = ld._load_copy()

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            return 200, {"ok": False, "reason_kind": "source_unreadable"}
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": True,
            "reason_kind": "recorded",
            "reason": "",
            "media_offset_s": 42.0,
            "source_ref": "/movies/a.mp4",
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        buttons = page._source_playback_buttons
        assert len(buttons) == 2
        buttons[0].click()
        current_seq = page._source_frame_seq
        view = page._source_frame_view
        assert view is not None
        assert view.text() == copy_dict["common"]["loading"]

        # 旧序号（上次详情轮次的响应）→ 丢弃，loading 态不被覆盖
        page._make_pixmap = lambda data: None
        page._on_source_frame_done(
            {
                "event_id": "ev-1",
                "seq": current_seq - 1,
                "offset_s": 42.0,
                "result": {"ok": True, "image": b"stale"},
            }
        )
        assert view.text() == copy_dict["common"]["loading"]

        # 别的事件的响应 → 丢弃
        page._on_source_frame_done(
            {
                "event_id": "ev-other",
                "seq": current_seq,
                "offset_s": 42.0,
                "result": {"ok": False, "reason_kind": "source_unreadable"},
            }
        )
        assert view.text() == copy_dict["common"]["loading"]

        # 当前序号 + 当前事件 → 如实应用（解不出图 → error.unreadable）
        page._on_source_frame_done(
            {
                "event_id": "ev-1",
                "seq": current_seq,
                "offset_s": 42.0,
                "result": {"ok": True, "image": b"stale"},
            }
        )
        assert view.text() == copy_dict["error"]["unreadable"]
    finally:
        page.close()


def test_events_detail_unattached_observations_three_states(qt_app):
    """解法③ 事件详情「未归属对象观察」：有观察逐行 / 空窗如实一行 / 失败如实
    error.unreadable；查询窗 = camera_id + [t_start, t_last+merge_gap 缓冲]。"""
    from datetime import datetime

    from urllib.parse import parse_qs, urlparse

    copy_dict = ld._load_copy()
    card_extra = {"camera": "front", "t_last": "2026-12-02T09:10:12"}
    t_start_epoch = datetime.fromisoformat("2026-12-02T09:10:00").timestamp()
    t_last_epoch = datetime.fromisoformat("2026-12-02T09:10:12").timestamp()
    seen_qs: list[dict] = []

    def _routes(path: str):
        if path.startswith("/api/ui/observations/unattached?"):
            seen_qs.append(parse_qs(urlparse(path).query))
            if len(seen_qs) == 1:
                return (
                    200,
                    {
                        "observations": [
                            {
                                "observation_id": "obs-1",
                                "camera_id": "front",
                                "kind": "person",
                                "observed_at": 1764633010.0,
                                "object_ref": "obj-9",
                                "media_offset_s": 7.5,
                            },
                            {
                                "observation_id": "obs-2",
                                "camera_id": "front",
                                "kind": "vehicle",
                                "observed_at": 1764633020.0,
                                "object_ref": "obj-11",
                                "media_offset_s": None,
                            },
                        ],
                        "count": 2,
                    },
                )
            if len(seen_qs) == 2:
                return 200, {"observations": [], "count": 0}
            return 404, b""
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        card_extra=card_extra,
        extra_routes=_routes,
    )
    try:
        label = page.unattached_label
        assert label is not None
        lines = label.text().split("\n")
        # 有观察：逐行 observed_at · kind · object_ref（标题已换授权键
        # desktop.unattachedTitle——渲染与断言同批同步，语义不变）
        assert lines[0] == copy_dict["desktop"]["unattachedTitle"]
        assert "1764633010.0" in lines[1] and "person" in lines[1]
        assert "obj-9" in lines[1]
        assert "vehicle" in lines[2] and "obj-11" in lines[2]

        # 查询窗参数：camera_id=front，from=t_start，to=t_last+10s 缓冲
        assert len(seen_qs) == 1
        qs = seen_qs[0]
        assert qs.get("camera_id") == ["front"]
        assert float(qs["from_ts"][0]) == t_start_epoch
        assert float(qs["to_ts"][0]) == pytest.approx(t_last_epoch + 10.0)

        # 空窗：如实两行（标题+授权空态文案）
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label2 = page.unattached_label
        assert label2 is not None
        assert label2.text() == (
            copy_dict["desktop"]["unattachedTitle"]
            + "\n"
            + copy_dict["desktop"]["unattachedNone"]
        )

        # 查询失败：如实显示 error.unreadable 而非空白
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label3 = page.unattached_label
        assert label3 is not None
        assert label3.text() == (
            copy_dict["desktop"]["unattachedTitle"]
            + "\n"
            + copy_dict["error"]["unreadable"]
        )
    finally:
        page.close()


def test_events_detail_unattached_skipped_without_camera_or_time(qt_app):
    """解法③补充 事件卡缺 camera / t_start 推不出查询窗：整节跳过，不发查询。"""
    seen_paths: list[str] = []

    def _routes(path: str):
        if path.startswith("/api/ui/observations/unattached?"):
            seen_paths.append(path)
            return 200, {"observations": [], "count": 0}
        return None

    # 缺 camera（仅有 t_start/t_last）→ 跳过，不发查询
    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        card_extra={"t_last": "2026-12-02T09:10:12"},
        extra_routes=_routes,
    )
    try:
        assert page.unattached_label is None
        assert seen_paths == []
    finally:
        page.close()


def test_playback_coverage_at_query_renders_layers(qt_app):
    """㉘ 回放页「某一秒在哪一层」：注入两层 → 按层渲染 desktop.layer* 中文层名与起止；空层如实显示 reason / noCoverage。"""

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if path.startswith("/api/ui/coverage/at?"):
            from urllib.parse import parse_qs, urlparse

            qs = parse_qs(urlparse(path).query)
            assert qs.get("camera_id") == ["front"]
            ts = float(qs["ts"][0])
            if ts == 1764633600.0:
                return (
                    200,
                    json.dumps(
                        {
                            "camera_id": "front",
                            "ts": ts,
                            "layers": [
                                {
                                    "kind": "observe_change",
                                    "start": 1764633590.0,
                                    "end": 1764633610.0,
                                },
                                {
                                    "kind": "gated_skip",
                                    "start": 1764633600.0,
                                    "end": 1764633605.0,
                                },
                                {
                                    "kind": "weird_kind",
                                    "start": 1764633601.0,
                                    "end": 1764633602.0,
                                },
                            ],
                            "reason": "",
                        }
                    ).encode("utf-8"),
                )
            if ts == 102.0:
                return (
                    200,
                    json.dumps(
                        {"camera_id": "front", "ts": ts, "layers": [], "reason": ""}
                    ).encode("utf-8"),
                )
            return (
                200,
                json.dumps(
                    {
                        "camera_id": "front",
                        "ts": ts,
                        "layers": [],
                        "reason": "runtime_unavailable",
                    }
                ).encode("utf-8"),
            )
        return 404, b""

    copy_dict = ld._load_copy()
    api = ld.DesktopApi(requester=_requester)
    PlaybackPage = ld.get_playback_page_class()
    page = PlaybackPage(api=api, copy=copy_dict)
    try:
        page.populate_cameras([{"id": "front", "name": "门口"}])
        page.camera_filter.setCurrentIndex(1)

        page.coverage_spin.setValue(1764633600)
        page.coverage_query_btn.click()
        text = page.coverage_result_label.text()
        # 层名取 COPY.desktop.layer*：已知 kind 显示中文层名与起止
        assert copy_dict["desktop"]["layerObserveChange"] in text
        assert "1764633590" in text
        assert "1764633610" in text
        assert copy_dict["desktop"]["layerGatedSkip"] in text
        # 未知 kind 如实显示原码
        assert "weird_kind" in text

        # 空层：如实显示后端 reason 原文
        page.coverage_spin.setValue(100)
        page.coverage_query_btn.click()
        assert page.coverage_result_label.text() == "runtime_unavailable"

        # 空层且无 reason：desktop.noCoverage
        page.coverage_spin.setValue(102)
        page.coverage_query_btn.click()
        assert (
            page.coverage_result_label.text()
            == copy_dict["desktop"]["noCoverage"]
        )
    finally:
        page.close()


def test_playback_coverage_layer_name_mapping_three_kinds(qt_app):
    """㉘补充 层名映射三键样本（detect_run / source_frame / material_sent）+ 缺起止层只显示层名。"""
    copy_dict = ld._load_copy()
    PlaybackPage = ld.get_playback_page_class()
    page = PlaybackPage(copy=copy_dict)
    try:
        page.render_coverage_at(
            {
                "layers": [
                    {"kind": "detect_run", "start": 10.0, "end": 20.0},
                    {"kind": "source_frame"},
                    {"kind": "material_sent", "start": 30.0, "end": 40.0},
                ]
            }
        )
        text = page.coverage_result_label.text()
        assert copy_dict["desktop"]["layerDetectRun"] + ": 10–20" in text
        assert copy_dict["desktop"]["layerSourceFrame"] in text
        assert copy_dict["desktop"]["layerMaterialSent"] + ": 30–40" in text
    finally:
        page.close()


def test_settings_analyze_runs_side_by_side_rows(qt_app):
    """㉙ 设置页文件分析块：注入 runs → 每运行两行并排（run_index/config/state）。"""
    copy_dict = ld._load_copy()
    runs = [
        {
            "run_id": "analyze:abc",
            "run_index": 1,
            "config_fingerprint": "fp-111",
            "state": "closed",
            "source_state": "available",
        },
        {
            "run_id": "analyze:abc:r2",
            "run_index": 2,
            "config_fingerprint": "fp-222",
            "state": "open",
            "source_state": "missing",
        },
    ]
    api = _DevicesStubApi(view={}, runs=runs)
    SettingsPage = ld.get_settings_page_class()
    page = SettingsPage(api, ld.States(copy_dict))
    try:
        page.load_settings()
        page._analyze_path_input.setText("/movies/a.mp4")
        page._load_analyze_runs()
        assert api.analyze_runs_calls == ["/movies/a.mp4"]
        lines = page._analyze_runs_label.text().split("\n")
        assert len(lines) == 4
        assert "#1" in lines[0] and "fp-111" in lines[0]
        assert "closed" in lines[1] and "available" in lines[1]
        assert "#2" in lines[2] and "fp-222" in lines[2]
        assert "open" in lines[3] and "missing" in lines[3]
    finally:
        page.close()


def test_settings_reanalyze_button_posts_path_and_refreshes_runs(qt_app):
    """㉚ Reanalyze 按钮：POST 注入 path 正确（工作线程执行），完成后刷新运行列表。"""
    from PySide6.QtWidgets import QApplication

    copy_dict = ld._load_copy()
    runs = [
        {
            "run_id": "analyze:def",
            "run_index": 1,
            "config_fingerprint": "fp-333",
            "state": "closed",
            "source_state": "available",
        }
    ]
    api = _DevicesStubApi(view={}, runs=runs)
    SettingsPage = ld.get_settings_page_class()
    page = SettingsPage(api, ld.States(copy_dict))

    def _pump_until(condition, timeout_s: float = 10.0) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            QApplication.processEvents()
            if condition():
                return True
            time.sleep(0.01)
        return False

    try:
        page.load_settings()
        page._analyze_path_input.setText("/movies/b.mp4")
        page._analyze_reanalyze_btn.click()
        assert page._analyze_reanalyze_btn.isEnabled() is False

        ok = _pump_until(
            lambda: bool(api.reanalyze_calls)
            and "#1" in page._analyze_runs_label.text()
        )
        assert ok is True
        assert api.reanalyze_calls == [{"path": "/movies/b.mp4", "camera_id": None}]
        assert api.analyze_runs_calls == ["/movies/b.mp4"]
        assert "#1" in page._analyze_runs_label.text()
        assert "fp-333" in page._analyze_runs_label.text()
        assert page._analyze_reanalyze_btn.isEnabled() is True

        # 失败路径：非 200 → 如实显示 error.unreadable，按钮恢复可用
        api.reanalyze_result = (503, None)
        api.reanalyze_calls.clear()
        page._analyze_reanalyze_btn.click()
        expected_error = copy_dict["error"]["unreadable"]
        ok = _pump_until(lambda: page._analyze_runs_label.text() == expected_error)
        assert ok is True
        assert page._analyze_reanalyze_btn.isEnabled() is True
    finally:
        page.close()


def test_copy_desktop_linked_split_key_authorized():
    """desktop.linkedSplit 键已授权（解析断言），且 {id} 占位符按纪律填充。"""
    copy_dict = ld._load_copy()
    assert copy_dict["desktop"]["linkedSplit"] == "与事件 {id} 同源（静默拆分）"
    # {id} 填充；占位符缺变量时保留原样，绝不吞掉
    assert ld._copy_t(copy_dict, "desktop.linkedSplit", {"id": "ev-9"}) == (
        "与事件 ev-9 同源（静默拆分）"
    )
    assert ld._copy_t(copy_dict, "desktop.linkedSplit") == (
        "与事件 {id} 同源（静默拆分）"
    )


def test_desktop_api_event_links_parsing_and_injection():
    """DesktopApi.event_links：注入解析（成功行过滤 / 404 / 网络失败如实）。"""
    good_links = [
        {"kind": "quiesce_split", "reason": "gap 10.0s",
         "a_event_id": "ev-1", "b_event_id": "ev-b"},
        {"kind": "quiesce_split", "reason": None,
         "a_event_id": None, "b_event_id": "ev-x"},  # 缺 a_event_id → 剔除
        "not-a-dict",  # 非法行 → 剔除
    ]
    good_described = [
        {"linked": True, "kind": "quiesce_split", "reason": "gap 10.0s",
         "a": {"event_id": "ev-1", "state": "closed", "t_start": 1.0},
         "b": {"event_id": "ev-b", "state": "open", "t_start": 2.0}},
        7,  # 非法行 → 剔除
    ]
    seen_paths: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen_paths.append(path)
        if path == "/api/ui/events/ev-1/links":
            return (
                200,
                json.dumps(
                    {"event_id": "ev-1", "links": good_links,
                     "described": good_described}
                ).encode("utf-8"),
            )
        if path == "/api/ui/events/ev-missing/links":
            return 404, json.dumps({"error": "event not found"}).encode("utf-8")
        raise OSError("network down")

    api = ld.DesktopApi(requester=_requester)

    # 成功：dict 行保留、非法行剔除；described 同口径
    data = api.event_links("ev-1")
    assert data["ok"] is True
    assert data["links"] == [good_links[0]]
    assert data["described"] == [good_described[0]]
    assert seen_paths[-1] == "/api/ui/events/ev-1/links"

    # 404（事件不存在）：ok=False，不伪装空关联
    missing = api.event_links("ev-missing")
    assert missing == {"ok": False, "links": [], "described": []}

    # 网络失败：ok=False（失败如实，调用方显示错误而非空白）
    failed = api.event_links("ev-err")
    assert failed == {"ok": False, "links": [], "described": []}

    # 空 event_id：不发请求
    assert api.event_links("") == {"ok": False, "links": [], "described": []}
    # 三次真实请求：ev-1 / ev-missing / ev-err（失败那次也已发出请求）
    assert seen_paths == [
        "/api/ui/events/ev-1/links",
        "/api/ui/events/ev-missing/links",
        "/api/ui/events/ev-err/links",
    ]


def test_events_detail_event_links_three_states(qt_app):
    """解法② 事件详情「同源关联」：有 link 逐行 linkedSplit + 对侧状态 /
    无 link 整节不显示 / 查询失败如实 error.unreadable。"""
    copy_dict = ld._load_copy()
    links_payload = {
        "event_id": "ev-1",
        "links": [
            {"kind": "quiesce_split", "reason": "gap 10.0s",
             "a_event_id": "ev-1", "b_event_id": "ev-b"},
            {"kind": "quiesce_split", "reason": "gap 20.0s",
             "a_event_id": "ev-c", "b_event_id": "ev-1"},
        ],
        "described": [
            {"linked": True, "kind": "quiesce_split", "reason": "gap 10.0s",
             "a": {"event_id": "ev-1", "camera_id": "front", "run_id": "run-1",
                   "t_start": 1.0, "t_last": 50.0, "t_end": 50.0,
                   "end_reason": "quiesce_gap", "state": "closed",
                   "observation_count": 3},
             "b": {"event_id": "ev-b", "camera_id": "front", "run_id": "run-1",
                   "t_start": 60.0, "t_last": 100.0, "t_end": None,
                   "end_reason": None, "state": "open",
                   "observation_count": 2}},
            {"linked": True, "kind": "quiesce_split", "reason": "gap 20.0s",
             "a": {"event_id": "ev-c", "camera_id": "front", "run_id": "run-1",
                   "t_start": 120.0, "t_last": 160.0, "t_end": None,
                   "end_reason": None, "state": "open",
                   "observation_count": 1},
             "b": {"event_id": "ev-1", "camera_id": "front", "run_id": "run-1",
                   "t_start": 1.0, "t_last": 50.0, "t_end": 50.0,
                   "end_reason": "quiesce_gap", "state": "closed",
                   "observation_count": 3}},
        ],
    }
    seen_states: list[int] = []

    def _routes(path: str):
        if path == "/api/ui/events/ev-1/links":
            seen_states.append(1)
            if len(seen_states) == 1:
                return 200, links_payload
            if len(seen_states) == 2:
                return 200, {"event_id": "ev-1", "links": [], "described": []}
            return 404, json.dumps({"error": "event not found"}).encode("utf-8")
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    try:
        # 有 link：小节出现，逐行「与事件 {对侧 id} 同源（静默拆分）」+
        # 对侧 state/t_start（原码如实）；对侧 id 取非本事件侧（双向都对）
        label = page.event_links_label
        assert label is not None
        lines = label.text().split("\n")
        assert lines[0] == ld.EVENT_LINKS_TITLE_TEXT
        assert lines[1] == copy_dict["desktop"]["linkedSplit"].replace(
            "{id}", "ev-b"
        )
        assert lines[2] == "open · 60.0"
        assert lines[3] == copy_dict["desktop"]["linkedSplit"].replace(
            "{id}", "ev-c"
        )
        assert lines[4] == "open · 120.0"

        # 无 link：小节整体不显示（不造假），不发第二次以外的假查询
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        assert page.event_links_label is None

        # 查询失败（404）：如实显示 error.unreadable 而非空白
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label3 = page.event_links_label
        assert label3 is not None
        assert label3.text() == (
            ld.EVENT_LINKS_TITLE_TEXT + "\n" + copy_dict["error"]["unreadable"]
        )
    finally:
        page.close()


def test_copy_desktop_reread_keys_authorized():
    """解法④ desktop 段 reread* 八键已授权（解析断言；既有键零改动另由
    test_copy_parser_matches_ui_assets_copy_flat 键集对拍兜底）。"""
    copy_dict = ld._load_copy()
    desktop = copy_dict["desktop"]
    assert desktop["rereadTitle"] == "回看补拍"
    assert desktop["rereadStatusCompleted"] == "补读完成"
    assert desktop["rereadStatusPartial"] == "补读部分完成"
    assert desktop["rereadStatusFailed"] == "补读失败"
    assert desktop["rereadStatusSkipped"] == "已跳过回看"
    assert desktop["rereadUnsavedNote"] == "部分秒未取回，已如实记录"
    assert desktop["rereadUnconfirmedNote"] == (
        "状态前后不同且未拍到过程；谁/什么造成变化仍未确认"
    )
    assert desktop["rereadRealFootageNote"] == "第一版启发式，真实素材未测"


def test_desktop_api_event_detail_reread_passthrough():
    """DesktopApi.event_detail：reread 块随详情透传（dict 才收；
    缺键 / 非 dict 如实不带，不伪造）。"""
    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if path == "/api/ui/events/ev-1":
            return (
                200,
                json.dumps(
                    {
                        "analysis": "门口有人停留",
                        "reread": {"status": "completed", "seconds": [3.0]},
                    }
                ).encode("utf-8"),
            )
        if path == "/api/ui/events/ev-bad":
            return (
                200,
                json.dumps({"analysis": "x", "reread": "not-a-dict"}).encode(
                    "utf-8"
                ),
            )
        if path == "/api/ui/events/ev-none":
            return 200, json.dumps({"analysis": "x"}).encode("utf-8")
        return 404, b""

    api = ld.DesktopApi(requester=_requester)
    good = api.event_detail("ev-1")
    assert good["reread"] == {"status": "completed", "seconds": [3.0]}
    # 非 dict reread：不带（不伪造）
    assert "reread" not in api.event_detail("ev-bad")
    # 缺键：不带
    assert "reread" not in api.event_detail("ev-none")


def _make_events_page_with_reread(qt_app, detail_payloads):
    """按选择次序依次注入 /api/ui/events/ev-1 详情响应的页面。

    detail_payloads：list[dict]，第 n 次选中事件返回第 n 个详情；超出后
    重复最后一个。跳回块注入 not_recorded，保持与本文件其他详情测试同构。
    """
    calls: list[str] = []

    def _routes(path: str):
        if path == "/api/ui/events/ev-1":
            calls.append(path)
            index = min(len(calls) - 1, len(detail_payloads) - 1)
            return 200, detail_payloads[index]
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        extra_routes=_routes,
    )
    return page


def test_events_detail_reread_completed_renders_status_and_seconds(qt_app):
    """解法④ completed：标题 + 状态行 + 秒列表（✓ 已取回 / ✗ 未取回）+
    unsaved 注 + 未确认行 + 素材注；文案全部取自 desktop.reread* 词表。"""
    copy_dict = ld._load_copy()
    backend_unconfirmed = "状态前后不同且未拍到过程；谁/什么造成变化仍未确认"
    backend_note = "第一版启发式，真实素材未测"
    page = _make_events_page_with_reread(
        qt_app,
        [
            {
                "analysis": "门口有人停留",
                "reread": {
                    "trigger": "state_changed_without_process",
                    "first_state": "present",
                    "latest_state": "absent",
                    "middle_count": 0,
                    "source_path": "/movies/clip.mp4",
                    "status": "completed",
                    "seconds": [3.0, 5.0, 7.0, 9.0],
                    "saved_evidence": [
                        {"evidence_id": "evd-1", "second": 3.0},
                        {"evidence_id": "evd-2", "second": 5.0},
                    ],
                    "unsaved_seconds": [7.0],
                    "unconfirmed": backend_unconfirmed,
                    "note": backend_note,
                },
            }
        ],
    )
    try:
        label = page.reread_label
        assert label is not None
        lines = label.text().split("\n")
        assert lines[0] == copy_dict["desktop"]["rereadTitle"]
        assert lines[1] == copy_dict["desktop"]["rereadStatusCompleted"]
        # 逐秒：saved ✓、unsaved ✗、两个集合都不含的秒不加标记（不猜测）
        assert lines[2] == "✓ 3"
        assert lines[3] == "✓ 5"
        assert lines[4] == "✗ 7"
        assert lines[5] == "9"
        assert lines[6] == copy_dict["desktop"]["rereadUnsavedNote"]
        assert lines[7] == backend_unconfirmed
        assert lines[8] == backend_note
    finally:
        page.close()


def test_events_detail_reread_partial_and_failed_status_lines(qt_app):
    """解法④ partial/failed 状态行 → desktop.rereadStatus* 中文。"""
    copy_dict = ld._load_copy()
    for status, copy_key in (
        ("partial", "rereadStatusPartial"),
        ("failed", "rereadStatusFailed"),
    ):
        page = _make_events_page_with_reread(
            qt_app,
            [
                {
                    "analysis": "门口有人停留",
                    "reread": {
                        "status": status,
                        "seconds": [2.0],
                        "saved_evidence": [{"evidence_id": "e", "second": 2.0}],
                        "unsaved_seconds": [],
                    },
                }
            ],
        )
        try:
            label = page.reread_label
            assert label is not None
            lines = label.text().split("\n")
            assert lines[0] == copy_dict["desktop"]["rereadTitle"]
            assert lines[1] == copy_dict["desktop"][copy_key]
            assert lines[2] == "✓ 2"
            # unsaved 为空：无 unsaved 注行
            assert copy_dict["desktop"]["rereadUnsavedNote"] not in lines
        finally:
            page.close()


def test_events_detail_reread_skipped_and_unknown_status_and_hidden(qt_app):
    """解法④ skipped 状态行 / 未知 status 如实原码 / unconfirmed·note 缺失
    回退词表键 / 无 reread 块整节隐藏。"""
    copy_dict = ld._load_copy()
    page = _make_events_page_with_reread(
        qt_app,
        [
            {
                "analysis": "门口有人停留",
                "reread": {
                    "trigger": "state_changed_without_process",
                    "status": "skipped",
                    "reason": "no_source_clip",
                },
            },
            {
                "analysis": "门口有人停留",
                "reread": {"status": "future_kind", "seconds": []},
            },
            {"analysis": "门口有人停留"},
        ],
    )
    try:
        # skipped：状态行 + unconfirmed/note 缺失回退词表键；无秒列表
        label = page.reread_label
        assert label is not None
        lines = label.text().split("\n")
        assert lines == [
            copy_dict["desktop"]["rereadTitle"],
            copy_dict["desktop"]["rereadStatusSkipped"],
            copy_dict["desktop"]["rereadUnconfirmedNote"],
            copy_dict["desktop"]["rereadRealFootageNote"],
        ]

        # 未知 status：如实显示原码，不进映射
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label2 = page.reread_label
        assert label2 is not None
        lines2 = label2.text().split("\n")
        assert lines2[1] == "future_kind"
        # 空 seconds 列表不画秒行；unconfirmed/note 回退词表键
        assert lines2 == [
            copy_dict["desktop"]["rereadTitle"],
            "future_kind",
            copy_dict["desktop"]["rereadUnconfirmedNote"],
            copy_dict["desktop"]["rereadRealFootageNote"],
        ]

        # 无 reread 块：整节隐藏（不造假）
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        assert page.reread_label is None
    finally:
        page.close()






# ---------------- 解法④⑤桌面延伸：淘汰帧取回账 + 未归属说明 + 授权键 ----


def _make_events_page_with_materials(
    qt_app,
    materials_routes,
):
    """构造带一条事件（详情可选中）的页面。materials_routes(path) ->
    (status, payload) | None 作为统一 extra_routes 注入：materials/retrieval
    与 source_frame 取回请求都经它应答（取回链路两跳同一注入面）。"""
    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        extra_routes=materials_routes,
    )
    return page


def _evicted_item(frame_id, *, retrievable, reason="event_frame_cap",
                  offset=7.5, unavailable=None, source=None):
    """构造一条 materials/retrieval 条目（形状对齐 server.py 透传字段）。"""
    return {
        "event_id": "ev-1",
        "camera_id": "front",
        "frame_id": frame_id,
        "evict_reason": reason,
        "media_offset_s": offset,
        "retrievable": retrievable,
        "unavailable_reason": unavailable,
        "source": source,
    }


def test_desktop_api_materials_retrieval_parsing_and_injection():
    """① DesktopApi.materials_retrieval：参数拼串 / None 不带 / 返回透传
    （count 服务端计数透传、items/gaps 非 dict 行剔除、400 与网络失败如实
    ok=False）。"""
    from urllib.parse import parse_qs, urlparse  # noqa: F401

    seen: list[str] = []
    good_item = _evicted_item(
        "frame-1",
        retrievable=True,
        source={"path": "/movies/a.mp4", "offset_s": 7.5, "exists": True},
    )

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen.append(path)
        if path == "/api/ui/materials/retrieval?event_id=ev-1":
            return (
                200,
                json.dumps(
                    {
                        "event_id": "ev-1",
                        "items": [good_item, "bad-row", 7],
                        "count": 2,
                        "gaps": [
                            {
                                "kind": "ledger_window_truncated",
                                "reason": "bounded ledger",
                            }
                        ],
                    }
                ).encode("utf-8"),
            )
        if path == "/api/ui/materials/retrieval?event_id=ev-1&camera_id=cam-9&limit=50":
            return (
                200,
                json.dumps(
                    {"event_id": "ev-1", "items": [], "count": 0, "gaps": []}
                ).encode("utf-8"),
            )
        if path == "/api/ui/materials/retrieval":
            return (
                200,
                json.dumps(
                    {"event_id": None, "items": [], "count": 0, "gaps": []}
                ).encode("utf-8"),
            )
        if path == "/api/ui/materials/retrieval?event_id=ev-1&limit=abc":
            return 400, json.dumps({"error": "invalid limit"}).encode("utf-8")
        raise OSError("connection refused")

    api = ld.DesktopApi(requester=_requester)

    # 带过滤参数；count 透传服务端计数（含被剔除行），items 只留 dict 行
    ok = api.materials_retrieval(event_id="ev-1")
    assert ok["ok"] is True
    assert ok["count"] == 2
    assert len(ok["items"]) == 1
    assert ok["items"][0]["frame_id"] == "frame-1"
    assert ok["items"][0]["source"]["path"] == "/movies/a.mp4"
    assert ok["gaps"][0]["kind"] == "ledger_window_truncated"
    assert seen[-1] == "/api/ui/materials/retrieval?event_id=ev-1"

    # 三参数拼串顺序与值
    tri = api.materials_retrieval(event_id="ev-1", camera_id="cam-9", limit=50)
    assert tri["ok"] is True and tri["count"] == 0
    assert seen[-1] == (
        "/api/ui/materials/retrieval?event_id=ev-1&camera_id=cam-9&limit=50"
    )

    # 全 None：不带任何查询参数（无 ?）
    none_q = api.materials_retrieval()
    assert none_q == {"ok": True, "items": [], "count": 0, "gaps": []}
    assert seen[-1] == "/api/ui/materials/retrieval"

    # 非法 limit（服务端 400）→ ok=False 如实，不伪装空账
    bad = api.materials_retrieval(event_id="ev-1", limit="abc")
    assert bad == {"ok": False, "items": [], "count": 0, "gaps": []}

    # 网络失败 → ok=False
    err = api.materials_retrieval(event_id="ev-x")
    assert err == {"ok": False, "items": [], "count": 0, "gaps": []}


def test_events_detail_evicted_retrieval_section_states(qt_app):
    """② 淘汰帧取回账小节：有数据→标题+计数+条目行+固定注记，按钮/结果行
    只在探测层 retrievable 条目；count=0 无 gaps→如实空态；gaps→逐原码
    列出；查询失败→整节隐藏（不造假）。"""
    copy_dict = ld._load_copy()
    source_ok = {"path": "/movies/a.mp4", "offset_s": 7.5, "exists": True}
    served = [
        # 1) 有数据：2 条 retrievable + 1 条不可取回
        {
            "event_id": "ev-1",
            "items": [
                _evicted_item(
                    "frame-1", retrievable=True, offset=12.5, source=source_ok
                ),
                _evicted_item(
                    "frame-2",
                    retrievable=False,
                    reason="pool_total_cap",
                    offset=None,
                    unavailable="segment_missing",
                ),
                _evicted_item(
                    "frame-3", retrievable=True, offset=3.0, source=source_ok
                ),
            ],
            "count": 3,
            "gaps": [],
        },
        # 2) 空账：count=0 且无 gaps
        {"event_id": "ev-1", "items": [], "count": 0, "gaps": []},
        # 3) 账面缺口
        {
            "event_id": "ev-1",
            "items": [],
            "count": 0,
            "gaps": [
                {"kind": "ledger_unavailable", "reason": "not persisted"},
                {"kind": "store_unavailable", "reason": "db not wired"},
            ],
        },
    ]
    calls = {"n": 0}

    def _routes(path: str):
        if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
            i = calls["n"]
            calls["n"] += 1
            if i < len(served):
                return 200, served[i]
            return 503, {"error": "storage unavailable"}
        return None

    page = _make_events_page_with_materials(qt_app, _routes)
    try:
        assert calls["n"] == 1

        # -- 有数据 --
        label = page._evicted_section_label
        assert label is not None
        assert label.objectName() == "DetailBlock_evicted"
        lines = label.text().split("\n")
        assert lines[0] == copy_dict["desktop"]["evictedTitle"]
        assert lines[1] == copy_dict["desktop"]["evictedCount"].format(n=3)
        # 条目行：frame_id · evict_reason 原码 · media_offset_s · 探测层状态
        assert lines[2] == (
            "frame-1 · event_frame_cap · 12.5 s · "
            + copy_dict["desktop"]["evictedRetrievable"]
        )
        assert lines[3] == (
            "frame-2 · pool_total_cap · "
            + copy_dict["desktop"]["evictedUnavailable"]
            + "segment_missing"
        )
        assert lines[4] == (
            "frame-3 · event_frame_cap · 3 s · "
            + copy_dict["desktop"]["evictedRetrievable"]
        )
        # 固定注记：探测层只查存在性，以实际取回为准（两层口径说明）
        assert lines[-1] == copy_dict["desktop"]["evictedNote"]
        # 按钮/结果行只在探测层 retrievable 条目
        assert len(page._evicted_buttons) == 2
        for btn in page._evicted_buttons:
            assert btn.text() == copy_dict["desktop"]["evictedFetch"]
        assert set(page._evicted_result_rows.keys()) == {0, 1}

        # -- 空账（count=0 且无 gaps）：如实空态行 --
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label2 = page._evicted_section_label
        assert label2 is not None
        lines2 = label2.text().split("\n")
        assert lines2[0] == copy_dict["desktop"]["evictedTitle"]
        assert lines2[1] == copy_dict["desktop"]["evictedEmpty"]
        assert copy_dict["desktop"]["evictedCount"] not in label2.text()
        assert lines2[-1] == copy_dict["desktop"]["evictedNote"]
        assert page._evicted_buttons == []
        assert page._evicted_result_rows == {}

        # -- gaps：逐原码列出（前缀 + kind 原码） --
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label3 = page._evicted_section_label
        assert label3 is not None
        text3 = label3.text()
        assert (
            copy_dict["desktop"]["evictedGaps"] + "ledger_unavailable" in text3
        )
        assert (
            copy_dict["desktop"]["evictedGaps"] + "store_unavailable" in text3
        )
        assert page._evicted_buttons == []

        # -- 查询失败（503）：整节隐藏，不伪造空账 --
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        assert page._evicted_section_label is None
        assert page._evicted_buttons == []
        assert page._evicted_result_rows == {}
    finally:
        page.close()


def test_events_detail_evicted_retrieval_truncates_to_eight(qt_app):
    """②补充 条目展示有界：最多 8 行 + 「其余 N 条」计数行；按钮也只给
    展示窗内的 retrievable 条目。"""
    copy_dict = ld._load_copy()
    source_ok = {"path": "/movies/a.mp4", "offset_s": 1.0, "exists": True}
    items = [
        _evicted_item(
            f"f-{i:02d}", retrievable=True, offset=i + 0.5, source=source_ok
        )
        for i in range(10)
    ]

    def _routes(path: str):
        if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
            return 200, {"event_id": "ev-1", "items": items, "count": 10, "gaps": []}
        return None

    page = _make_events_page_with_materials(qt_app, _routes)
    try:
        label = page._evicted_section_label
        assert label is not None
        text = label.text()
        lines = text.split("\n")
        # 标题 + 计数 + 8 条目 + 其余 + 注记
        assert len(lines) == 12
        assert lines[1] == copy_dict["desktop"]["evictedCount"].format(n=10)
        assert "f-07" in text and "f-00" in text
        assert "f-08" not in text and "f-09" not in text
        assert lines[10] == copy_dict["desktop"]["evictedRest"].format(n=2)
        assert lines[-1] == copy_dict["desktop"]["evictedNote"]
        # 有界：按钮只给展示窗内的 8 条
        assert len(page._evicted_buttons) == 8
        assert set(page._evicted_result_rows.keys()) == set(range(8))
    finally:
        page.close()


def test_events_detail_evicted_fetch_success_query_params_and_thumb(qt_app):
    """③成功路径：「取回此帧」→工作线程 GET source_frame(source.path,
    media_offset_s)→主线程缩略 QPixmap + 已取回行；探测层条目行原样保留
    （两层口径分开成行）。"""
    import base64

    from urllib.parse import parse_qs, urlparse

    copy_dict = ld._load_copy()
    png_bytes = _make_png_bytes()
    frame_paths: list[str] = []

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            frame_paths.append(path)
            return (
                200,
                {
                    "ok": True,
                    "image_base64": base64.b64encode(png_bytes).decode("ascii"),
                    "width": 4,
                    "height": 4,
                    "offset_s": 7.5,
                },
            )
        if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
            return (
                200,
                {
                    "event_id": "ev-1",
                    "items": [
                        _evicted_item(
                            "frame-1",
                            retrievable=True,
                            offset=7.5,
                            source={
                                "path": "/movies/a.mp4",
                                "offset_s": 7.5,
                                "exists": True,
                            },
                        )
                    ],
                    "count": 1,
                    "gaps": [],
                },
            )
        return None

    page = _make_events_page_with_materials(qt_app, _routes)
    try:
        assert len(page._evicted_buttons) == 1
        btn = page._evicted_buttons[0]
        assert btn.text() == copy_dict["desktop"]["evictedFetch"]
        btn.click()
        # 点击即进入在途态（不阻塞 UI：状态行先显示 loading）
        thumb, status = page._evicted_result_rows[0]
        assert status.text() == copy_dict["common"]["loading"]
        ok = _pump_until(
            lambda: status.text() == copy_dict["desktop"]["evictedFetched"]
        )
        assert ok is True
        assert thumb.pixmap() is not None and not thumb.pixmap().isNull()
        assert len(frame_paths) == 1
        qs = parse_qs(urlparse(frame_paths[0]).query)
        assert qs.get("source_ref") == ["/movies/a.mp4"]
        assert float(qs["offset_s"][0]) == 7.5
        # 两层口径：探测层结论（条目行）与取回层结果（结果行）并存
        section_text = page._evicted_section_label.text()
        assert copy_dict["desktop"]["evictedRetrievable"] in section_text
        assert copy_dict["desktop"]["evictedNote"] in section_text
    finally:
        page.close()


def test_events_detail_evicted_fetch_failure_reason_codes(qt_app):
    """③失败路径：取回层 reason_kind 原码直显（source_missing /
    source_unreadable / offset_beyond_media / 未知原码一律
    evictedUnavailable 前缀 + 原码；探测层取词表不适用于取回层）。"""
    copy_dict = ld._load_copy()
    for code in (
        "source_missing",
        "source_unreadable",
        "offset_beyond_media",
        "weird_fetch_code",
    ):

        def _routes(path: str, _code=code):
            if path.startswith("/api/ui/analyze/source_frame?"):
                return 200, {"ok": False, "reason_kind": _code}
            if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
                return (
                    200,
                    {
                        "event_id": "ev-1",
                        "items": [
                            _evicted_item(
                                "frame-1",
                                retrievable=True,
                                source={
                                    "path": "/movies/a.mp4",
                                    "offset_s": 7.5,
                                    "exists": True,
                                },
                            )
                        ],
                        "count": 1,
                        "gaps": [],
                    },
                )
            return None

        page = _make_events_page_with_materials(qt_app, _routes)
        try:
            page._evicted_buttons[0].click()
            expected = copy_dict["desktop"]["evictedUnavailable"] + code
            thumb, status = page._evicted_result_rows[0]
            ok = _pump_until(lambda: status.text() == expected)
            assert ok is True, f"reason_kind={code}"
            assert thumb.pixmap() is None or thumb.pixmap().isNull()
        finally:
            page.close()


def test_events_detail_evicted_fetch_decode_failure_shows_unreadable(qt_app):
    """③补充 取回字节解不出图（QPixmap 构造注入 None）：如实
    error.unreadable，不伪造缩略图。"""
    copy_dict = ld._load_copy()

    def _routes(path: str):
        if path.startswith("/api/ui/analyze/source_frame?"):
            return (
                200,
                {"ok": True, "image_base64": "AAAA", "width": 4, "height": 4},
            )
        if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
            return (
                200,
                {
                    "event_id": "ev-1",
                    "items": [
                        _evicted_item(
                            "frame-1",
                            retrievable=True,
                            source={
                                "path": "/movies/a.mp4",
                                "offset_s": 7.5,
                                "exists": True,
                            },
                        )
                    ],
                    "count": 1,
                    "gaps": [],
                },
            )
        return None

    page = _make_events_page_with_materials(qt_app, _routes)
    try:
        page._make_pixmap = lambda data: None
        page._evicted_buttons[0].click()
        thumb, status = page._evicted_result_rows[0]
        ok = _pump_until(
            lambda: status.text() == copy_dict["error"]["unreadable"]
        )
        assert ok is True
        assert thumb.pixmap() is None or thumb.pixmap().isNull()
    finally:
        page.close()


def test_events_detail_evicted_fetch_stale_and_foreign_event_dropped(qt_app):
    """③补充 序号+事件号双防迟到（同步直调渲染函数，不依赖线程时序）：
    未挂账序号丢弃；异事件号丢弃且不销账；同事件同序号如实渲染。"""
    copy_dict = ld._load_copy()

    def _routes(path: str):
        if path.startswith("/api/ui/materials/retrieval?event_id=ev-1"):
            return (
                200,
                {
                    "event_id": "ev-1",
                    "items": [
                        _evicted_item(
                            "frame-1",
                            retrievable=True,
                            source={
                                "path": "/movies/a.mp4",
                                "offset_s": 7.5,
                                "exists": True,
                            },
                        )
                    ],
                    "count": 1,
                    "gaps": [],
                },
            )
        return None

    page = _make_events_page_with_materials(qt_app, _routes)
    try:
        png_bytes = _make_png_bytes()
        thumb, status = page._evicted_result_rows[0]

        # 未挂账序号（清详情后的迟到响应）→ 丢弃
        page._on_evicted_fetch_done(
            {
                "event_id": "ev-1",
                "seq": 424242,
                "row_id": 0,
                "result": {"ok": True, "image": png_bytes},
            }
        )
        assert status.text() == ""
        assert thumb.isVisible() is False

        # 异事件号：丢弃且不销账（真实响应仍可落）
        page._evicted_pending[777] = 0
        page._on_evicted_fetch_done(
            {
                "event_id": "ev-other",
                "seq": 777,
                "row_id": 0,
                "result": {"ok": True, "image": png_bytes},
            }
        )
        assert status.text() == ""
        assert page._evicted_pending.get(777) == 0

        # 同事件同序号 → 如实渲染：缩略 QPixmap + 已取回
        page._on_evicted_fetch_done(
            {
                "event_id": "ev-1",
                "seq": 777,
                "row_id": 0,
                "result": {"ok": True, "image": png_bytes},
            }
        )
        assert status.text() == copy_dict["desktop"]["evictedFetched"]
        assert thumb.pixmap() is not None and not thumb.pixmap().isNull()
        assert 777 not in page._evicted_pending
    finally:
        page.close()


def test_events_detail_unattached_why_line_renders_under_list(qt_app):
    """④ 未归属小节「为什么未归属」说明行：有观察时渲染在列表下；空窗态
    不追加（无行可解释，保持原空态两行）。"""
    copy_dict = ld._load_copy()
    calls = {"n": 0}

    def _routes(path: str):
        if path.startswith("/api/ui/observations/unattached?"):
            calls["n"] += 1
            if calls["n"] == 1:
                return (
                    200,
                    {
                        "observations": [
                            {
                                "observed_at": 1764633010.0,
                                "kind": "person",
                                "object_ref": "obj-9",
                            }
                        ],
                        "count": 1,
                    },
                )
            return 200, {"observations": [], "count": 0}
        return None

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
        card_extra={"camera": "front", "t_last": "2026-12-02T09:10:12"},
        extra_routes=_routes,
    )
    try:
        label = page.unattached_label
        assert label is not None
        lines = label.text().split("\n")
        assert lines[0] == copy_dict["desktop"]["unattachedTitle"]
        assert "obj-9" in lines[1]
        # 「为什么未归属」说明行渲染在列表下
        assert lines[-1] == copy_dict["desktop"]["unattachedWhy"]

        # 空窗态：保持原两行，不追加说明
        page._clear_detail()
        page._on_event_selected(page.event_list.item(0), None)
        label2 = page.unattached_label
        assert label2 is not None
        assert label2.text() == (
            copy_dict["desktop"]["unattachedTitle"]
            + "\n"
            + copy_dict["desktop"]["unattachedNone"]
        )
    finally:
        page.close()


def test_offset_beyond_media_authorized_key_mapping_and_fallback(qt_app):
    """⑤ offset_beyond_media 用授权键：映射表指向
    desktop.reasonOffsetBeyondMedia 且键存在；回退序=词表键优先、英文常量
    兜底（键缺失不崩、不显键路径）。"""
    copy_dict = ld._load_copy()
    assert copy_dict["desktop"]["reasonOffsetBeyondMedia"] == "超出源片时长"
    assert (
        ld.SOURCE_FRAME_REASON_COPY_KEYS["offset_beyond_media"]
        == "desktop.reasonOffsetBeyondMedia"
    )

    page = _make_events_page_with_source_playback(
        qt_app,
        {
            "event_id": "ev-1",
            "playback_available": False,
            "reason_kind": "not_recorded",
            "reason": "not_recorded",
            "media_offset_s": None,
            "source_ref": None,
            "recording_intervals": [],
        },
    )
    try:
        # 键在 → 词表中文
        assert page._t_or(
            "desktop.reasonOffsetBeyondMedia",
            ld.SOURCE_FRAME_OFFSET_BEYOND_TEXT,
        ) == "超出源片时长"
        # 键缺 → 英文常量兜底
        assert page._t_or("desktop.noSuchKey", "Fallback phrase") == (
            "Fallback phrase"
        )
    finally:
        page.close()


def test_copy_desktop_evicted_and_unattached_keys_authorized():
    """⑥ 词表授权：desktop 段既有 25 键逐键钉值零改动；延伸批新增 14 键
    钉值；渲染消费键在 linux_desktop.py 源码中出现（unattachedTitle /
    unattachedNone 已授权、界面换用待与既有对拍断言同批切换，故不在消费
    断言之列）。"""
    copy_dict = ld._load_copy()
    desktop = copy_dict["desktop"]
    # —— 既有 25 键零改动 ——
    assert desktop["reanalyze"] == "重新分析（新运行）"
    assert desktop["query"] == "查询"
    assert desktop["openSource"] == "用系统播放器打开源片"
    assert desktop["sourceOffsetNote"] == "源片偏移（秒）——打开后需手动定位到该偏移"
    assert desktop["layerObserveChange"] == "变化观察层"
    assert desktop["layerDetectRun"] == "检测运行层"
    assert desktop["layerGatedSkip"] == "门控跳过层"
    assert desktop["layerSourceFrame"] == "源帧留存层"
    assert desktop["layerObjectObservation"] == "对象观察层（含未归属）"
    assert desktop["layerMaterialSent"] == "实际送出的模型材料层"
    assert desktop["layerConclusionReferenced"] == "结论引用层"
    assert desktop["reasonNotRecorded"] == "未开启录像"
    assert desktop["reasonSourceMissing"] == "源片已删除"
    assert desktop["reasonSourceReplaced"] == "源片已被替换"
    assert desktop["reasonSourceUnreadable"] == "源片不可读"
    assert desktop["noCoverage"] == "该秒没有任何层覆盖"
    assert desktop["linkedSplit"] == "与事件 {id} 同源（静默拆分）"
    assert desktop["rereadTitle"] == "回看补拍"
    assert desktop["rereadStatusCompleted"] == "补读完成"
    assert desktop["rereadStatusPartial"] == "补读部分完成"
    assert desktop["rereadStatusFailed"] == "补读失败"
    assert desktop["rereadStatusSkipped"] == "已跳过回看"
    assert desktop["rereadUnsavedNote"] == "部分秒未取回，已如实记录"
    assert desktop["rereadUnconfirmedNote"] == (
        "状态前后不同且未拍到过程；谁/什么造成变化仍未确认"
    )
    assert desktop["rereadRealFootageNote"] == "第一版启发式，真实素材未测"
    # —— 延伸批新增 14 键 ——
    assert desktop["reasonOffsetBeyondMedia"] == "超出源片时长"
    assert desktop["unattachedTitle"] == "未归属对象"
    assert desktop["unattachedNone"] == "该时间窗内无未归属观察"
    assert desktop["unattachedWhy"] == (
        "为什么未归属：对象在事件时间窗之后才出现、当时没有开放事件可挂，"
        "系统如实保持未归属，可按上列时间核对。"
    )
    assert desktop["evictedTitle"] == "淘汰帧取回账"
    assert desktop["evictedCount"] == "容量淘汰 {n} 帧"
    assert desktop["evictedEmpty"] == "本事件没有容量淘汰记录"
    assert desktop["evictedNote"] == (
        "探测层只查文件在盘与否（可能乐观）；能否真取回以「取回此帧」的实际结果为准"
    )
    assert desktop["evictedRetrievable"] == "探测可取回"
    assert desktop["evictedFetch"] == "取回此帧"
    assert desktop["evictedFetched"] == "已取回"
    assert desktop["evictedUnavailable"] == "不可取回："
    assert desktop["evictedGaps"] == "账面缺口："
    assert desktop["evictedRest"] == "其余 {n} 条"

    # —— 渲染消费键在桌面源码中出现（被消费，非死键） ——
    source_text = Path(ld.__file__).read_text(encoding="utf-8")
    for key in (
        "desktop.reasonOffsetBeyondMedia",
        "desktop.unattachedWhy",
        "desktop.evictedTitle",
        "desktop.evictedCount",
        "desktop.evictedEmpty",
        "desktop.evictedNote",
        "desktop.evictedRetrievable",
        "desktop.evictedFetch",
        "desktop.evictedFetched",
        "desktop.evictedUnavailable",
        "desktop.evictedGaps",
        "desktop.evictedRest",
    ):
        assert f'"{key}"' in source_text, key


def _segq_row(index, status="answered", answer="段内有人走动", frames=2,
              truncated=False):
    """按段拆问条目行构造（缺字段场景自行少传）。"""
    row = {"segment_index": index, "status": status,
           "answer_truncated": truncated}
    if answer is not None:
        row["answer"] = answer
    if frames is not None:
        row["frame_count"] = frames
    return row


def test_events_detail_segment_questions_section_renders(qt_app):
    """解法②桌面延伸：「按段拆问」小节——块在→标题/逐条/meta/注记；
    answered 用授权词、其余 status 原码直显；截断标记；缺字段不编。"""
    copy_dict = ld._load_copy()
    detail = {
        "analysis": "门口有人停留",
        "segment_questions": [
            _segq_row(0, status="answered", answer="段0有人走动"),
            _segq_row(1, status="skipped_queue_busy", answer=None),
            _segq_row(2, status="answered", answer="x" * 600,
                      truncated=True),
        ],
        "segment_questions_meta": {"total_segments": 5,
                                   "skipped_segments": 2,
                                   "unlabeled_frames": 3},
    }
    page = _make_events_page_with_source_playback(
        qt_app,
        {"event_id": "ev-1", "playback_available": False,
         "reason_kind": "not_recorded", "reason": "",
         "media_offset_s": None, "source_ref": None,
         "recording_intervals": []},
        detail_payload=detail,
    )
    try:
        label = page.segment_questions_label
        assert label is not None
        lines = label.text().split("\n")
        assert lines[0] == copy_dict["desktop"]["segqTitle"]
        # answered 行：seg0 · 帧数 · 授权词 · 答案
        assert lines[1] == (
            "seg0 · "
            + copy_dict["desktop"]["segqFrames"].format(n=2)
            + " · "
            + copy_dict["desktop"]["segqStatusAnswered"]
            + " · 段0有人走动"
        )
        # 非 answered：原码直显，不翻译
        assert "skipped_queue_busy" in lines[2]
        assert copy_dict["desktop"]["segqStatusAnswered"] not in lines[2]
        # 截断答案：追加截断标记
        assert lines[3].startswith("seg2 · ")
        assert copy_dict["desktop"]["segqTruncated"] in lines[3]
        # meta 行：总段数 · 跳过 · 无标签帧（授权词+计数）
        meta_line = lines[4]
        assert copy_dict["desktop"]["segqMetaTotal"].format(n=5) in meta_line
        assert copy_dict["desktop"]["segqStatusSkipped"] in meta_line
        assert " 2" in meta_line
        assert copy_dict["desktop"]["segqMetaUnlabeled"].format(n=3) in meta_line
        # 注记固定一行收尾
        assert lines[-1] == copy_dict["desktop"]["segqNote"]
    finally:
        page.close()


def test_events_detail_segment_questions_rest_cap_and_order(qt_app):
    """解法②桌面延伸：条目超 SEGQ_SHOW_MAX 时只画前 6 行+「其余 N 条」；
    行序=块内顺序（选择排序在理解链侧已完成）。"""
    copy_dict = ld._load_copy()
    detail = {
        "segment_questions": [
            _segq_row(i, status="skipped_budget", answer=None)
            for i in range(8)
        ],
        "segment_questions_meta": {"total_segments": 8,
                                   "skipped_segments": 2},
    }
    page = _make_events_page_with_source_playback(
        qt_app,
        {"event_id": "ev-1", "playback_available": False,
         "reason_kind": "not_recorded", "reason": "",
         "media_offset_s": None, "source_ref": None,
         "recording_intervals": []},
        detail_payload=detail,
    )
    try:
        label = page.segment_questions_label
        assert label is not None
        lines = label.text().split("\n")
        row_lines = [ln for ln in lines if ln.startswith("seg")]
        assert len(row_lines) == ld.SEGQ_SHOW_MAX
        assert row_lines[0].startswith("seg0 ·")
        assert row_lines[-1].startswith(
            "seg%d ·" % (ld.SEGQ_SHOW_MAX - 1))
        assert copy_dict["desktop"]["segqRest"].format(n=2) in lines
        # skipped_budget 原码直显（只有 answered 用授权词）
        assert "skipped_budget" in row_lines[0]
        assert copy_dict["desktop"]["segqStatusAnswered"] not in label.text()
        # meta 行只有提供的键（skipped_segments=2 有，无标签帧缺失不编）
        assert copy_dict["desktop"]["segqStatusSkipped"] in label.text()
        assert copy_dict["desktop"]["segqMetaUnlabeled"] not in label.text()
    finally:
        page.close()


def test_events_detail_segment_questions_absent_hidden(qt_app):
    """解法②桌面延伸：详情无 segment_questions 块→整节隐藏（label 为
    None），不造假空节。"""
    page = _make_events_page_with_source_playback(
        qt_app,
        {"event_id": "ev-1", "playback_available": False,
         "reason_kind": "not_recorded", "reason": "",
         "media_offset_s": None, "source_ref": None,
         "recording_intervals": []},
        detail_payload={"analysis": "门口有人停留"},
    )
    try:
        assert page.segment_questions_label is None
    finally:
        page.close()


def test_events_detail_segment_questions_unknown_status_and_missing(qt_app):
    """解法②桌面延伸：未知 status 原码直显；缺帧数/答案的条目不编
    （缺的部分整段不出现）。"""
    copy_dict = ld._load_copy()
    detail = {
        "segment_questions": [
            {"segment_index": 3, "status": "weird_state"},
        ],
    }
    page = _make_events_page_with_source_playback(
        qt_app,
        {"event_id": "ev-1", "playback_available": False,
         "reason_kind": "not_recorded", "reason": "",
         "media_offset_s": None, "source_ref": None,
         "recording_intervals": []},
        detail_payload=detail,
    )
    try:
        label = page.segment_questions_label
        assert label is not None
        lines = label.text().split("\n")
        row_line = lines[1]
        assert row_line == "seg3 · weird_state"
        assert copy_dict["desktop"]["segqFrames"].format(n=0) not in row_line
        assert copy_dict["desktop"]["segqTruncated"] not in row_line
        # meta 键缺失：不显示 meta 行（不补 0）
        assert copy_dict["desktop"]["segqMetaTotal"] not in label.text()
    finally:
        page.close()


def test_devices_add_wizard_source_kind_mapping_three_modes(qt_app):
    """加相机向导契约：network→rtsp、local→camera、file→file 且统一键名 source，
    probe 与 create 均携带一致的 source_kind + source。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()

    cases = [
        ("network", "rtsp://192.168.1.64:554/stream", "rtsp",
         "rtsp://192.168.1.64:554/stream", "前门"),
        ("local", "2", "camera", "2", "USB相机"),
        ("local", "", "camera", "0", "默认本机"),
        ("file", "/media/demo/gate.mp4", "file", "/media/demo/gate.mp4", "录像样本"),
    ]
    for ui_kind, raw_input, expected_kind, expected_source, cam_name in cases:
        api = _DevicesStubApi([])
        page = DevicesPage(api, ld.States(copy_dict))
        try:
            wizard = page._build_add_wizard()
            refs = wizard._wizard_refs
            if ui_kind == "network":
                refs["radio_network"].setChecked(True)
                refs["address_input"].setText(raw_input)
            elif ui_kind == "local":
                refs["radio_local"].setChecked(True)
                refs["local_input"].setText(raw_input)
            else:
                refs["radio_file"].setChecked(True)
                refs["file_input"].setText(raw_input)

            refs["advance"]()  # 步 1→2：probe
            assert ("probe", {"source_kind": expected_kind,
                              "source": expected_source}) in api.posts
            assert refs["next_btn"].isEnabled() is True

            refs["advance"]()  # 步 2→3
            refs["name_input"].setText(cam_name)
            refs["advance"]()  # 步 3→4：create
            assert (
                "create",
                {
                    "id": cam_name,
                    "name": cam_name,
                    "enabled": True,
                    "source_kind": expected_kind,
                    "source": expected_source,
                },
            ) in api.posts
            assert (
                copy_dict["devicesAdd"]["stepOf"].format(i=4, n=4)
                in refs["step_bar"].text()
            )
        finally:
            page.close()


def test_devices_add_wizard_probe_failure_blocks_advance_and_shows_reason(qt_app):
    """加相机向导契约：连接测试非 200 或 ok=False 时拦截在第 2 步并显示后端错误原文。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()

    class _FailProbeApi(_DevicesStubApi):
        def __init__(self, resp):
            super().__init__([])
            self._resp = resp

        def probe_camera(self, payload):
            self.posts.append(("probe", payload))
            return self._resp

    for resp, expected_token in (
        ((400, {"ok": False, "reasons": ["unsupported"]}), "unsupported"),
        ((200, {"ok": False, "reasons": ["unreachable"]}), "unreachable"),
    ):
        api = _FailProbeApi(resp)
        page = DevicesPage(api, ld.States(copy_dict))
        try:
            wizard = page._build_add_wizard()
            refs = wizard._wizard_refs
            refs["address_input"].setText("rtsp://example/bad")
            refs["advance"]()  # 步 1→2：测试失败
            assert refs["next_btn"].isEnabled() is False
            assert expected_token in refs["test_label"].text()
            assert copy_dict["devicesAdd"]["testFail"] in refs["test_label"].text()
            # 再次触发 advance 必须仍停在第 2 步，不得推进到命名步
            refs["advance"]()
            assert (
                copy_dict["devicesAdd"]["stepOf"].format(i=2, n=4)
                in refs["step_bar"].text()
            )
        finally:
            page.close()


def test_devices_add_wizard_create_failure_blocks_done_and_recovers(qt_app):
    """加相机向导契约：create 非 200 或 ok=False 时拦截在第 3 步并显示后端错误原文，
    绝不误报完成；修正后成功路径可正常推进到第 4 步。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()

    class _SwitchCreateApi(_DevicesStubApi):
        def __init__(self):
            super().__init__([])
            self.create_resp = (400, {"ok": False, "reason": "source_required"})

        def create_camera(self, payload):
            self.posts.append(("create", payload))
            return self.create_resp

    api = _SwitchCreateApi()
    page = DevicesPage(api, ld.States(copy_dict))
    try:
        wizard = page._build_add_wizard()
        refs = wizard._wizard_refs
        refs["address_input"].setText("rtsp://example/stream")
        refs["advance"]()  # 步 1→2（成功）
        refs["advance"]()  # 步 2→3
        refs["name_input"].setText("门口")

        # 第一次提交：400 source_required → 必须拦在第 3 步并显示原文
        refs["advance"]()
        assert (
            copy_dict["devicesAdd"]["stepOf"].format(i=3, n=4)
            in refs["step_bar"].text()
        )
        assert "source_required" in refs["error_label"].text()
        assert copy_dict["devicesAdd"]["saveFail"] in refs["error_label"].text()
        assert refs["next_btn"].isEnabled() is True

        # 第二次提交：200 但 ok=False → 仍必须拦在第 3 步
        api.create_resp = (200, {"ok": False, "reason": "name_required"})
        refs["advance"]()
        assert (
            copy_dict["devicesAdd"]["stepOf"].format(i=3, n=4)
            in refs["step_bar"].text()
        )
        assert "name_required" in refs["error_label"].text()

        # 第三次提交：200 + ok=True → 推进到第 4 步并清空错误
        api.create_resp = (200, {"ok": True, "camera": {"id": "门口"}})
        refs["advance"]()
        assert (
            copy_dict["devicesAdd"]["stepOf"].format(i=4, n=4)
            in refs["step_bar"].text()
        )
        assert refs["error_label"].text() == ""
        assert refs["next_btn"].isEnabled() is False
    finally:
        page.close()


# ===== 首页「最近事件」时间线（产品代码已落 74eb62ff/c9127d4a；本节为补测）=====


def _ready_home_snapshot(recent_events, attention=None):
    """首页刷新 worker 快照的最小 ready 形状（_apply_snapshot 全键 .get 容错）。"""
    return {
        "ready": {"status": "ready"},
        "cameras": [],
        "summary": None,
        "attention": list(attention or []),
        "frames": {},
        "recent_events": recent_events,
    }


def _recent_events_requester(events_items, detail_by_id):
    """时间线测试共用假路由：cameras 空、events 第一页、按 id 的 detail。"""

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        if path == "/api/ui/cameras":
            return 200, json.dumps([]).encode("utf-8")
        if path == "/api/ui/events" or path.startswith("/api/ui/events?"):
            return 200, json.dumps(
                {"items": events_items, "next_cursor": None}
            ).encode("utf-8")
        for eid, payload in (detail_by_id or {}).items():
            if path.startswith("/api/ui/events/%s" % eid):
                return 200, json.dumps(payload).encode("utf-8")
        return 404, b""

    return ld.DesktopApi(requester=_requester)


def test_home_recent_timeline_render_format_and_empty(qt_app):
    """时间线渲染：行文本格式、epoch/ISO 双时间形态、40 字截断、缺 event_id
    行跳过、空列表如实显示 recentEmpty 空态。"""
    import re

    from PySide6.QtWidgets import QLabel

    copy_dict = ld._load_copy()
    api = _recent_events_requester([], {})
    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=api, copy_dict=copy_dict, auto_refresh=False)
    try:
        win._apply_snapshot(
            _ready_home_snapshot(
                [
                    {
                        "event_id": "ev-2",
                        "t_start": "2026-12-11T09:30:00",
                        "camera_name": "门口",
                        "text": "有人停留",
                    },
                    {
                        "event_id": "ev-1",
                        "t_start": 1765411200,
                        "camera": "后院",
                        "text": "x" * 50,
                    },
                    {
                        # 缺 event_id → 跳过，不造假行
                        "t_start": "2026-12-11T08:00:00",
                        "camera_name": "侧门",
                        "text": "无 id",
                    },
                    "not-a-dict",
                ]
            )
        )
        layout = win.recent_list_layout
        assert layout.count() == 2, layout.count()
        row0 = layout.itemAt(0).widget()
        assert row0._event_id == "ev-2"
        assert row0.text() == "12-11 09:30 · 门口 · 有人停留"
        row1 = layout.itemAt(1).widget()
        assert row1._event_id == "ev-1"
        m = re.match(r"^(\d{2}-\d{2} \d{2}:\d{2}) · 后院 · (x+)$", row1.text())
        assert m, row1.text()
        assert len(m.group(2)) == 40  # RECENT_EVENT_TEXT_MAX_CHARS 截断

        # 空列表 → recentEmpty 空态（不造假数据）
        win._apply_snapshot(_ready_home_snapshot([]))
        assert win.recent_list_layout.count() == 1
        empty = win.recent_list_layout.itemAt(0).widget()
        assert isinstance(empty, QLabel)
        assert empty.text() == copy_dict["home"]["recentEmpty"]
    finally:
        win.close()


def test_home_recent_row_click_switches_to_events_and_focuses(qt_app):
    """行左键点击（真实鼠标路径）→ 切事件页并精确选中该事件行（非第 0 行回退）。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    eid = "ev-77"
    items = [
        {
            "event_id": "ev-88",
            "t_start": "2026-12-11T10:00:00",
            "camera_name": "门口",
            "text": "前",
        },
        {
            "event_id": "ev-77",
            "t_start": "2026-12-11T09:00:00",
            "camera_name": "后院",
            "text": "后",
        },
    ]
    api = _recent_events_requester(
        items,
        {
            "ev-77": {"event_id": "ev-77", "state": "closed"},
            "ev-88": {"event_id": "ev-88", "state": "closed"},
        },
    )
    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=api, copy_dict=ld._load_copy(), auto_refresh=False)
    try:
        win._apply_snapshot(_ready_home_snapshot([items[1]]))
        assert win.content_stack.currentIndex() == 0
        row = win.recent_list_layout.itemAt(0).widget()
        assert row._event_id == eid
        QTest.mouseClick(row, Qt.MouseButton.LeftButton)
        assert win.content_stack.currentIndex() == 2
        assert win._active_nav == "events"
        assert win.events_page.has_loaded is True
        assert win.events_page.event_list.count() == 2
        cur = win.events_page.event_list.currentItem()
        assert cur is not None
        assert str(cur.data(Qt.ItemDataRole.UserRole)) == eid
    finally:
        win.close()


def test_home_recent_row_click_without_navigation_callback_stays_home(qt_app):
    """未注入 navigate_to_events 时：不切页、不崩，页内仍完成首载与定位。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    eid = "ev-77"
    items = [
        {
            "event_id": "ev-77",
            "t_start": "2026-12-11T09:00:00",
            "camera_name": "后院",
            "text": "后",
        }
    ]
    api = _recent_events_requester(
        items, {"ev-77": {"event_id": "ev-77", "state": "closed"}}
    )
    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=api, copy_dict=ld._load_copy(), auto_refresh=False)
    try:
        win.events_page.navigate_to_events = None
        win._apply_snapshot(_ready_home_snapshot([items[0]]))
        assert win.content_stack.currentIndex() == 0
        row = win.recent_list_layout.itemAt(0).widget()
        QTest.mouseClick(row, Qt.MouseButton.LeftButton)
        assert win.content_stack.currentIndex() == 0
        assert win.events_page.has_loaded is True
        cur = win.events_page.event_list.currentItem()
        assert cur is not None
        assert str(cur.data(Qt.ItemDataRole.UserRole)) == eid
    finally:
        win.close()


def test_home_recent_copy_keys_pinned():
    """home.recent 三键钉值（授权词条入表；recentMore 本刀仅授权不渲染）。"""
    c = ld._load_copy()
    assert c["home"]["recentTitle"] == "最近事件"
    assert c["home"]["recentEmpty"] == "还没有事件，添加相机后会出现在这里"
    assert c["home"]["recentMore"] == "在事件页查看全部"


def test_recent_event_line_honest_gaps():
    """t_start 缺失/不可解析 → 时间位如实留空；text None → 空串，不伪造。"""
    assert ld._format_recent_event_line(
        {"event_id": "e", "t_start": "not-a-ts", "camera_name": "门口", "text": "abc"}
    ) == " · 门口 · abc"
    assert ld._format_recent_event_line(
        {"event_id": "e", "t_start": None, "camera": "c", "text": None}
    ) == " · c · "


def test_event_row_format_pinned_and_honest_gaps():
    """事件页/回放页共用行格式：时间格式化、非空段连接、第二行仅非空追加。"""
    assert ld._format_event_row(
        {
            "event_id": "e",
            "t_start": "2026-12-11T21:49:00",
            "camera_name": "Cam Unatt",
            "category": "",
            "state": "closed",
            "text": "有人停留",
        }
    ) == "12-11 21:49 · Cam Unatt · closed\n有人停留"
    # 全空段：时间缺失/不可解析如实留空，不产生双间隔点，无空行
    assert ld._format_event_row(
        {"event_id": "e", "t_start": None, "text": None}
    ) == ""
    assert ld._format_event_row(
        {"event_id": "e", "t_start": "not-a-ts", "camera_name": "门口"}
    ) == "门口"
    # epoch 秒时间形态
    import re

    assert re.match(
        r"^\d{2}-\d{2} \d{2}:\d{2} · Cam · closed$",
        ld._format_event_row(
            {"t_start": 1765411200, "camera_name": "Cam", "state": "closed"}
        ),
    )


def test_desktop_api_attention_limit_passthrough():
    """attention limit=服务器既有 query 参数纯透传；缺省不带 query（同旧路径）。"""
    seen: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        seen.append(path)
        if path.startswith("/api/ui/attention"):
            return 200, json.dumps({"events": [
                {"event_id": "ev-1", "camera": "门口"},
                {"event_id": "ev-2", "camera": "后院"},
            ]}).encode("utf-8")
        return 404, b""

    api = ld.DesktopApi(requester=_requester)
    rows = api.attention(limit=20)
    assert seen[-1] == "/api/ui/attention?limit=20"
    assert [r["event_id"] for r in rows] == ["ev-1", "ev-2"]
    api.attention()
    assert seen[-1] == "/api/ui/attention"
    # 夹取到服务器合同 1..20
    api.attention(limit=99)
    assert seen[-1] == "/api/ui/attention?limit=20"
    api.attention(limit=0)
    assert seen[-1] == "/api/ui/attention?limit=1"


def test_topbar_bell_count_visibility_and_disabled(qt_app):
    """铃铛：0 条禁用灰、>0 红调显「需要关注 N」；快照驱动。"""
    copy_dict = ld._load_copy()
    api = _recent_events_requester([], {})
    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=api, copy_dict=copy_dict, auto_refresh=False)
    try:
        assert win.bell_btn.isEnabled() is False
        assert win.bell_btn.property("has_attention") == "false"
        win._apply_snapshot(
            _ready_home_snapshot(
                [],
                attention=[{"event_id": "ev-9", "camera": "门口"}],
            )
        )
        assert win.bell_btn.isEnabled() is True
        assert win.bell_btn.property("has_attention") == "true"
        assert win.bell_btn.text() == "%s 1" % copy_dict["desktop"]["bellTip"]
        assert win._attention_rows[0]["event_id"] == "ev-9"
        win._apply_snapshot(
            _ready_home_snapshot([], attention=[])
        )
        assert win.bell_btn.isEnabled() is False
        assert win.bell_btn.property("has_attention") == "false"
        assert win.bell_btn.text() == copy_dict["desktop"]["bellTip"]
    finally:
        win.close()


def test_bell_click_switches_to_events_and_focuses_first_attention(qt_app):
    """铃铛点击（真实鼠标路径）→ 切事件页并直达最新需要关注事件。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    items = [
        {"event_id": "ev-88", "t_start": "2026-12-11T10:00:00",
         "camera_name": "门口", "text": "前"},
        {"event_id": "ev-77", "t_start": "2026-12-11T09:00:00",
         "camera_name": "后院", "text": "后"},
    ]
    api = _recent_events_requester(
        items,
        {"ev-77": {"event_id": "ev-77", "state": "closed"},
         "ev-88": {"event_id": "ev-88", "state": "closed"}},
    )
    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=api, copy_dict=ld._load_copy(), auto_refresh=False)
    try:
        win._apply_snapshot(
            _ready_home_snapshot(
                [],
                attention=[
                    {"event_id": "ev-77", "camera": "后院"},
                    {"event_id": "ev-88", "camera": "门口"},
                ],
            )
        )
        assert win.content_stack.currentIndex() == 0
        QTest.mouseClick(win.bell_btn, Qt.MouseButton.LeftButton)
        assert win.content_stack.currentIndex() == 2
        assert win._active_nav == "events"
        cur = win.events_page.event_list.currentItem()
        assert cur is not None
        assert str(cur.data(Qt.ItemDataRole.UserRole)) == "ev-77"

        # 无 attention 行时点击不动作（不切页、不选中）
        win._switch_nav("home")
        win.events_page.event_list.setCurrentRow(-1)
        win._apply_snapshot(_ready_home_snapshot([], attention=[]))
        QTest.mouseClick(win.bell_btn, Qt.MouseButton.LeftButton)
        assert win.content_stack.currentIndex() == 0
        assert win.events_page.event_list.currentRow() == -1
    finally:
        win.close()


def test_desktop_bell_tip_copy_pinned():
    """desktop.bellTip 钉值（纯新增键）。"""
    assert ld._load_copy()["desktop"]["bellTip"] == "需要关注"


# ==================================================================
# 关注区域圈选编辑器（ZonesEditorDialog / DesktopApi.zones_raw+save_zones）
# ==================================================================


def _zone_config_payload():
    """GET /api/zones/<cam> 的真实 payload 形态（grid/zones/runtime/revision）。"""
    return {
        "camera": "cam-a",
        "grid": {"rows": 6, "cols": 8},
        "zones": [
            {"id": "gate", "name": "门口", "cells": [1, 5, 9], "severity": "high"},
            {"id": "yard", "name": "后院", "cells": [20]},
        ],
        "zone_source": "db:zones.sqlite3",
        "runtime": "active",
        "revision": 7,
        "pending": False,
    }


def _zones_requester(config="UNSET", frame=b"NOFRAME"):
    """GET 注入：/api/zones/cam-a 与 /api/frame/cam-a；config=None → 404 原码。"""

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        if path == "/api/zones/cam-a":
            if config is None:
                return 404, json.dumps({"error": "camera not found"}).encode("utf-8")
            return 200, json.dumps(config).encode("utf-8")
        if path == "/api/frame/cam-a" or path.startswith("/api/frame/cam-a?"):
            if frame is None:
                return 404, b""
            if frame != b"NOFRAME":
                return 200, frame
            return 404, b""
        raise OSError("connection refused")

    return _requester


def _tiny_png_bytes() -> bytes:
    """合成 4×4 PNG（QPixmap 序列化；需 qt_app 已就绪）。"""
    from PySide6.QtCore import QBuffer
    from PySide6.QtGui import QPixmap

    pix = QPixmap(4, 4)
    pix.fill()
    buf = QBuffer()
    buf.open(QBuffer.OpenModeFlag.WriteOnly)
    pix.save(buf, "PNG")
    return bytes(buf.data())


def _make_zones_editor(qt_app, config=None, frame=b"NOFRAME", post_result=None):
    """经 DevicesPage._build_zones_editor 构建编辑器（真实 DesktopApi 注入）。"""
    posted: list[tuple[str, dict]] = []

    def _poster(path, body, payload):
        posted.append((path, json.loads(body.decode("utf-8"))))
        if post_result is None:
            return 200, json.dumps({"ok": True, "runtime": "queued"}).encode("utf-8")
        status, data = post_result
        return status, json.dumps(data).encode("utf-8")

    api = ld.DesktopApi(requester=_zones_requester(config, frame), poster=_poster)
    page = ld.get_devices_page_class()(api, ld.States(ld._load_copy()))
    editor = page._build_zones_editor("cam-a")
    return page, editor, posted


def test_desktop_api_save_zones_body_pin_and_error_branches():
    """save_zones：POST /api/zones/save body 钉值（含/不含 expected_revision）；
    400/503 原样透传；poster 抛异常 → (0, None)。"""
    posted: list[tuple[str, bytes, dict]] = []

    def _poster(path, body, payload):
        posted.append((path, body, payload))
        return 200, json.dumps({"ok": True}).encode("utf-8")

    api = ld.DesktopApi(poster=_poster)
    zones = [{"id": "z1", "name": "n", "cells": [1, 2]}]
    status, data = api.save_zones("cam-a", zones)
    assert status == 200 and data == {"ok": True}
    path, body, payload = posted[-1]
    assert path == "/api/zones/save"
    assert body == json.dumps(
        {"camera": "cam-a", "zones": [{"id": "z1", "name": "n", "cells": [1, 2]}]},
        ensure_ascii=False,
    ).encode("utf-8")
    assert payload == {"camera": "cam-a", "zones": zones}

    api.save_zones("cam-a", zones, expected_revision=7)
    _, body, _ = posted[-1]
    assert json.loads(body.decode("utf-8")) == {
        "camera": "cam-a",
        "zones": zones,
        "expected_revision": 7,
    }

    def _poster_400(path, body, payload):
        return 400, json.dumps({"error": "invalid_zones"}).encode("utf-8")

    def _poster_503(path, body, payload):
        return 503, json.dumps({"error": "db_unavailable"}).encode("utf-8")

    status, data = ld.DesktopApi(poster=_poster_400).save_zones("cam-a", zones)
    assert status == 400 and data == {"error": "invalid_zones"}
    status, data = ld.DesktopApi(poster=_poster_503).save_zones("cam-a", zones)
    assert status == 503 and data == {"error": "db_unavailable"}

    def _poster_boom(path, body, payload):
        raise OSError("connection refused")

    status, data = ld.DesktopApi(poster=_poster_boom).save_zones("cam-a", zones)
    assert status == 0 and data is None


def test_desktop_api_zones_raw_passthrough():
    """zones_raw：200 配置原样、404 error 原样、网络异常 (0, None)、空 id (0, None)。"""
    config = _zone_config_payload()
    api = ld.DesktopApi(requester=_zones_requester(config))
    status, payload = api.zones_raw("cam-a")
    assert status == 200 and payload == config
    assert api.zones("cam-a") == config  # 既有 zones() 行为不回归

    api404 = ld.DesktopApi(requester=_zones_requester(None))
    status, payload = api404.zones_raw("cam-a")
    assert status == 404 and payload == {"error": "camera not found"}

    def _boom(method, path):
        raise OSError("connection refused")

    status, payload = ld.DesktopApi(requester=_boom).zones_raw("cam-a")
    assert status == 0 and payload is None
    status, payload = ld.DesktopApi(requester=_boom).zones_raw("")
    assert status == 0 and payload is None


def test_zones_editor_renders_loaded_config_and_highlight(qt_app):
    """注入 requester 渲染真实 zone_config：网格尺寸/既有 cells 高亮/未识别键
    保留/无帧灰底注记，不造假帧。"""
    png = _tiny_png_bytes()
    config = _zone_config_payload()
    page, editor, _posted = _make_zones_editor(qt_app, config, frame=png)
    try:
        assert editor.windowTitle() == ld._load_copy()["devices"]["detailZones"]
        assert editor._editable is True
        assert editor._rows == 6 and editor._cols == 8
        grid = editor._refs["grid"]
        assert grid.rows == 6 and grid.cols == 8
        # 既有区域 0 选中：cells {1,5,9} 高亮，区域 1 淡显 {20}。
        assert grid._members_by_zone == {0: {1, 5, 9}, 1: {20}}
        assert grid._selected == 0
        assert editor._selected == 0
        # 未识别键 severity 原样保留在模型与 payload。
        assert editor._zones[0]["severity"] == "high"
        assert editor._snapshot_runtime == "active"
        assert editor._snapshot_revision == 7
        # 列表两行，首行含名称与格数词条。
        lst = editor._refs["list"]
        assert lst.count() == 2
        assert "门口" in lst.item(0).text()
        assert ld._load_copy()["devices"]["zoneCells"].format(n=3) in lst.item(0).text()
        # 有帧：帧注记为空；画布持有真实位图。
        assert editor._refs["frame_note"].text() == ""
        assert grid._pixmap is not None
        # 快照 revision int → 保存透传 expected_revision=7（save 分支单测另锁）。
        assert editor.build_payload()[0]["cells"] == [1, 5, 9]
    finally:
        editor.close()
        page.close()

    # 无帧：灰底注记 devices.readFailed，不造假帧，照样可编辑。
    page2, editor2, _p2 = _make_zones_editor(qt_app, config, frame=None)
    try:
        assert editor2._refs["frame_note"].text() == (
            ld._load_copy()["devices"]["readFailed"]
        )
        assert editor2._refs["grid"]._pixmap is None
        assert editor2._editable is True
    finally:
        editor2.close()
        page2.close()


def test_zones_editor_toggle_and_save_full_payload(qt_app):
    """程序化 toggle 格子 → 保存 payload 整份含未改动区域与未识别键
    （severity 原样带回），body 钉值含 expected_revision=快照 revision。"""
    config = _zone_config_payload()
    page, editor, posted = _make_zones_editor(qt_app, config)
    try:
        # 选中区域 0（载入默认）：+2、-9 → cells [1,2,5]。
        editor._toggle_cell(2)
        editor._toggle_cell(9)
        assert editor._zones[0]["cells"] == [1, 2, 5]
        # 区域 1 未动。
        assert editor._zones[1]["cells"] == [20]

        editor._save()
        assert len(posted) == 1
        path, body = posted[0]
        assert path == "/api/zones/save"
        assert body == {
            "camera": "cam-a",
            # 整份提交：两行都在；除 cells 外其余键（含 severity）原样保留。
            "zones": [
                {"id": "gate", "name": "门口", "cells": [1, 2, 5], "severity": "high"},
                {"id": "yard", "name": "后院", "cells": [20]},
            ],
            "expected_revision": 7,
        }
        # runtime=active 快照 → 已保存并关闭。
        assert editor.was_saved is True
        from PySide6.QtWidgets import QDialog

        assert editor.result() == QDialog.DialogCode.Accepted
        assert editor._refs["status"].text() == (
            ld._load_copy()["devices"]["detailSaved"]
        )
    finally:
        editor.close()
        page.close()


def test_zones_editor_add_delete_rename_zone(qt_app):
    """新增区域默认 id 唯一 zone-N、可改名；删除区域后 payload 不含该行。"""
    config = _zone_config_payload()
    config["zones"] = [{"id": "zone-1", "name": "旧区", "cells": [3]}]
    page, editor, posted = _make_zones_editor(qt_app, config)
    try:
        editor._add_zone()
        # zone-1 已占用 → 新 id 唯一为 zone-2，且新行自动选中。
        assert editor._zones[-1]["id"] == "zone-2"
        assert editor._selected == 1
        editor._toggle_cell(11)
        editor._refs["name_input"].setText("禁区")
        assert editor._zones[-1]["name"] == "禁区"
        # 选中行 0 删除 zone-1。
        editor._refs["list"].setCurrentRow(0)
        editor._delete_zone()
        assert [z["id"] for z in editor._zones] == ["zone-2"]
        editor._save()
        _, body = posted[-1]
        assert body["zones"] == [{"id": "zone-2", "name": "禁区", "cells": [11]}]
    finally:
        editor.close()
        page.close()

    # 空列表新增 → zone-1。
    empty = _zone_config_payload()
    empty["zones"] = []
    page2, editor2, _posted2 = _make_zones_editor(qt_app, empty)
    try:
        assert editor2._selected is None
        assert editor2._refs["hint"].text() == (
            ld._load_copy()["desktop"]["zonesEmpty"]
        )
        editor2._add_zone()
        assert editor2._zones[0]["id"] == "zone-1"
        assert editor2._selected == 0
    finally:
        editor2.close()
        page2.close()


def test_zones_editor_get_failure_not_editable(qt_app):
    """GET 失败/404：对话框内如实显示 error 原码、不可编辑、不造网格不造数据。"""
    page, editor, posted = _make_zones_editor(qt_app, None)
    try:
        assert editor._editable is False
        assert editor._zones == []
        assert editor._refs.get("grid") is None  # 不画网格（不造数据）
        status_text = editor._refs["status"].text()
        assert status_text == (
            ld._load_copy()["desktop"]["zonesLoadFail"] + "camera not found"
        )
        # 保存/新增/删除/圈选全部拒绝，不发 POST。
        editor._save()
        editor._add_zone()
        editor._delete_zone()
        editor._toggle_cell(1)
        assert posted == []
        # 失败态不构建编辑控件（只有错误行与关闭键）。
        assert "save_btn" not in editor._refs
        assert "add_btn" not in editor._refs
        assert "list" not in editor._refs
        assert "close_btn" in editor._refs
    finally:
        editor.close()
        page.close()

    # 网络中断：HTTP 0 如实显示（body 无 error 时按状态显示）。
    def _boom(method, path):
        raise OSError("connection refused")

    api = ld.DesktopApi(requester=_boom)
    page2 = ld.get_devices_page_class()(api, ld.States(ld._load_copy()))
    editor2 = page2._build_zones_editor("cam-a")
    try:
        assert editor2._editable is False
        assert editor2._refs["status"].text() == (
            ld._load_copy()["desktop"]["zonesLoadFail"] + "HTTP 0"
        )
    finally:
        editor2.close()
        page2.close()


def test_zones_editor_save_failure_keeps_edits_shows_raw_error(qt_app):
    """保存 400/503：显示服务器 error 原码、保留未保存编辑不关闭；可再试。"""
    config = _zone_config_payload()
    page, editor, posted = _make_zones_editor(
        qt_app, config, post_result=(400, {"error": "invalid_zones"})
    )
    try:
        editor.show()
        editor._toggle_cell(2)
        editor._save()
        assert editor.isVisible() is True  # 不关闭
        assert editor.result() != 1  # 非 Accepted
        assert editor.was_saved is False
        assert editor._zones[0]["cells"] == [1, 2, 5, 9]  # 编辑保留
        assert editor._refs["status"].text() == (
            ld._load_copy()["desktop"]["zonesSaveFail"] + "invalid_zones"
        )
        # 编辑保留：可再次保存（重试发第二次 POST）。
        editor._save()
        assert len(posted) == 2
    finally:
        editor.close()
        page.close()

    page2, editor2, _posted2 = _make_zones_editor(
        qt_app, config, post_result=(503, {"error": "db_unavailable"})
    )
    try:
        editor2.show()
        editor2._save()
        assert editor2.isVisible() is True
        assert editor2._refs["status"].text() == (
            ld._load_copy()["desktop"]["zonesSaveFail"] + "db_unavailable"
        )
        assert editor2.was_saved is False
    finally:
        editor2.close()
        page2.close()


def test_zones_editor_restart_required_hint_after_save(qt_app):
    """快照 runtime=restart_required：保存成功后对话框内提示重启生效并保持
    打开（复用 settings.restartRequired 词条）；revision None → 不带
    expected_revision。"""
    config = _zone_config_payload()
    config["runtime"] = "restart_required"
    config["revision"] = None
    page, editor, posted = _make_zones_editor(qt_app, config)
    try:
        editor.show()
        editor._toggle_cell(4)
        editor._save()
        assert editor.was_saved is True
        assert editor.isVisible() is True  # 保持打开由用户关闭
        assert editor.result() != 1
        assert editor._refs["status"].text() == (
            ld._load_copy()["settings"]["restartRequired"]
        )
        _, body = posted[-1]
        assert "expected_revision" not in body  # revision None → 不透传该键
    finally:
        editor.close()
        page.close()


def test_devices_detail_zones_edit_entry(qt_app):
    """详情对话框关注区域小节：只读列表保留 + 「编辑圈选」按钮；编辑器经
    _build_zones_editor 可构建并加载快照（exec 入口不在测试中阻塞）。"""
    copy_dict = ld._load_copy()
    row = {"id": "cam-a", "name": "门口", "named": True, "state": "online",
           "online": True, "today_events": 1}

    class _ZonesStubApi(_DevicesStubApi):
        """在既有设备页桩上补 zones_raw/save_zones（圈选编辑器数据面）。"""

        def __init__(self, rows):
            super().__init__(rows)
            self.saved = []

        def zones_raw(self, camera_id):
            return 200, _zone_config_payload()

        def save_zones(self, camera_id, zones, expected_revision=None):
            self.saved.append((camera_id, zones, expected_revision))
            return 200, {"ok": True}

        def frame_bytes(self, cam):
            return None

    api = _ZonesStubApi([row])
    page = ld.get_devices_page_class()(api, ld.States(copy_dict))
    page.reload_rows()
    try:
        dialog = page._build_detail_dialog(page.rows[0])
        from PySide6.QtWidgets import QLabel, QPushButton

        btns = [b for b in dialog.findChildren(QPushButton)
                if b.text() == copy_dict["desktop"]["zonesEdit"]]
        assert len(btns) == 1
        # 只读列表仍显示既有区域（名称 (格数)）。
        labels = [l.text() for l in dialog.findChildren(QLabel)]
        assert any("门口 (3)" in t for t in labels)
        dialog.close()

        editor = page._build_zones_editor("cam-a")
        try:
            assert editor._editable is True
            assert [z["id"] for z in editor._zones] == ["gate", "yard"]
            editor._save()
            assert len(api.saved) == 1
            cam, zones, rev = api.saved[0]
            assert cam == "cam-a" and rev == 7
            assert [z["id"] for z in zones] == ["gate", "yard"]
        finally:
            editor.close()
    finally:
        page.close()


def test_copy_desktop_zones_editor_keys_pinned():
    """desktop.zones* 六键钉值（纯新增）；复用键零改动；消费键在桌面源码出现。"""
    copy_dict = ld._load_copy()
    desktop = copy_dict["desktop"]
    assert desktop["zonesEdit"] == "编辑圈选"
    assert desktop["zonesAdd"] == "新增区域"
    assert desktop["zonesDelete"] == "删除区域"
    assert desktop["zonesEmpty"] == (
        "还没有关注区域，点「新增区域」后在左侧画面上圈选。"
    )
    assert desktop["zonesLoadFail"] == "关注区域读取失败："
    assert desktop["zonesSaveFail"] == "保存失败："
    # 复用键零改动。
    assert copy_dict["settings"]["restartRequired"] == "已保存，重启分析服务后生效。"
    assert copy_dict["devices"]["zoneCells"] == "{n} 格"
    assert copy_dict["devices"]["readFailed"] == "暂时读不到画面"
    # 渲染消费键在桌面源码中出现（被消费，非死键）。
    source_text = Path(ld.__file__).read_text(encoding="utf-8")
    for key in (
        "desktop.zonesEdit",
        "desktop.zonesAdd",
        "desktop.zonesDelete",
        "desktop.zonesEmpty",
        "desktop.zonesLoadFail",
        "desktop.zonesSaveFail",
        "settings.restartRequired",
    ):
        assert f'"{key}"' in source_text, key
    for method in ("def zones_raw", "def save_zones", "ZonesEditorDialog"):
        assert method in source_text, method


# ===== understanding 写路径（learning 块展开 + 误报标记）=====


def test_desktop_api_feedback_passthrough_body():
    """feedback 只携带非 None 字段、路径钉值；响应 tuple 原样返回。"""
    seen: list[tuple[str, str, bytes]] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        raise AssertionError("feedback 必须走 _post_json；GET 不应发生")

    class _CaptureApi(ld.DesktopApi):
        def _post_json(self, path, body):
            seen.append((path, json.dumps(body), b""))
            return 200, {"ok": True, "status": "recorded"}

    api = _CaptureApi(requester=_requester)
    status, data = api.feedback(
        "ev-1", misreport=True, request_id="desktop-misreport-ev-1-1"
    )
    assert status == 200 and data["status"] == "recorded"
    path, body, _ = seen[-1]
    assert path == "/api/v2/events/feedback"
    parsed = json.loads(body)
    assert parsed == {
        "event_id": "ev-1",
        "misreport": True,
        "request_id": "desktop-misreport-ev-1-1",
    }
    api.feedback("ev-2")
    assert json.loads(seen[-1][1]) == {"event_id": "ev-2"}


def _learning_requester(misreport_after_post=False, post_result=(200, {"ok": True, "status": "recorded"})):
    """learning 测试共用路由：列表 1 事件 + detail（POST 后 misreport 翻转）。"""
    state = {"misreport": False, "posts": []}

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        if path == "/api/ui/cameras":
            return 200, json.dumps([]).encode("utf-8")
        if path == "/api/ui/events" or path.startswith("/api/ui/events?"):
            return 200, json.dumps({"items": [
                {"event_id": "ev-9", "t_start": "2026-12-12T01:00:00",
                 "camera_name": "门口", "text": "t"}], "next_cursor": None,
            }).encode("utf-8")
        if path.startswith("/api/ui/events/ev-9"):
            detail = {
                "event_id": "ev-9",
                "learning": {
                    "quiet": True,
                    "label": "误报学习完成",
                    "display_name": "门口误报",
                    "misreport": state["misreport"],
                },
            }
            return 200, json.dumps(detail).encode("utf-8")
        if path == "/api/v2/events/feedback":
            state["posts"].append(json.loads("{}"))
            if misreport_after_post:
                state["misreport"] = True
            return post_result
        return 404, b""

    # posts 内容由 _CaptureApi 侧记录（requester 只见 GET）
    return _requester, state


def test_learning_block_renders_fields_and_idempotent_button(qt_app):
    """learning 块真实展开：四字段如实、按钮态幂等；块缺席不造块。"""
    from PySide6.QtWidgets import QLabel, QPushButton

    copy_dict = ld._load_copy()
    EventsPage = ld.get_events_page_class()
    requester, _state = _learning_requester()
    api = ld.DesktopApi(requester=requester)
    page = EventsPage(api=api, copy=copy_dict)
    try:
        page._render_detail(
            {
                "event_id": "ev-9",
                "learning": {
                    "quiet": True,
                    "label": "误报学习完成",
                    "display_name": "门口误报",
                    "misreport": False,
                },
            },
            event_id="ev-9",
        )
        title = page.findChild(QLabel, "DetailBlock_learning")
        assert title is not None and title.text() == copy_dict["desktop"]["learnTitle"]
        fields = page.findChild(QLabel, "DetailBlock_learning_fields")
        assert fields is not None
        assert "安静" in fields.text()
        assert "误报学习完成" in fields.text()
        assert "门口误报" in fields.text()
        btn = page.findChild(QPushButton, "MisreportBtn")
        assert btn is not None and btn.isEnabled()
        assert btn.text() == copy_dict["desktop"]["misreportMark"]

        # misreport=true → 按钮禁用转「已标记误报」（诚实幂等）
        page2 = EventsPage(api=api, copy=copy_dict)
        page2.setParent(page)
        page2._render_detail(
            {"event_id": "ev-9",
             "learning": {"misreport": True}},
            event_id="ev-9",
        )
        btn2 = page2.findChild(QPushButton, "MisreportBtn")
        assert btn2 is not None and btn2.isEnabled() is False
        assert btn2.text() == copy_dict["desktop"]["misreportMarked"]

        # learning 缺席（新事件）→ 块仍在（标题+按钮=写入口）但无字段行
        # 不造数据（设计修正：首次误报标记必须有入口）
        page3 = EventsPage(api=api, copy=copy_dict)
        page3.setParent(page)
        page3._render_detail({"event_id": "ev-9"}, event_id="ev-9")
        title3 = page3.findChild(QLabel, "DetailBlock_learning")
        assert title3 is not None
        assert page3.findChild(QLabel, "DetailBlock_learning_fields") is None
        btn3 = page3.findChild(QPushButton, "MisreportBtn")
        assert btn3 is not None and btn3.isEnabled()
        assert btn3.text() == copy_dict["desktop"]["misreportMark"]
    finally:
        page.close()


def test_misreport_click_posts_and_refreshes_detail(qt_app):
    """真实左键点击标记误报 → POST body 钉值 → 成功后重拉详情按钮转已标记。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QPushButton

    posts: list[dict] = []
    state = {"misreport": False}

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        if path == "/api/ui/cameras":
            return 200, json.dumps([]).encode("utf-8")
        if path == "/api/ui/events" or path.startswith("/api/ui/events?"):
            return 200, json.dumps({"items": [
                {"event_id": "ev-9", "t_start": "2026-12-12T01:00:00",
                 "camera_name": "门口", "text": "t"}], "next_cursor": None,
            }).encode("utf-8")
        if path.startswith("/api/ui/events/ev-9"):
            return 200, json.dumps({
                "event_id": "ev-9",
                "learning": {"misreport": state["misreport"]},
            }).encode("utf-8")
        if path == "/api/v2/events/feedback":
            return 404, b""  # 由 _CaptureApi 接管 POST，不会到这里
        return 404, b""

    class _CaptureApi(ld.DesktopApi):
        def _post_json(self, path, body):
            posts.append({"path": path, **body})
            state["misreport"] = True  # 成功后详情翻转
            return 200, {"ok": True, "status": "recorded"}

    copy_dict = ld._load_copy()
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=_CaptureApi(requester=_requester), copy=copy_dict)
    try:
        page.populate_cameras()
        page.load_events()
        page.event_list.setCurrentRow(0)
        btn = page.findChild(QPushButton, "MisreportBtn")
        assert btn is not None and btn.isEnabled()
        QTest.mouseClick(btn, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        deadline = time.time() + 5
        while time.time() < deadline:
            QApplication.processEvents()
            btn = page.findChild(QPushButton, "MisreportBtn")
            if btn is not None and not btn.isEnabled():
                break
            time.sleep(0.02)
        assert len(posts) == 1
        assert posts[0]["path"] == "/api/v2/events/feedback"
        assert posts[0]["event_id"] == "ev-9"
        assert posts[0]["misreport"] is True
        assert str(posts[0]["request_id"]).startswith("desktop-misreport-ev-9-")
        # 详情已重拉：learning.misreport=True → 按钮禁用转已标记
        btn = page.findChild(QPushButton, "MisreportBtn")
        assert btn is not None and btn.isEnabled() is False
        assert btn.text() == copy_dict["desktop"]["misreportMarked"]
    finally:
        page.close()


def test_misreport_failure_shows_raw_code_and_reenables(qt_app):
    """409/网络失败：行内「标记失败：<原码>」、按钮恢复可用、不造成功。

    POST 走独立 _poster 注入点（_requester 只覆盖 GET）。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLabel, QPushButton

    copy_dict = ld._load_copy()
    EventsPage = ld.get_events_page_class()

    def _poster(path, body, payload):
        assert path == "/api/v2/events/feedback"
        assert payload["misreport"] is True
        return 409, json.dumps({"error": "request_id_conflict"}).encode(
            "utf-8"
        )

    page = EventsPage(
        api=ld.DesktopApi(requester=_learning_requester()[0], poster=_poster),
        copy=copy_dict,
    )
    try:
        page.show()
        page._render_detail(
            {"event_id": "ev-9",
             "learning": {"misreport": False}},
            event_id="ev-9",
        )
        btn = page.findChild(QPushButton, "MisreportBtn")
        assert btn is not None
        QTest.mouseClick(btn, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        deadline = time.time() + 5
        status_label = None
        while time.time() < deadline:
            QApplication.processEvents()
            status_label = page.findChild(QLabel, "MisreportStatus")
            if status_label is not None and status_label.isVisible():
                break
            time.sleep(0.02)
        assert status_label is not None and status_label.isVisible()
        assert status_label.text() == (
            copy_dict["desktop"]["misreportFail"] + "request_id_conflict"
        )
        btn = page.findChild(QPushButton, "MisreportBtn")
        assert btn is not None and btn.isEnabled() is True
    finally:
        page.close()


def test_desktop_learn_copy_keys_pinned():
    """desktop learning/误报五键钉值（纯新增）。"""
    c = ld._load_copy()
    assert c["desktop"]["learnTitle"] == "学习与误报"
    assert c["desktop"]["learnQuiet"] == "安静"
    assert c["desktop"]["misreportMark"] == "标记为误报"
    assert c["desktop"]["misreportMarked"] == "已标记误报"
    assert c["desktop"]["misreportFail"] == "标记失败："


# ------------------------------------------------------------------ 设置高级子页（首刀）


class _AdvancedStubApi:
    """高级页测试桩：health/models/capabilities 注入返回值并计数调用。

    返回值设为 Exception 实例时抛出（验证渲染层容错）。
    """

    def __init__(self, health=None, models=None, capabilities=None):
        self.health_result = health if health is not None else (
            200, {"cameras": [], "count": 0, "recording": []})
        self.models_result = models if models is not None else (
            200, {"schema": "scam.models/v1", "models": []})
        self.capabilities_result = capabilities if capabilities is not None else (
            200, {"schema": "scam.capabilities/v1", "items": []})
        self.calls = {"health": 0, "models": 0, "capabilities": 0}

    def health(self):
        self.calls["health"] += 1
        if isinstance(self.health_result, Exception):
            raise self.health_result
        return self.health_result

    def models(self):
        self.calls["models"] += 1
        if isinstance(self.models_result, Exception):
            raise self.models_result
        return self.models_result

    def capabilities(self):
        self.calls["capabilities"] += 1
        if isinstance(self.capabilities_result, Exception):
            raise self.capabilities_result
        return self.capabilities_result


def test_copy_desktop_advanced_back_key_pinned():
    """desktop.advancedBack 新键钉值（纯新增；「‹」方向符号由界面拼接不入词表）。"""
    c = ld._load_copy()
    assert c["desktop"]["advancedBack"] == "返回设置"
    # 入口按钮复用既有 settings.navAdvanced（web 布局合同键，钉值不动）
    assert c["settings"]["navAdvanced"] == "高级"


def test_desktop_api_advanced_health_models_capabilities_paths_and_failures():
    """DesktopApi.health/models/capabilities：GET 路径钉值 + 失败分支原样透传。"""
    seen: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        seen.append(path)
        if path == "/api/health":
            return 200, json.dumps(
                {"cameras": [], "count": 1, "recording": []}
            ).encode("utf-8")
        if path == "/api/models":
            return 503, json.dumps(
                {"schema": "scam.models/v1", "models": [],
                 "error": "models_unavailable"}
            ).encode("utf-8")
        if path == "/api/capabilities":
            return 200, json.dumps(
                {"schema": "scam.capabilities/v1", "items": [],
                 "summary": {"available": 0, "requires": 0, "unavailable": 0}}
            ).encode("utf-8")
        return 404, b""

    api = ld.DesktopApi(requester=_requester)
    status, data = api.health()
    assert status == 200 and isinstance(data, dict) and data["count"] == 1
    assert seen[-1] == "/api/health"
    status, data = api.models()
    assert status == 503
    assert data["error"] == "models_unavailable"  # 503 原码原样透出，不吞
    assert seen[-1] == "/api/models"
    status, data = api.capabilities()
    assert status == 200 and data["schema"] == "scam.capabilities/v1"
    assert seen[-1] == "/api/capabilities"

    # 网络异常 → (0, None)，不造数据
    def _boom(method: str, path: str) -> tuple[int, bytes]:
        raise OSError("connection refused")

    api2 = ld.DesktopApi(requester=_boom)
    assert api2.health() == (0, None)
    assert api2.models() == (0, None)
    assert api2.capabilities() == (0, None)

    # 坏 JSON → (status, None)
    def _bad_json(method: str, path: str) -> tuple[int, bytes]:
        return 200, b"not-json{"

    api3 = ld.DesktopApi(requester=_bad_json)
    assert api3.health() == (200, None)
    assert api3.models() == (200, None)
    assert api3.capabilities() == (200, None)


def test_settings_advanced_entry_and_stack_switch(qt_app):
    """设置页「高级 ›」入口在场；点击切栈 index 6，返回按钮切回 index 5。

    settings 导航保持高亮（子页语义）；导航栏仍 5 项无高级（既有钉值不回归）。
    """
    from PySide6.QtWidgets import QPushButton

    copy_dict = ld._load_copy()
    MainWindow = ld.get_main_window_class()
    win = MainWindow(auto_refresh=False)
    try:
        assert win.content_stack.count() == 7
        btn = win.settings_page.findChild(QPushButton, "SettingsAdvancedBtn")
        assert btn is not None
        assert btn.text() == copy_dict["settings"]["navAdvanced"] + " ›"
        # 独立 SettingsPage 实例同样在场（objectName 钉值不依赖 MainWindow）
        SettingsPage = ld.get_settings_page_class()
        page = SettingsPage(_AdvancedStubApi(), ld.States(copy_dict))
        try:
            standalone_btn = page.findChild(QPushButton, "SettingsAdvancedBtn")
            assert standalone_btn is not None
            assert standalone_btn.text() == (
                copy_dict["settings"]["navAdvanced"] + " ›"
            )
        finally:
            page.close()

        win.nav_buttons["settings"].click()
        assert win.content_stack.currentIndex() == 5
        win.settings_page.advanced_btn.click()
        assert win.content_stack.currentIndex() == 6
        assert win.content_stack.currentWidget() is win.advanced_page
        # settings 导航保持高亮（子页语义），其余导航不高亮
        assert win.nav_buttons["settings"].property("active") == "true"
        for key in ("home", "events", "playback", "devices"):
            assert win.nav_buttons[key].property("active") == "false"
        # 高级页左上「‹ 返回设置」→ 切回 index 5
        back = win.advanced_page.findChild(QPushButton, "AdvancedBackBtn")
        assert back is not None
        assert back.text() == "‹ " + copy_dict["desktop"]["advancedBack"]
        back.click()
        assert win.content_stack.currentIndex() == 5
        assert win.content_stack.currentWidget() is win.settings_page
        # 导航栏仍 5 项、标签不含「高级」（既有钉值不回归）
        assert len(win.nav_buttons) == 5
        assert all(
            copy_dict["settings"]["navAdvanced"] != label
            for label in (b.text() for b in win.nav_buttons.values())
        )
    finally:
        win.close()


def test_advanced_page_sections_normal_render_and_refresh(qt_app):
    """高级页四节正常态渲染（实测形状注入）+ 刷新按钮重拉四节。"""
    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    not_measured = copy_dict["common"]["notMeasured"]
    api = _AdvancedStubApi(
        health=(
            200,
            {
                "cameras": [{"id": "front", "ratio": 0.9}],
                "count": 2,
                "recording": [{"camera": "front", "recording": True}],
                "runtime": {"understanding": {"queued": 3}},
            },
        ),
        models=(
            200,
            {
                "schema": "scam.models/v1",
                "root": "models",
                "models": [
                    {"name": "rtmdet-n-person", "installed": True},
                    {"name": "internvl-1b", "installed": False},
                    {"kind": "vlm"},  # 缺 name/installed：不造名称不造状态
                ],
            },
        ),
        capabilities=(
            200,
            {
                "schema": "scam.capabilities/v1",
                "items": [
                    {"id": "camera", "title": "接入摄像头",
                     "status": "available", "reason": "已配置 2 路"},
                    {"id": "search", "title": "按描述检索事件",
                     "status": "unavailable", "reason": "未接线事件库",
                     "how": "指定事件库路径"},
                    {"id": "weird", "status": "odd_state"},  # 未识别状态码直显
                    {"id": "nost"},  # status 缺失：未测
                ],
                "summary": {"available": 1, "requires": 2},  # unavailable 缺失
            },
        ),
    )
    page = AdvancedPage(api, ld.States(copy_dict))
    try:
        page.open_page()
        # 运行状态：客户端 uptime + health 要点
        status_text = page._section_bodies["status"].text()
        assert copy_dict["advanced"]["kpiUptime"] in status_text
        assert "2 台摄像头" in status_text
        assert "分析队列 3" in status_text
        assert "recording: 1" in status_text
        # 处理流程：四阶段 + 逐项未测（4 项）
        pipeline_text = page._section_bodies["pipeline"].text()
        for key in ("stageL1Name", "stageL2Name", "stageL3Name", "stageL4Name"):
            assert copy_dict["advanced"][key] in pipeline_text
        assert pipeline_text.count(not_measured) == 4
        # 模型：逐行名称+状态；缺键行如实占位
        models_text = page._section_bodies["models"].text()
        assert "rtmdet-n-person · 可用" in models_text
        assert "internvl-1b · 不可用" in models_text
        assert "— · 未测" in models_text
        # 能力清单：summary 计数（缺失项 dash）+ items 状态映射/原码/缺键
        caps_text = page._section_bodies["capabilities"].text()
        assert "可用 1" in caps_text
        assert "需配置 2" in caps_text
        assert "不可用 —" in caps_text
        assert "接入摄像头 · 可用 · 已配置 2 路" in caps_text
        assert "按描述检索事件 · 不可用 · 未接线事件库 · 指定事件库路径" in caps_text
        assert "odd_state" in caps_text
        assert "— · 未测" in caps_text
        # 刷新按钮重拉七节（二刀+三节）：health 被 运行状态+任务记录 各拉
        # 一次（节间独立容错设计），models/capabilities 各一次
        before = dict(api.calls)
        page.refresh_btn.click()
        assert api.calls["health"] == before["health"] + 2
        assert api.calls["models"] == before["models"] + 1
        assert api.calls["capabilities"] == before["capabilities"] + 1
        assert copy_dict["common"]["refresh"] == "刷新"
    finally:
        page.close()


def test_advanced_page_sections_failure_states(qt_app):
    """失败态：health 503 状态码、models 503 原码、capabilities 断网 (0, None)。

    各节独立显示，一节失败不影响其余节（处理流程无端点，恒可渲染）。
    """
    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    not_measured = copy_dict["common"]["notMeasured"]
    api = _AdvancedStubApi(
        health=(503, None),
        models=(
            503,
            {
                "schema": "scam.models/v1",
                "models": [],
                "error": "models_unavailable",
            },
        ),
        capabilities=(0, None),
    )
    page = AdvancedPage(api, ld.States(copy_dict))
    try:
        page.open_page()
        status_text = page._section_bodies["status"].text()
        assert "HTTP 503" in status_text
        assert not_measured in status_text  # health 值位缺数据如实未测
        assert page._section_bodies["models"].text() == "models_unavailable"
        assert page._section_bodies["capabilities"].text() == "HTTP 0"
        # 处理流程不受其它节失败影响
        assert copy_dict["advanced"]["stageL1Name"] in (
            page._section_bodies["pipeline"].text()
        )
        # 刷新后失败态依旧如实（不缓存旧成功数据）
        page.refresh_btn.click()
        assert "HTTP 503" in page._section_bodies["status"].text()
        assert page._section_bodies["models"].text() == "models_unavailable"
    finally:
        page.close()


def test_advanced_page_sections_missing_keys_honest(qt_app):
    """缺键态：health 缺 count/queued/recording、models 缺 models、caps 缺两块。"""
    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    not_measured = copy_dict["common"]["notMeasured"]
    api = _AdvancedStubApi(
        health=(200, {"cameras": []}),  # count/queued/recording 全缺
        models=(200, {"schema": "scam.models/v1"}),  # models 键缺失
        capabilities=(200, {"schema": "scam.capabilities/v1"}),  # 双块缺失
    )
    page = AdvancedPage(api, ld.States(copy_dict))
    try:
        page.open_page()
        status_text = page._section_bodies["status"].text()
        # uptime 行之外，三个 health 要点全部如实未测
        assert status_text.count(not_measured) == 3
        assert copy_dict["advanced"]["kpiQueue"] in status_text
        # models 键缺失 → 如实空态，不造行
        assert page._section_bodies["models"].text() == (
            copy_dict["advanced"]["modelsEmpty"]
        )
        # summary/items 双缺 → 如实空态
        assert page._section_bodies["capabilities"].text() == (
            copy_dict["common"]["noData"]
        )
    finally:
        page.close()


def test_advanced_page_section_failure_isolation(qt_app):
    """节间隔离：models 端点异常（0, None）时其余三节照常渲染。"""
    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    api = _AdvancedStubApi(
        models=(0, None),
        capabilities=(
            200,
            {
                "schema": "scam.capabilities/v1",
                "items": [
                    {"id": "camera", "title": "接入摄像头",
                     "status": "available"}
                ],
                "summary": {"available": 1, "requires": 0, "unavailable": 0},
            },
        ),
    )
    page = AdvancedPage(api, ld.States(copy_dict))
    try:
        page.open_page()
        assert page._section_bodies["models"].text() == "HTTP 0"
        assert "接入摄像头 · 可用" in page._section_bodies["capabilities"].text()
        assert copy_dict["advanced"]["kpiUptime"] in (
            page._section_bodies["status"].text()
        )
        assert copy_dict["advanced"]["stageL2Name"] in (
            page._section_bodies["pipeline"].text()
        )
    finally:
        page.close()


def test_rename_save_posts_display_name_and_refreshes(qt_app):
    """改名行：真实点击保存 → POST body 钉值 → 成功后详情重拉显示新名称。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication,
        QLabel,
        QLineEdit,
        QPushButton,
    )

    posts: list[dict] = []
    state = {"display_name": None}

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        if path == "/api/ui/cameras":
            return 200, json.dumps([]).encode("utf-8")
        if path == "/api/ui/events" or path.startswith("/api/ui/events?"):
            return 200, json.dumps({"items": [
                {"event_id": "ev-9", "t_start": "2026-12-12T01:00:00",
                 "camera_name": "门口", "text": "t"}], "next_cursor": None,
            }).encode("utf-8")
        if path.startswith("/api/ui/events/ev-9"):
            return 200, json.dumps({
                "event_id": "ev-9",
                "learning": {"display_name": state["display_name"]},
            }).encode("utf-8")
        return 404, b""

    class _CaptureApi(ld.DesktopApi):
        def _post_json(self, path, body):
            posts.append({"path": path, **body})
            state["display_name"] = "门口误报一"
            return 200, {"ok": True, "status": "recorded"}

    copy_dict = ld._load_copy()
    EventsPage = ld.get_events_page_class()
    page = EventsPage(api=_CaptureApi(requester=_requester), copy=copy_dict)
    try:
        page.show()
        page.populate_cameras()
        page.load_events()
        page.event_list.setCurrentRow(0)
        box = page.findChild(QLineEdit, "RenameInput")
        btn = page.findChild(QPushButton, "RenameSaveBtn")
        assert box is not None and btn is not None
        assert box.text() == ""
        # CJK 文本用 setText 注入（QTest.keyClicks 非ASCII键在 offscreen
        # 触发堆损坏 Abort；键盘文本输入本属合成输入限制族，点击仍走真实路径）
        box.setText("门口误报一")
        QApplication.processEvents()
        QTest.mouseClick(btn, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        deadline = time.time() + 5
        while time.time() < deadline:
            QApplication.processEvents()
            box = page.findChild(QLineEdit, "RenameInput")
            if box is not None and box.text() == "门口误报一":
                fields = page.findChild(QLabel, "DetailBlock_learning_fields")
                if fields is not None and "门口误报一" in fields.text():
                    break
            time.sleep(0.02)
        assert len(posts) == 1
        assert posts[0]["path"] == "/api/v2/events/feedback"
        assert posts[0]["event_id"] == "ev-9"
        assert posts[0]["display_name"] == "门口误报一"
        assert str(posts[0]["request_id"]).startswith("desktop-rename-ev-9-")
        fields = page.findChild(QLabel, "DetailBlock_learning_fields")
        assert fields is not None and "门口误报一" in fields.text()

        # 空文本保存不动作（web 同语义）
        box = page.findChild(QLineEdit, "RenameInput")
        box.clear()
        QTest.mouseClick(page.findChild(QPushButton, "RenameSaveBtn"),
                         Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert len(posts) == 1
    finally:
        page.close()


def test_rename_failure_shows_raw_code(qt_app):
    """改名失败：状态行「改名失败：<原码>」、保存按钮恢复。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QPushButton

    copy_dict = ld._load_copy()
    EventsPage = ld.get_events_page_class()

    def _poster(path, body, payload):
        assert payload["display_name"] == "新名称"
        return 503, json.dumps({"error": "feedback_unavailable"}).encode(
            "utf-8"
        )

    page = EventsPage(
        api=ld.DesktopApi(requester=_learning_requester()[0], poster=_poster),
        copy=copy_dict,
    )
    try:
        page.show()
        page._render_detail(
            {"event_id": "ev-9", "learning": {}}, event_id="ev-9"
        )
        box = page.findChild(QLineEdit, "RenameInput")
        box.setText("新名称")
        QApplication.processEvents()
        QTest.mouseClick(page.findChild(QPushButton, "RenameSaveBtn"),
                         Qt.MouseButton.LeftButton)
        deadline = time.time() + 5
        status_label = None
        while time.time() < deadline:
            QApplication.processEvents()
            status_label = page.findChild(QLabel, "MisreportStatus")
            if status_label is not None and status_label.isVisible():
                break
            time.sleep(0.02)
        assert status_label is not None and status_label.isVisible()
        assert status_label.text() == (
            copy_dict["desktop"]["renameFail"] + "feedback_unavailable"
        )
        assert page.findChild(QPushButton, "RenameSaveBtn").isEnabled()
    finally:
        page.close()


def test_desktop_rename_fail_copy_pinned():
    """desktop.renameFail 钉值（纯新增一键）。"""
    assert ld._load_copy()["desktop"]["renameFail"] == "改名失败："


# ===== 高级页二刀：任务记录/操作记录/旧版数据 =====


def test_desktop_api_audit_and_legacy_paths():
    """audit limit 夹取与路径钉值；三 legacy GET 路径钉值。"""
    seen: list[str] = []

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        seen.append(path)
        if path.startswith("/api/audit"):
            return 200, json.dumps({"entries": []}).encode("utf-8")
        if path == "/api/review":
            return 200, json.dumps({"segments": []}).encode("utf-8")
        if path == "/api/patterns":
            return 200, json.dumps({"patterns": [{"a": 1}, {"b": 2}]}).encode(
                "utf-8"
            )
        if path == "/api/events":
            return 200, json.dumps({"events": [{"x": 1}]}).encode("utf-8")
        return 404, b""

    api = ld.DesktopApi(requester=_requester)
    api.audit(limit=50)
    assert seen[-1] == "/api/audit?limit=50"
    api.audit(limit=999)
    assert seen[-1] == "/api/audit?limit=500"
    assert api.legacy_review()[0] == 200
    assert seen[-1] == "/api/review"
    assert api.legacy_patterns()[0] == 200
    assert seen[-1] == "/api/patterns"
    assert api.legacy_events()[0] == 200
    assert seen[-1] == "/api/events"


def _make_advanced_page(qt_app, routes):
    """高级页测试共用构造（注入路由 + offscreen show）。"""
    from PySide6.QtWidgets import QLabel

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        assert method == "GET"
        payload = routes.get(path)
        if payload is None:
            return 404, b""
        if isinstance(payload, bytes):
            return 200, payload
        return 200, json.dumps(payload).encode("utf-8")

    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    page = AdvancedPage(api=ld.DesktopApi(requester=_requester),
                        states=ld.States(copy_dict))
    page.show()
    return page, QLabel


def test_advanced_tasks_audit_legacy_render(qt_app):
    """三节渲染：任务行键在才有/audit 行与空态/legacy 计数与失败原码。"""
    page, QLabel = _make_advanced_page(
        qt_app,
        {
            "/api/health": {
                "cameras": [], "count": 1,
                "runtime": {
                    "understanding": {"queued": 2, "running": True,
                                      "failed": 1},
                    "maintenance": {"runs": 3, "segments_removed": 4,
                                    "events_removed": 5},
                },
            },
            "/api/audit?limit=50": {"entries": [
                {"result": "ok", "action": "login", "t_audit": 1797000000},
                {"result": "denied", "action": "read_models",
                 "t_audit": 1797000100},
            ]},
            "/api/review": {"segments": []},
            "/api/patterns": {"patterns": [{"a": 1}, {"b": 2}]},
            "/api/events": {"events": [{"x": 1}]},
        },
    )
    try:
        page.refresh_all()
        page._render_tasks()
        page._render_audit()
        page._render_legacy()
        tasks = page._section_bodies["tasks"].text()
        assert "2 等待" in tasks and "3 次" in tasks
        audit = page._section_bodies["audit"].text()
        assert "ok · login" in audit and "denied · read_models" in audit
        legacy = page._section_bodies["legacy"].text()
        assert "旧版模式库 · 2" in legacy
        assert "旧版规则告警 · 1" in legacy
    finally:
        page.close()


def test_advanced_tasks_audit_legacy_empty_and_failure(qt_app):
    """空态与失败态：键全缺→tasksEmpty；audit 空→auditEmpty；legacy 失败→原码。"""
    page, QLabel = _make_advanced_page(
        qt_app,
        {
            "/api/health": {"cameras": [], "count": 0},
            "/api/audit?limit=50": {"entries": []},
            "/api/review": {"error": "legacy_unavailable"},
            "/api/patterns": {"patterns": []},
            "/api/events": {"events": []},
        },
    )
    try:
        page.refresh_all()
        page._render_tasks()
        page._render_audit()
        page._render_legacy()
        copy_dict = ld._load_copy()
        assert page._section_bodies["tasks"].text() == (
            copy_dict["advanced"]["tasksEmpty"]
        )
        assert page._section_bodies["audit"].text() == (
            copy_dict["advanced"]["auditEmpty"]
        )
        legacy = page._section_bodies["legacy"].text()
        assert "legacy_unavailable" in legacy
        assert "旧版模式库 · 0" in legacy
        assert "旧版规则告警 · 0" in legacy
    finally:
        page.close()


# ===== 高级页调试信息节（跨页事件上下文）=====


def test_advanced_debug_section_states(qt_app):
    """调试节：无事件 debugEmpty；有事件原始载荷 JSON 展开（不筛减）。"""
    routes = {
        "/api/health": {"cameras": [], "count": 0},
        "/api/ui/cameras": [],
        "/api/ui/events/ev-9": {
            "event_id": "ev-9",
            "analysis": {"text": "门口有人"},
            "learning": {"misreport": True},
            "segment_questions": [{"segment_index": 0}],
        },
    }

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        payload = routes.get(path)
        if payload is None:
            return 404, b""
        return 200, json.dumps(payload).encode("utf-8")

    copy_dict = ld._load_copy()
    AdvancedPage = ld.get_advanced_page_class()
    page = AdvancedPage(api=ld.DesktopApi(requester=_requester),
                        states=ld.States(copy_dict))
    try:
        page.show()
        page.refresh_all()
        assert page._section_bodies["debug"].text() == (
            copy_dict["advanced"]["debugEmpty"]
        )
        page.open_page_for_debug("ev-9")
        text = page._section_bodies["debug"].text()
        assert copy_dict["advanced"]["debugEventLabel"] in text
        assert "ev-9" in text  # 事件编号行
        assert '"analysis"' in text
        assert "门口有人" in text
        assert '"misreport": true' in text
        assert '"segment_index": 0' in text
    finally:
        page.close()


def test_debug_in_advanced_button_switches_stack_and_focuses(qt_app):
    """事件详情「› 调试信息」点击 → 切高级子页 + 调试节定位该事件。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    routes = {
        "/api/ui/cameras": [],
        "/api/ui/events": {"items": [
            {"event_id": "ev-9", "t_start": "2026-12-12T01:00:00",
             "camera_name": "门口", "text": "t"}], "next_cursor": None},
        "/api/ui/events/ev-9": {"event_id": "ev-9",
                                "analysis": {"text": "x"}},
        "/api/health": {"cameras": [], "count": 0},
    }

    def _requester(method: str, path: str) -> tuple[int, bytes]:
        payload = routes.get(path)
        if payload is None:
            if path.startswith("/api/ui/events/"):
                return 404, b""
            return 404, b""
        return 200, json.dumps(payload).encode("utf-8")

    MainWindow = ld.get_main_window_class()
    win = MainWindow(api=ld.DesktopApi(requester=_requester),
                     copy_dict=ld._load_copy(), auto_refresh=False)
    try:
        win.show()
        win._switch_nav("events")
        # auto_refresh=False 不触发 _switch_nav 首载分支，显式首载
        win.events_page.populate_cameras()
        win.events_page.load_events()
        win.events_page.event_list.setCurrentRow(0)
        btn = win.events_page.findChild(QPushButton, "DebugInAdvancedBtn")
        assert btn is not None and btn.isVisible()
        QTest.mouseClick(btn, Qt.MouseButton.LeftButton)
        assert win.content_stack.currentIndex() == 6
        assert win._active_nav == "settings"
        debug_text = win.advanced_page._section_bodies["debug"].text()
        assert "ev-9" in debug_text
        # settings 导航保持高亮（子页语义）
        assert (win.nav_buttons["settings"].property("active") == "true")
        # 返回设置
        win.advanced_page._go_back()
        assert win.content_stack.currentIndex() == 5
    finally:
        win.close()


# ---- 相机热加载第二片：设备页五行状态呈现 + 向导完成步择词 --------------

def _device_card_label_texts(page):
    """每张设备卡的 QLabel 文本列表（按网格顺序），供状态行钉值断言。"""
    from PySide6.QtWidgets import QLabel
    out = []
    for i in range(page.grid.count()):
        card = page.grid.itemAt(i).widget()
        out.append([lbl.text() for lbl in card.findChildren(QLabel)])
    return out


def test_devices_page_runtime_status_five_lines(qt_app):
    """热加载第二片：卡片状态行按 runtime_status 五态呈现（钉值）——
    queued 热加载中… / applying 正在接入… / active 已接入 /
    failed 接入失败：<原码> / restart_required 复用 settings.restartRequired。
    runtime_status 缺席的行保持既有 metaText 文案零改动。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    restart_word = copy_dict["settings"]["restartRequired"]
    rows = [
        {"id": "cam-q", "name": "排队机", "named": True, "state": "offline",
         "online": False, "runtime_status": "queued"},
        {"id": "cam-a", "name": "接入机", "named": True, "state": "offline",
         "online": False, "runtime_status": "applying"},
        {"id": "cam-d", "name": "已装", "named": True, "state": "offline",
         "online": False, "runtime_status": "active"},
        {"id": "cam-f", "name": "坏源", "named": True, "state": "offline",
         "online": False, "runtime_status": "failed",
         "runtime_error": "adapter_failed"},
        {"id": "cam-r", "name": "旧机", "named": True, "state": "offline",
         "online": False, "runtime_status": "restart_required"},
        # 缺席 runtime_status：既有 metaText（offline 卡片文案）零改动
        {"id": "cam-x", "name": "老行", "named": True, "state": "offline",
         "online": False},
    ]
    page = DevicesPage(_DevicesStubApi(rows), ld.States(copy_dict))
    try:
        page.reload_rows()
        assert page.grid.count() == 6
        cards = _device_card_label_texts(page)
        assert copy_dict["desktop"]["cameraHotQueued"] in cards[0]
        assert copy_dict["desktop"]["cameraHotApplying"] in cards[1]
        assert copy_dict["desktop"]["cameraHotActive"] in cards[2]
        assert (copy_dict["desktop"]["cameraHotFailed"] + "：adapter_failed") \
            in cards[3]
        assert restart_word in cards[4]
        # 缺席行：不走热加载词，也不误用其它行文案
        assert copy_dict["desktop"]["cameraHotActive"] not in cards[5]
        assert restart_word not in cards[5]
        assert copy_dict["devices"]["cardMetaOffline"] in cards[5]

        # failed 无原码：只显示「接入失败」，不造码
        page.rows = [dict(rows[3], runtime_error=None)]
        page.repaint_cards()
        assert copy_dict["desktop"]["cameraHotFailed"] in \
            _device_card_label_texts(page)[0]
    finally:
        page.close()


def test_devices_add_wizard_done_wording_by_hot_reload(qt_app):
    """热加载第二片：向导完成步提示按 create 响应 hot_reload 择词——
    queued → 热加载中提示；restart_required / 缺席 → 既有重启生效词条。"""
    copy_dict = ld._load_copy()
    DevicesPage = ld.get_devices_page_class()
    restart_word = copy_dict["settings"]["restartRequired"]

    class _RespApi(_DevicesStubApi):
        def __init__(self, resp):
            super().__init__([])
            self.resp = resp

        def create_camera(self, payload):
            self.posts.append(("create", payload))
            return self.resp

    scenarios = [
        ((200, {"ok": True, "camera": {"id": "门口"},
                "hot_reload": "queued"}), copy_dict["desktop"]["cameraHotQueued"]),
        ((200, {"ok": True, "camera": {"id": "门口"},
                "hot_reload": "restart_required"}), restart_word),
        ((200, {"ok": True, "camera": {"id": "门口"}}), restart_word),
    ]
    for resp, expected in scenarios:
        page = DevicesPage(_RespApi(resp), ld.States(copy_dict))
        try:
            wizard = page._build_add_wizard()
            refs = wizard._wizard_refs
            assert refs["done_label"].text() == restart_word  # 初值既有词条
            refs["address_input"].setText("rtsp://example/stream")
            refs["advance"]()  # 步 1→2（连接测试成功）
            refs["advance"]()  # 步 2→3
            refs["name_input"].setText("门口")
            refs["advance"]()  # 步 3→4：create + 完成步择词
            assert refs["done_label"].text() == expected
        finally:
            page.close()
