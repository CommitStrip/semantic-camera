# -*- coding: utf-8 -*-
"""新界面的服务端合同：静态路由、就绪、摘要、事件投影、Range、SSE、术语。

这些测试直接驱动 ``WorkbenchHandler``（进程内，零网络），断言的是**前端
实际会读的字段**——不是另造一套形状：

- 首页：``/api/summary/today`` 的 ``by_hour[24]`` 与 ``by_category``；
- 事件页：``/api/ui/events`` 的游标分页与卡片字段（``text`` / ``thumb_url``
  / ``recordings``），``/api/ui/events/<id>`` 的 ``analysis`` / ``keyframes``
  / ``recordings``（前端不拼路径）；
- 回放：录像端点支持单段 Range（可拖动），无录像时不会假装有；
- 连接：``/api/ready`` 与 SSE 的递增序号 + ``Last-Event-ID`` 补发；
- 静态资源：禁缓存、正确 MIME、目录穿越被拒；
- 术语：界面文案里不得出现内部代号（高级页除外）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.request
from types import SimpleNamespace

import pytest

from scam import ui_assets
from scam.convergence_bus import ConvergenceBus
from scam.event_store import EventStore
from scam.server import WorkbenchHandler, WorkbenchServer, WorkbenchState
from tests.ui_assets import (
    COMPONENT_MODULES, PAGE_MODULES, copy_flat, read_ui_js,
)

FORBIDDEN_TERMS = re.compile(
    r"L[1-4]\b|branch_key|crop_id|bbox_norm|window_key|quiesce|_timeout|"
    r"convergence|VUS|P3|P4|onset|(?<!退出)(?<!停止)值守|后台|HTTP \d{3}")


class _Handler(WorkbenchHandler):
    """绕过网络栈的最小 Handler 驱动（与既有测试同口径）。"""

    def __init__(self, method, path, obj=None, state=None, headers=None):
        self.command = method
        self.path = path
        payload = json.dumps(obj).encode() if obj is not None else b""
        self.headers = {"Content-Length": str(len(payload))}
        self.headers.update(headers or {})
        self.rfile = io.BytesIO(payload)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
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


def _get(state, path, headers=None):
    handler = _Handler("GET", path, None, state, headers)
    handler.do_GET()
    return handler


def _post(state, path, obj):
    handler = _Handler("POST", path, obj, state)
    handler.do_POST()
    return handler


def _seed(tmp_path, *, now=None):
    """建一个真实事件库：一条已描述事件 + 一条待确认事件 + 一段录像。"""
    now = float(now if now is not None else time.time())
    db_path = str(tmp_path / "events.db")
    legacy = str(tmp_path / "legacy.db")
    store = EventStore(db_path)
    store.open_event("ev-1", "front", "run-1", "obs-1", now - 180)
    store.advance_event("ev-1", t_last=now - 60)
    store.record_evidence("frame-1", "front", "frame", "frames/ev-1.jpg",
                          "0" * 64, 10, t_start=now - 170)
    store.link_evidence("ev-1", "frame-1", "best_frame")
    store.add_description(
        "desc-1", "ev-1", 1, "vlm", "门口地垫上出现一个纸箱，之后一直未被取走。",
        "low", evidence_refs=["frame-1"], model_ref="local/test",
        payload={
            "layers": {"l2": {"status": "timeout", "used": False},
                       "l2_skipped": True, "l2_skip_reason": "timeout"},
            "structured": {"visible": "纸箱 1 个", "inference": "可能是快递"},
            "stage": "final", "layer": "l4",
        })

    # 第二条：规则命中、未确认 → 待确认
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

    # 录像分段：命名必须满足录像器的分段格式，Range 端点才会受理。
    day_dir = tmp_path / "segments" / "front" / "2026-01-01"
    day_dir.mkdir(parents=True)
    segment = day_dir / "seg_20260101-120000.mp4"
    segment.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 500)
    store.add_recording_ref("rec-1", "ev-1", "front", str(segment),
                            now - 300, 60.0, 75.0, now - 240, now - 225)
    store.close()

    state = WorkbenchState(legacy, config_path=str(tmp_path / "venue.json"))
    state.convergence_db = db_path
    (tmp_path / "venue.json").write_text(json.dumps({
        "venue": {"name": "测试场所"},
        "cameras": [{
            "id": "front", "name": "前门", "enabled": True,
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
    return state, db_path, segment


# ---------------------------------------------------------------- 静态资源

def test_index_and_static_assets_are_not_cacheable(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/")
    assert handler.status == 200
    assert handler.response_headers["Cache-Control"] == "private, no-store"
    for path in ("/ui/assets/tokens.css", "/assets/base.css",
                 "/ui/js/main.js", "/ui/assets/icons.svg"):
        asset = _get(state, path)
        assert asset.status == 200, path
        assert asset.response_headers["Cache-Control"] == "private, no-store"
    css = _get(state, "/ui/assets/base.css")
    assert css.response_headers["Content-Type"].startswith("text/css")
    js = _get(state, "/ui/js/main.js")
    assert "javascript" in js.response_headers["Content-Type"]


def test_static_route_refuses_path_traversal(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    for path in ("/ui/../server.py", "/ui/../../scam/server.py",
                 "/ui/assets/../../server.py", "/assets/../server.py"):
        handler = _get(state, path)
        assert handler.status == 404, path
        assert b"WorkbenchState" not in handler.wfile.getvalue()


def test_index_assets_carry_content_version(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/")
    html = handler.wfile.getvalue().decode("utf-8")
    assert "assets/tokens.css?v=" in html
    assert "js/main.js?v=" in html or "js/main.js" in html


def test_ui_manifest_is_complete():
    manifest = ui_assets.manifest()
    assert manifest["complete"], ui_assets.missing_files()


# ---------------------------------------------------------------- 就绪

def test_ready_endpoint_reports_not_ready_before_database(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    handler = _get(state, "/api/ready")
    body = handler.body_json()
    assert handler.status == 200
    assert body["ready"] is False
    assert body["database"] is False


def test_ready_endpoint_true_with_database(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/api/ready")
    body = handler.body_json()
    assert body["ready"] is True
    assert body["database"] is True


# ---------------------------------------------------------------- 今日摘要

def test_today_summary_has_24_hours_and_categories(tmp_path):
    # Fixed day and noon keep seeded events away from a midnight boundary.
    noon = time.mktime((2026, 4, 10, 12, 0, 0, 0, 1, -1))
    state, _db, _segment = _seed(tmp_path, now=noon)
    handler = _get(state, "/api/summary/today?day=2026-04-10")
    body = handler.body_json()
    assert handler.status == 200
    assert body["available"] is True
    assert isinstance(body["by_hour"], list) and len(body["by_hour"]) == 24
    assert set(body["by_category"]) == {
        "object", "vehicle", "animal", "person", "scene"}
    assert body["total"] >= 2
    assert body["pending"] == 1, "待确认来自规则命中，与有没有描述无关"
    assert body["camera_total"] == 2
    assert isinstance(body["compare"], dict)
    # 摘要里的时间线条目必须带前端要用的字段
    for item in body["events"]:
        for key in ("event_id", "camera", "camera_name", "t_start", "text"):
            assert key in item


def test_attention_lists_pending_and_failed_only(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    body = _get(state, "/api/ui/attention").body_json()
    reasons = {item["reason"] for item in body["events"]}
    assert "pending" in reasons
    assert body["events"], "规则命中的事件必须出现在需要关注里"


# ---------------------------------------------------------------- 事件投影

def test_event_cards_carry_fields_the_ui_renders(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/api/ui/events")
    body = handler.body_json()
    assert handler.status == 200
    cards = {item["event_id"]: item for item in body["events"]}
    assert "ev-1" in cards and "ev-2" in cards
    card = cards["ev-1"]
    for key in ("event_id", "camera", "t_start", "t_end", "state", "text",
                "ai_text", "pending", "confirmed", "category", "thumb_url",
                "recordings", "has_recording", "understanding"):
        assert key in card, key
    assert card["text"].startswith("门口地垫上出现一个纸箱")
    assert card["thumb_url"].startswith("/api/convergence/evidence/")
    assert card["recordings"][0]["url"].startswith("/api/convergence/recording/")
    assert cards["ev-2"]["pending"] is True
    assert cards["ev-2"]["text"] is None
    assert body["counts"]["pending"] == 1


def test_event_cursor_pagination_is_stable_and_complete(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    first = _get(state, "/api/ui/events?limit=1").body_json()
    assert len(first["events"]) == 1
    assert first["next_cursor"], "取满一页必须给下一页游标"
    second = _get(state, "/api/ui/events?limit=1&cursor=%s"
                  % first["next_cursor"]).body_json()
    ids = {first["events"][0]["event_id"]}
    for item in second["events"]:
        assert item["event_id"] not in ids, "游标分页不得重复"
    assert second["events"], "第二条事件必须能被翻到"
    bad = _get(state, "/api/ui/events?cursor=not-a-cursor")
    assert bad.status == 400


def test_event_detail_exposes_analysis_evidence_and_recordings(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/api/ui/events/ev-1")
    body = handler.body_json()
    assert handler.status == 200
    analysis = body["analysis"]
    assert analysis["state"] == "described"
    assert analysis["text"].startswith("门口地垫上出现一个纸箱")
    assert analysis["visible"] == "纸箱 1 个"
    assert analysis["inference"] == "可能是快递"
    assert analysis["skip"] == "skip.budget", "L2 超时跳过要翻译成固定原因码"
    assert analysis["is_final"] is True, "L4 最终记录必须能被前端识别"
    assert analysis["evidence_refs"] == ["frame-1"], "描述引用的证据要透出"
    assert body["keyframes"], "关键画面必须来自证据索引"
    assert body["keyframes"][0]["content_url"].startswith(
        "/api/convergence/evidence/")
    assert body["recordings"][0]["ref_id"] == "rec-1"
    assert body["recordings"][0]["url"].startswith("/api/convergence/recording/")
    assert body["debug"]["event_id"] == "ev-1", "高级页调试信息"
    assert "path" not in json.dumps(body["debug"]), "调试信息不含本机路径"


def test_event_detail_404_for_unknown_event(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    handler = _get(state, "/api/ui/events/missing")
    assert handler.status == 404


def test_playback_timeline_has_coverage_and_gaps(tmp_path):
    noon = time.mktime((2026, 4, 10, 12, 0, 0, 0, 1, -1))
    state, _db, _segment = _seed(tmp_path, now=noon)
    body = _get(state, "/api/playback/timeline?camera=front&day=2026-04-10").body_json()
    assert body["available"] is True
    assert body["events"], "当天事件要出现在回放侧栏"
    assert body["coverage"], "登记的录像区间要出现在轨道上"
    span = body["coverage"][0]
    assert span["url"].startswith("/api/convergence/recording/")
    assert span["available"] is True


# ---------------------------------------------------------------- Range

def test_recording_endpoint_supports_single_range(tmp_path):
    state, _db, segment = _seed(tmp_path)
    body = segment.read_bytes()
    handler = _get(state, "/api/convergence/recording/rec-1",
                   headers={"Range": "bytes=0-9"})
    assert handler.status == 206
    assert handler.response_headers["Content-Range"] == (
        "bytes 0-9/%d" % len(body))
    assert handler.response_headers["Accept-Ranges"] == "bytes"
    assert handler.wfile.getvalue() == body[:10]


def test_recording_endpoint_rejects_invalid_range(tmp_path):
    state, _db, segment = _seed(tmp_path)
    handler = _get(state, "/api/convergence/recording/rec-1",
                   headers={"Range": "bytes=abc-def"})
    assert handler.status == 416
    assert handler.response_headers["Content-Range"].startswith("bytes */")


# ---------------------------------------------------------------- SSE

def test_bus_assigns_monotonic_ids_and_replays_after_last_event_id():
    bus = ConvergenceBus()
    subscriber = bus.subscribe()
    bus.publish("event_opened", event_id="e1")
    bus.publish("description_added", event_id="e1", version=2)
    first = subscriber.get(timeout=1.0)
    second = subscriber.get(timeout=1.0)
    assert first["seq"] < second["seq"], "序号必须单调递增"
    assert first["id"] == first["seq"]

    replay = bus.replay_since(first["seq"])
    assert [item["event_id"] for item in replay] == ["e1"]
    assert replay[0]["version"] == 2, "只补发客户端错过的那条"
    assert bus.replay_since(second["seq"]) == []
    assert bus.replay_since("not-a-number") == []


def test_stream_writes_id_lines_and_replays(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    bus = ConvergenceBus()
    bus.publish("event_opened", event_id="ev-1")
    bus.publish("description_added", event_id="ev-1", version=2)
    missing = bus.last_seq()
    server = WorkbenchServer(state, host="127.0.0.1", port=0, bus=bus)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        request = urllib.request.Request(
            base + "/api/stream",
            headers={"Last-Event-ID": str(missing - 1)})
        with urllib.request.urlopen(request, timeout=8) as response:
            assert response.headers.get("Content-Type") == "text/event-stream"
            assert response.headers.get("Cache-Control") == "no-store"
            ids = []
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("id:"):
                    ids.append(int(line[3:]))
                    break               # 补发的第一条已足够证明 id 行存在
        assert ids, "SSE 必须带 id 行（用于 Last-Event-ID 补发）"
        assert ids[0] == missing, "补发应从客户端错过的第一条开始"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------- 术语

def _copy_values_without_advanced():
    flat = copy_flat()
    return {key: value for key, value in flat.items()
            if not key.startswith("advanced")}


def test_ui_copy_has_no_internal_terms():
    leaks = []
    for key, value in _copy_values_without_advanced().items():
        if FORBIDDEN_TERMS.search(str(value)):
            leaks.append((key, value))
    assert not leaks, leaks


def test_product_is_generic_not_person_centric():
    """产品是通用语义摄像头：分类固定五类，不出现保姆/看护类角色模板。"""
    flat = _copy_values_without_advanced()
    values = "\n".join(str(value) for value in flat.values())
    for forbidden in ("保姆", "看护", "护工", "保安", "值班员", "值守"):
        assert forbidden not in values, forbidden
    for key in ("object", "vehicle", "animal", "person", "scene"):
        assert f"cat.{key}" in flat, key
    # 提醒规则默认没有：说明文案必须写明"默认不设任何规则"。
    assert "默认不设任何规则" in flat["settings.rulesIntro"]


def test_ui_modules_do_not_render_internal_terms_outside_advanced_page():
    leaks = []
    for relative in COMPONENT_MODULES + PAGE_MODULES:
        if relative.endswith("pages/advanced.js"):
            continue                    # 高级页是唯一允许出现 L1–L4 的地方
        text = read_ui_js(relative)
        for match in re.finditer(r"'([^'\n]*[\u4e00-\u9fff][^'\n]*)'", text):
            value = match.group(1)
            if FORBIDDEN_TERMS.search(value):
                leaks.append((relative, value))
    assert not leaks, leaks


def test_advanced_page_is_the_only_place_with_layer_codes():
    advanced = read_ui_js("pages/advanced.js")
    assert "stageL1Name" in advanced and "stageL4Name" in advanced
    others = "\n".join(read_ui_js(relative)
                       for relative in COMPONENT_MODULES + PAGE_MODULES
                       if not relative.endswith("pages/advanced.js"))
    for code in ("L1", "L2", "L3", "L4"):
        assert f"'{code}'" not in others, code


# ---------------------------------------------------------------- 主题

def test_theme_module_defaults_to_system_and_persists_choice():
    theme = read_ui_js("lib/theme.js")
    assert "'system'" in theme
    assert "prefers-color-scheme: light" in theme
    assert "scam.ui.theme" in theme
    assert "addEventListener('change'" in theme, "系统切换要实时响应"
    assert "data-theme" in theme
    # 入口页先按系统配色上色，避免浅色下先闪一帧深色。
    assert "prefers-color-scheme: light" in ui_assets.index_html()


# ---------------------------------------------------------------- 设置

def test_settings_view_and_save_roundtrip(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    view = _get(state, "/api/ui/settings").body_json()
    assert view["config_available"] is True
    assert view["storage"]["retention_days"] == 7
    # 只有一个保留期口径：不返回第二个可编辑字段。
    assert "event_retention_days" not in view["storage"]
    assert "record_retention_days" not in view["storage"]
    assert view["understanding"]["mode"] == "off"
    assert view["cameras"][0]["name"] == "前门"

    saved = _post(state, "/api/ui/settings",
                  {"storage": {"record_enabled": True,
                               "record_retention_days": 3}})
    assert saved.status == 200 and saved.body_json()["restart_required"] is True
    again = _get(state, "/api/ui/settings").body_json()
    assert again["storage"]["record_enabled"] is True
    assert again["storage"]["retention_days"] == 3


def test_settings_rejects_invalid_values_without_partial_write(tmp_path):
    state, _db, _segment = _seed(tmp_path)
    bad = _post(state, "/api/ui/settings",
                {"storage": {"event_retention_days": -1}})
    assert bad.status == 400
    view = _get(state, "/api/ui/settings").body_json()
    assert view["storage"]["retention_days"] == 7, "非法值不得写进去"
