"""Storage/settings HTTP contract after the single-retention + cached-usage work.

Covers:
- A: settings view/save use config.effective_retention_days and normalize the
  legacy event/camera aliases into the venue recording policy.
- B: /api/storage/usage and /api/health return the runtime StorageUsageCache
  snapshot; no synchronous os.walk in the request path.
- C: the >20% cleanup confirmation token is exposed through /api/health and a
  dedicated confirm route; clock_jump is surfaced as maintenance state.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

from scam import ui_api
from scam.server import WorkbenchHandler, WorkbenchState


class _Handler(WorkbenchHandler):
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


def _state(tmp_path, venue):
    config = tmp_path / "venue.json"
    config.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    return WorkbenchState(str(tmp_path / "legacy.db"),
                          config_path=str(config)), config


def _venue(**updates):
    venue = {
        "cameras": [{
            "id": "front", "name": "前门", "enabled": True,
            "source": "rtsp://example/live", "source_kind": "rtsp",
            "detector": {"engine": "none"},
        }],
    }
    venue.update(updates)
    return venue


class _CacheRuntime:
    """Minimal runtime surface used by the HTTP layer."""

    def __init__(self, usage=None, maintenance=None, retention=None,
                 total_events=None):
        self._usage = usage or {}
        self._maintenance = maintenance or {}
        self._retention = retention or {}
        self._total = total_events
        self.confirmed = []
        self.store = (SimpleNamespace(conn=_Conn(self._total))
                      if self._total is not None else None)

    def snapshot(self):
        return {"cameras": []}

    def storage_usage_snapshot(self):
        return dict(self._usage)

    def health_snapshot(self):
        return {
            "detection_queue_depth": {"front": 2},
            "maintenance": dict(self._maintenance),
            "storage_usage": dict(self._usage),
            "retention_days": dict(self._retention),
        }

    def confirm_cleanup(self, token):
        if token != self._maintenance.get("confirmation_token"):
            return False
        self.confirmed.append(token)
        return True


class _Conn:
    def __init__(self, total):
        self._total = total

    def execute(self, _sql):
        return self

    def fetchone(self):
        return (self._total,)


# ------------------------------------------------------------------ A
def test_settings_retention_uses_single_resolver(tmp_path):
    # 只有旧的事件字段时仍能读出；这是兼容回退，不是第二套策略。
    state, _config = _state(tmp_path, _venue(
        events={"retention_days": 4}))
    view = _get(state, "/api/ui/settings").body_json()
    assert view["storage"]["retention_days"] == 4
    assert "event_retention_days" not in view["storage"]
    assert "record_retention_days" not in view["storage"]

    # 场所录像保留期优先于相机与旧事件字段（config.effective_retention_days）。
    (tmp_path / "two").mkdir()
    state2, _config2 = _state(tmp_path / "two", _venue(
        recording={"retention_days": 9},
        events={"retention_days": 2},
    ))
    view2 = _get(state2, "/api/ui/settings").body_json()
    assert view2["storage"]["retention_days"] == 9


def test_save_settings_normalizes_legacy_retention_aliases(tmp_path):
    state, config = _state(tmp_path, _venue(
        events={"retention_days": 30},
        recording={"enabled": False},
    ))
    camera = json.loads(config.read_text(encoding="utf-8"))["cameras"][0]
    camera["record_retention_days"] = 2
    camera["event_retention_days"] = 3
    config.write_text(json.dumps({
        "cameras": [camera],
        "events": {"retention_days": 30},
        "recording": {"enabled": False},
    }, ensure_ascii=False), encoding="utf-8")

    handler = _post(state, "/api/ui/settings",
                    {"storage": {"retention_days": 5}})
    assert handler.status == 200
    saved = json.loads(config.read_text(encoding="utf-8-sig"))
    assert saved["recording"]["retention_days"] == 5
    assert "retention_days" not in (saved.get("events") or {})
    assert "record_retention_days" not in saved["cameras"][0]
    assert "event_retention_days" not in saved["cameras"][0]
    view = _get(state, "/api/ui/settings").body_json()
    assert view["storage"]["retention_days"] == 5


# ------------------------------------------------------------------ B
def test_storage_usage_reads_cache_and_never_walks_the_disk(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("storage_usage must not scan the directory tree")

    monkeypatch.setattr(ui_api.os, "walk", boom)
    state, _config = _state(tmp_path, _venue())
    state.runtime = _CacheRuntime(usage={
        "path": str(tmp_path), "used": 1234, "free": 8 * 1024 ** 3,
        "total": 100 * 1024 ** 3, "writable": True, "sampled_at": 1.0,
    })
    payload = _get(state, "/api/storage/usage").body_json()
    assert payload["used"] == 1234
    assert payload["free"] == 8 * 1024 ** 3
    assert payload["cached"] is True


def test_storage_usage_without_runtime_reports_cache_pending(tmp_path):
    state, _config = _state(tmp_path, _venue())
    payload = _get(state, "/api/storage/usage").body_json()
    assert payload["used"] is None
    assert payload["cached"] is False
    assert payload["reason"] == "cache_pending"


def test_health_exposes_cached_usage_and_maintenance(tmp_path):
    state, _config = _state(tmp_path, _venue())
    usage = {"path": str(tmp_path), "used": 99, "free": 1024,
             "total": 2048, "writable": True, "sampled_at": 2.0}
    state.runtime = _CacheRuntime(
        usage=usage,
        maintenance={"last_error": "confirmation_required",
                     "confirmation_token": "tok-1", "pending_events": 12},
        retention={"front": 30.0},
        total_events=50,
    )
    payload = _get(state, "/api/health").body_json()
    assert payload["storage_usage"] == usage
    assert payload["maintenance"]["confirmation_token"] == "tok-1"
    assert payload["maintenance"]["pending_events"] == 12
    assert payload["maintenance"]["total_events"] == 50
    assert payload["detection_queue_depth"] == {"front": 2}
    assert payload["retention_days"] == {"front": 30.0}


def test_health_surfaces_clock_jump_skip(tmp_path):
    state, _config = _state(tmp_path, _venue())
    state.runtime = _CacheRuntime(maintenance={
        "last_error": "clock_jump", "confirmation_token": None,
        "pending_events": 0,
    })
    payload = _get(state, "/api/health").body_json()
    assert payload["maintenance"]["last_error"] == "clock_jump"


# ------------------------------------------------------------------ C
def test_confirm_cleanup_route_accepts_only_the_runtime_token(tmp_path):
    state, _config = _state(tmp_path, _venue())
    runtime = _CacheRuntime(maintenance={"confirmation_token": "tok-2",
                                         "pending_events": 9})
    state.runtime = runtime

    missing = _post(state, "/api/ui/storage/cleanup/confirm", {})
    assert missing.status == 400

    wrong = _post(state, "/api/ui/storage/cleanup/confirm", {"token": "nope"})
    assert wrong.status == 409 and runtime.confirmed == []

    ok = _post(state, "/api/ui/storage/cleanup/confirm", {"token": "tok-2"})
    assert ok.status == 200 and ok.body_json()["confirmed"] is True
    assert runtime.confirmed == ["tok-2"]


def test_confirm_cleanup_without_runtime_is_unavailable(tmp_path):
    state, _config = _state(tmp_path, _venue())
    handler = _post(state, "/api/ui/storage/cleanup/confirm",
                    {"token": "tok"})
    assert handler.status == 503
