"""保留期保存与立即清理同口径（HTTP 路由层可复跑合同）。

背景：保存设置把保留期写到 venue.recording.retention_days，并清掉旧位置
（events.retention_days）。立即清理若只读旧位置，保存后马上点清理会误报
retention_not_set。本文件锁死"保存写哪里、清理读哪里"是同一处：

1. POST /api/ui/settings {storage:{retention_days:5}} → 200，
   落盘 recording.retention_days=5。
2. 紧接着 POST /api/ui/storage/cleanup → 200 且 retention_days 为 5
   （修复前是 400 retention_not_set）。
3. 老配置只有 events.retention_days=4 → 清理仍拿到 4（兜底生效）。
4. 两处都有 → 新位置（recording）优先。
5. 两处都没有 → 400 retention_not_set（既有行为不变）。

全部用例都经 WorkbenchHandler.do_POST 的真实路由分发（与
tests/test_storage_policy_api.py 同一套桩），不直接调用 ui_api 里的函数；
末尾另有一条真正走回环 socket 的端到端用例，验证同一条链路。
"""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchHandler, WorkbenchServer, WorkbenchState

DAY = 86400.0


# ---------------------------------------------------------------- HTTP 桩
class _Handler(WorkbenchHandler):
    """最小 HTTP 桩：只喂 method/path/body，其余交给真实 do_POST 分发。"""

    def __init__(self, method, path, obj=None, state=None):
        self.command = method
        self.path = path
        payload = json.dumps(obj).encode() if obj is not None else b""
        self.headers = {"Content-Length": str(len(payload))}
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


def _get(state, path):
    handler = _Handler("GET", path, None, state)
    handler.do_GET()
    return handler


def _post(state, path, obj):
    handler = _Handler("POST", path, obj, state)
    handler.do_POST()
    return handler


# ---------------------------------------------------------------- 夹具
def _venue(**updates):
    """一份能过 validate_venue 的最小场所档案。"""
    venue = {
        "cameras": [{
            "id": "front", "name": "前门", "enabled": True,
            "source": "rtsp://example/live", "source_kind": "rtsp",
            "detector": {"engine": "none"},
        }],
    }
    venue.update(updates)
    return venue


def _state(tmp_path, venue, db=None):
    """写配置 + 建 WorkbenchState；convergence_db 指向真实事件库。"""
    config = tmp_path / "venue.json"
    config.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "legacy.db"),
                           config_path=str(config))
    state.convergence_db = str(db) if db is not None else None
    return state, config


def _seed_events(tmp_path):
    """两个已闭合事件：一个 200 天前、一个 1 天前（保留期内）。"""
    db = tmp_path / "convergence.db"
    now = time.time()
    with EventStore(str(db)) as store:
        for label, camera, age in (("old", "cam-old", 200),
                                   ("recent", "cam-recent", 1)):
            decisions = EventProjector(store).observe(Observation.build(
                camera_id=camera, run_id="run-" + label, kind="motion",
                observed_at=now - age * DAY, frame_id="f-" + label))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            store.close_event(event_id, t_end=now - age * DAY + 5,
                              end_reason="quiesce_timeout")
    return db


def _saved_venue(config):
    return json.loads(config.read_text(encoding="utf-8-sig"))


# ---------------------------------------------------------------- 1
def test_save_settings_writes_recording_retention(tmp_path):
    """① 保存 → 200，落盘在 recording.retention_days。"""
    state, config = _state(tmp_path, _venue(recording={"enabled": False}))

    handler = _post(state, "/api/ui/settings",
                    {"storage": {"retention_days": 5}})

    assert handler.status == 200, handler.body_json()
    assert handler.body_json()["ok"] is True
    saved = _saved_venue(config)
    assert saved["recording"]["retention_days"] == 5
    # 旧位置被归一清掉，不留第二套口径。
    assert "retention_days" not in (saved.get("events") or {})
    # 只读视图也读同一处。
    view = _get(state, "/api/ui/settings").body_json()
    assert view["storage"]["retention_days"] == 5


# ---------------------------------------------------------------- 2
def test_cleanup_right_after_save_uses_saved_retention(tmp_path):
    """② 保存后立即清理 → 200 且 retention_days=5（修复前 400）。"""
    db = _seed_events(tmp_path)
    state, _config = _state(tmp_path, _venue(recording={"enabled": False}),
                            db=db)

    saved = _post(state, "/api/ui/settings",
                  {"storage": {"retention_days": 5}})
    assert saved.status == 200, saved.body_json()

    cleanup = _post(state, "/api/ui/storage/cleanup", {})
    body = cleanup.body_json()

    assert cleanup.status == 200, body
    assert body["ok"] is True
    assert body["retention_days"] == 5
    assert body["preview"] is True
    # 真的走到了事件库：只有 200 天前的那个已闭合事件过期。
    assert body["events"] == 1


# ---------------------------------------------------------------- 3
def test_cleanup_falls_back_to_legacy_events_retention(tmp_path):
    """③ 老配置只有 events.retention_days=4 → 清理仍拿到 4。"""
    db = _seed_events(tmp_path)
    state, _config = _state(tmp_path, _venue(events={"retention_days": 4}),
                            db=db)

    cleanup = _post(state, "/api/ui/storage/cleanup", {})
    body = cleanup.body_json()

    assert cleanup.status == 200, body
    assert body["ok"] is True
    assert body["retention_days"] == 4
    assert body["events"] == 1


# ---------------------------------------------------------------- 4
def test_cleanup_prefers_recording_over_legacy_events(tmp_path):
    """④ 两处都有 → 新位置 recording.retention_days 优先。"""
    db = _seed_events(tmp_path)
    state, _config = _state(tmp_path, _venue(
        recording={"retention_days": 7},
        events={"retention_days": 3},
    ), db=db)

    cleanup = _post(state, "/api/ui/storage/cleanup", {})
    body = cleanup.body_json()

    assert cleanup.status == 200, body
    assert body["ok"] is True
    assert body["retention_days"] == 7
    assert body["retention_days"] != 3


# ---------------------------------------------------------------- 5
def test_cleanup_without_any_retention_still_rejected(tmp_path):
    """⑤ 两处都没有 → 400 retention_not_set（既有行为不变）。"""
    db = _seed_events(tmp_path)
    state, _config = _state(tmp_path, _venue(), db=db)

    cleanup = _post(state, "/api/ui/storage/cleanup", {})
    body = cleanup.body_json()

    assert cleanup.status == 400, body
    assert body["ok"] is False
    assert body["reason"] == "retention_not_set"
    assert body["events"] == 0


# ---------------------------------------------------------------- 端到端
def _http_post(base, path, payload):
    request = urllib.request.Request(
        base + path, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8") or "{}")


def test_save_then_cleanup_over_loopback_socket(tmp_path):
    """补充证据：同一条链路真正走回环 socket（WorkbenchServer）。"""
    db = _seed_events(tmp_path)
    state, _config = _state(tmp_path, _venue(recording={"enabled": False}),
                            db=db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        save_status, save_body = _http_post(
            base, "/api/ui/settings", {"storage": {"retention_days": 5}})
        cleanup_status, cleanup_body = _http_post(
            base, "/api/ui/storage/cleanup", {})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert save_status == 200, save_body
    assert cleanup_status == 200, cleanup_body
    assert cleanup_body["retention_days"] == 5
    assert cleanup_body["events"] == 1
