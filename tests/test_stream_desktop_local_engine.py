"""Tests for MJPEG streaming, Win11 autostart/toast notifications, and local VLM engines."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
import time

import numpy as np
import pytest

from scam import ui_api, win11_autostart, win11_toast
from scam.config import validate_l3_config
from scam.convergence_factory import build_runtime
from scam.convergence_notify import ConvergenceNotifier
from scam.db import connect, init_schema
from scam.event_store import EventStore
from scam.local_engine_probe import is_likely_vision_model, probe_local_engines
from scam.local_openai_l3 import LocalOpenAIVisionBackend
from scam.server import WorkbenchHandler, WorkbenchState
from scam.win11_setup import SetupHandler, SetupState, build_initial_venue, prefill_from_venue


class _FakeRegistry:
    def __init__(self):
        self.values: dict[str, str] = {}

    def get_value(self, name: str):
        return self.values.get(name)

    def set_value(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete_value(self, name: str) -> None:
        self.values.pop(name, None)


class _StubHandler(WorkbenchHandler):
    def __init__(self, method: str, path: str, body: dict | None = None, state=None):
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.command = method
        self.path = path
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers: dict[str, str] = {}
        self._state = state

    @property
    def server(self):
        return SimpleNamespace(state=self._state, _BaseServer__shutdown_request=False)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        raw = self.wfile.getvalue()
        return json.loads(raw.decode("utf-8")) if raw else {}


class _StubSetupHandler(SetupHandler):
    def __init__(self, path: str, *, state=None, token: str = "tok"):
        self.command = "GET"
        self.path = path
        self.headers = {"Content-Length": "0", "X-Setup-Token": token}
        self.rfile = io.BytesIO(b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers: dict[str, str] = {}
        self._server = SimpleNamespace(
            state=state or SetupState("unused", token), shutdown=lambda: None
        )

    @property
    def server(self):
        return self._server

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def json_body(self):
        return json.loads(self.wfile.getvalue().decode("utf-8"))


# ---------------------------------------------------------------------------
# 1. MJPEG Live Video Stream
# ---------------------------------------------------------------------------


def test_mjpeg_stream_returns_valid_multipart_frames():
    frames = [b"\xff\xd8\xff\xe0frame1\xff\xd9", b"\xff\xd8\xff\xe0frame2\xff\xd9"]

    class _FakeState:
        runtime = None

        def __init__(self):
            self.idx = 0

        def read_frame(self, camera_id, max_width=640, quality=80):
            if camera_id == "missing":
                return "unknown", None
            if camera_id == "offline":
                return "offline", None
            data = frames[min(self.idx, len(frames) - 1)]
            self.idx += 1
            return "available", data

    st = _FakeState()
    h = _StubHandler("GET", "/api/stream/video/front?max_frames=2&fps=15&w=640", state=st)
    h.do_GET()

    assert h.status == 200
    assert h.response_headers["Content-Type"] == "multipart/x-mixed-replace; boundary=frame"
    body = h.wfile.getvalue()
    assert b"--frame\r\nContent-Type: image/jpeg\r\n" in body
    assert frames[0] in body
    assert frames[1] in body

    h_fetch = _StubHandler(
        "GET", "/api/stream/video/front?format=framed&max_frames=2&fps=15&w=640",
        state=_FakeState())
    h_fetch.do_GET()
    assert h_fetch.status == 200
    assert h_fetch.response_headers["Content-Type"] == "application/octet-stream"
    assert h_fetch.wfile.getvalue() == b"".join(
        len(frame).to_bytes(4, "big") + frame for frame in frames)

    h_unknown = _StubHandler("GET", "/api/stream/video/missing", state=st)
    h_unknown.do_GET()
    assert h_unknown.status == 404

    h_offline = _StubHandler("GET", "/api/stream/video/offline", state=st)
    h_offline.do_GET()
    assert h_offline.status == 503


# ---------------------------------------------------------------------------
# 2. Win11 Autostart (HKCU stub registry + ui_api integration)
# ---------------------------------------------------------------------------


def test_win11_autostart_stub_registry():
    reg = _FakeRegistry()
    assert win11_autostart.is_enabled(registry=reg) is False

    res_on = win11_autostart.set_enabled(True, command='"C:\\App\\scam.exe"', registry=reg)
    assert res_on == {"ok": True, "enabled": True}
    assert win11_autostart.is_enabled(registry=reg) is True
    assert reg.get_value(win11_autostart.VALUE_NAME) == '"C:\\App\\scam.exe"'

    res_off = win11_autostart.set_enabled(False, registry=reg)
    assert res_off == {"ok": True, "enabled": False}
    assert win11_autostart.is_enabled(registry=reg) is False


def test_settings_view_and_save_autostart_and_desktop_notify(tmp_path, monkeypatch):
    reg = _FakeRegistry()
    monkeypatch.setattr(win11_autostart, "is_supported", lambda: True)
    monkeypatch.setattr(
        win11_autostart, "is_enabled", lambda *, registry=None: win11_autostart._backend(registry or reg).get_value(win11_autostart.VALUE_NAME) is not None
    )
    monkeypatch.setattr(
        win11_autostart,
        "set_enabled",
        lambda enabled, *, command=None, registry=None: (
            {"ok": True, "enabled": True}
            if (reg.set_value(win11_autostart.VALUE_NAME, command or "cmd") or enabled)
            else (reg.delete_value(win11_autostart.VALUE_NAME) or {"ok": True, "enabled": False})
        ),
    )
    monkeypatch.setattr(win11_toast, "is_supported", lambda: True)

    venue_path = tmp_path / "venue.json"
    venue_path.write_text(
        json.dumps({
            "version": "0.3",
            "cameras": [{"id": "c1", "name": "前门", "enabled": True,
                         "source": "0", "source_kind": "camera",
                         "detector": {"engine": "none"}, "zones": []}],
            "notify": {},
            "l3": {"enabled": False, "provider": "local"},
        }),
        encoding="utf-8",
    )
    db_path = tmp_path / "wb.db"
    conn = connect(str(db_path))
    init_schema(conn)
    conn.close()

    toggled: list[dict] = []

    class _FakeRuntime:
        def apply_runtime_settings(self, **kwargs):
            toggled.append(kwargs)
            return {"applied": True, "fields": list(kwargs.keys())}

    st = WorkbenchState(str(db_path), config_path=str(venue_path))
    st.runtime = _FakeRuntime()

    view_before = ui_api.settings_view(st)
    assert view_before["general"]["autostart_supported"] is True
    assert view_before["general"]["autostart"] is False
    assert view_before["notify"]["desktop_supported"] is True
    assert view_before["notify"]["desktop"] is False

    res, code = ui_api.save_settings(
        st,
        {"general": {"autostart": True}, "notify": {"desktop": True}},
    )
    assert code == 200
    assert res["ok"] is True
    assert res["restart_required"] is False
    assert win11_autostart.is_enabled(registry=reg) is True
    assert toggled and toggled[-1].get("desktop_notify") is True

    view_after = ui_api.settings_view(st)
    assert view_after["general"]["autostart"] is True
    assert view_after["notify"]["desktop"] is True


# ---------------------------------------------------------------------------
# 3. Win11 Toast & ConvergenceNotifier desktop delivery
# ---------------------------------------------------------------------------


def test_win11_toast_xml_escaping_and_encoded_command():
    script = win11_toast.build_toast_script('Cam <1> & "Front"', "It's <urgent> & loud")
    assert "&lt;1&gt; &amp; &quot;Front&quot;" in script
    assert "It&apos;s &lt;urgent&gt; &amp; loud" in script

    captured: list[list[str]] = []
    res = win11_toast.send_toast(
        "语义摄像头", "门口检测到人物", runner=lambda cmd: captured.append(cmd)
    )
    assert res == {"ok": True}
    assert len(captured) == 1
    cmd = captured[0]
    assert "-EncodedCommand" in cmd
    encoded = cmd[cmd.index("-EncodedCommand") + 1]
    decoded = base64.b64decode(encoded).decode("utf-16le")
    assert "ToastNotificationManager" in decoded
    assert "门口检测到人物" in decoded


def test_convergence_notifier_desktop_dedupe_and_test_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(win11_toast, "is_supported", lambda: True)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        win11_toast,
        "send_toast",
        lambda title, msg, **kw: (sent.append((title, msg)) or {"ok": True}),
    )

    event_db = tmp_path / "events.db"
    now = time.time()
    with EventStore(event_db) as store:
        store.conn.execute(
            "INSERT INTO observations (observation_id, camera_id, run_id, frame_id,"
            " observed_at, time_kind, kind, object_ref, sub, payload, evidence_refs,"
            " received_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("obs1", "front", "run1", "f1", now, "host_receive", "motion", None, 0, "{}", "[]", now),
        )
        store.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last, state,"
            " opened_by_observation, observation_count, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("evt1", "front", "run1", now, now, "open", "obs1", 1, now, now),
        )
        store.conn.execute(
            "INSERT INTO notifications (notification_id, event_id, kind, dedupe_key,"
            " channel, t_event, created_at, state, text, payload)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("notif1", "evt1", "initial_fact", "k1", "workbench", now, now, "generated", "有人来到前门", "{}"),
        )
        store.conn.commit()

    notifier = ConvergenceNotifier(str(event_db), {"desktop": True})
    notifier.round()
    notifier.round()  # Second round must dedupe via notification_deliveries

    assert len(sent) == 1
    assert "front" in sent[0][0]
    assert sent[0][1] == "有人来到前门"
    assert notifier.status()["desktop"] is True
    assert notifier.counters["desktop_ok"] == 1

    # Also test POST /api/ui/notify/test
    db_path = tmp_path / "wb.db"
    conn = connect(str(db_path))
    init_schema(conn)
    conn.close()
    st = WorkbenchState(str(db_path))
    h = _StubHandler("POST", "/api/ui/notify/test", {}, state=st)
    h.do_POST()
    assert h.status == 200
    assert h.json_body()["ok"] is True
    assert len(sent) == 2


# ---------------------------------------------------------------------------
# 4. Local VLM Engine Discovery, Validation, Backend & Factory
# ---------------------------------------------------------------------------


def test_probe_local_engines_discovers_and_prioritizes_vision():
    assert is_likely_vision_model("qwen2.5vl:3b") is True
    assert is_likely_vision_model("llama3.2:1b") is False

    def _opener(url: str, timeout_s: float):
        if "11434/api/tags" in url:
            return 200, {
                "models": [
                    {"name": "llama3.2:3b", "details": {"families": ["llama"]}},
                    {"name": "qwen2.5vl:3b", "details": {"families": ["qwen2vl"]}},
                ]
            }
        raise ConnectionRefusedError("port closed")

    result = probe_local_engines(opener=_opener)
    assert result["any_available"] is True
    assert result["recommended"] == {
        "id": "ollama",
        "channel": "ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:3b",
    }
    ollama = result["engines"][0]
    assert ollama["available"] is True
    assert ollama["models"][0] == {"name": "qwen2.5vl:3b", "vision_likely": True}
    assert result["engines"][1]["available"] is False


def test_validate_l3_config_local_api_and_security_boundaries():
    ok_cfg = {
        "enabled": True,
        "provider": "local",
        "channel": "ollama",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:3b",
    }
    assert validate_l3_config(ok_cfg) == []

    llama_cfg = {
        "enabled": True,
        "provider": "local",
        "channel": "local-api",
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "minicpm-v",
    }
    assert validate_l3_config(llama_cfg) == []

    bad_public = {**ok_cfg, "base_url": "https://api.openai.com/v1"}
    assert validate_l3_config(bad_public)

    missing_model = {**ok_cfg, "model": "   "}
    assert validate_l3_config(missing_model)


def test_local_openai_backend_and_factory_and_routes(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        LocalOpenAIVisionBackend("https://api.openai.com/v1", "gpt-4o")

    calls: list[tuple[str, str, dict | None]] = []

    def _requester(url: str, *, method: str = "GET", body=None, timeout_s: float = 30.0):
        calls.append((method, url, body))
        if url.endswith("/models"):
            return 200, {"data": [{"id": "qwen2.5vl:3b"}]}
        return 200, {
            "choices": [{"message": {"content": "画面里一人走到门口放下包裹。"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 18, "total_tokens": 138},
        }

    backend = LocalOpenAIVisionBackend(
        "http://127.0.0.1:11434",
        "qwen2.5vl:3b",
        requester=_requester,
    )
    assert backend.v1_base == "http://127.0.0.1:11434/v1"
    assert backend.warmup() == {"ok": True, "error": None}

    frame = np.zeros((32, 32, 3), dtype=np.uint8)
    out = backend.understand_frames("描述画面变化", [frame])
    assert out["text"] == "画面里一人走到门口放下包裹。"
    assert out["usage"]["input_tokens"] == 120
    assert out["usage"]["output_tokens"] == 18
    assert calls[-1][1] == "http://127.0.0.1:11434/v1/chat/completions"

    # build_runtime integration for local ollama/local-api
    venue = build_initial_venue({
        "name": "前门",
        "source_kind": "camera",
        "source": "0",
        "detector_model": "",
        "monitor_only": True,
        "l3": {
            "enabled": True,
            "provider": "local",
            "channel": "ollama",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5vl:3b",
        },
    })
    assert venue["l3"]["channel"] == "ollama"
    assert venue["l3"]["base_url"] == "http://127.0.0.1:11434/v1"
    prefill = prefill_from_venue(venue)
    assert prefill["l3_channel"] == "ollama"
    assert prefill["l3_base_url"] == "http://127.0.0.1:11434/v1"
    assert prefill["l3_model"] == "qwen2.5vl:3b"

    runtime = build_runtime(
        venue,
        venue["cameras"],
        event_db=str(tmp_path / "conv.db"),
        async_warmup=True,
    )
    try:
        assert isinstance(runtime.understanding.provider, LocalOpenAIVisionBackend)
        assert runtime.understanding.model_ref == "ollama:qwen2.5vl:3b"
    finally:
        if runtime.store is not None:
            runtime.store.close()

    # HTTP routes: /api/local-engines and /api/setup/local-engines
    monkeypatch.setattr(
        "scam.local_engine_probe.probe_local_engines",
        lambda **kw: {"engines": [], "any_available": False, "recommended": None},
    )
    db_path = tmp_path / "wb.db"
    conn = connect(str(db_path))
    init_schema(conn)
    conn.close()
    st = WorkbenchState(str(db_path))
    h_main = _StubHandler("GET", "/api/local-engines", state=st)
    h_main.do_GET()
    assert h_main.status == 200
    assert h_main.json_body()["any_available"] is False

    h_setup = _StubSetupHandler("/api/setup/local-engines")
    h_setup.do_GET()
    assert h_setup.status == 200
    assert h_setup.json_body()["any_available"] is False
