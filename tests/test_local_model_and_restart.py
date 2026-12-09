"""Tests for local L3 model selection expansion, /api/ui/restart, and Win11 tray."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from scam import ui_api
from scam.server import WorkbenchServer, WorkbenchState
from scam.win11_tray import Win11Tray, make_tray_image, should_enable_tray
from tests.ui_assets import read_ui_js


def _post(url: str, payload: dict):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}


def test_settings_view_exposes_model_path(tmp_path):
    cfg = tmp_path / "cameras.json"
    cfg.write_text(
        json.dumps(
            {
                "version": "0.3",
                "cameras": [{"id": "c1", "enabled": True, "source": "0", "source_kind": "camera"}],
                "l3": {
                    "enabled": True,
                    "provider": "cloud",
                    "base_url": "https://api.deepseek.com/v1",
                    "model": "deepseek-chat",
                    "image_upload_consent": True,
                    "vision_capable": True,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = WorkbenchState(str(tmp_path / "events.db"), config_path=str(cfg))
    view = ui_api.settings_view(state)
    assert view["understanding"]["model_path"] == ""

    cfg.write_text(
        json.dumps(
            {
                "version": "0.3",
                "cameras": [{"id": "c1", "enabled": True, "source": "0", "source_kind": "camera"}],
                "l3": {
                    "enabled": True,
                    "provider": "local",
                    "model_path": "D:\\models\\Qwen2.5-VL-3B",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    view2 = ui_api.settings_view(state)
    assert view2["understanding"]["model_path"] == "D:\\models\\Qwen2.5-VL-3B"


def test_restart_endpoint_wired_and_unwired(tmp_path):
    state = WorkbenchState(str(tmp_path / "events.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]
    try:
        status, body = _post(base + "/api/ui/restart", {})
        assert status == 503
        assert body["ok"] is False
        assert body["reason"] == "restart_unavailable"

        calls = []

        def fake_restart():
            calls.append(True)
            return {"ok": True, "restarted": True, "cameras": 1}

        state.restart_runtime = fake_restart
        status2, body2 = _post(base + "/api/ui/restart", {})
        assert status2 == 200
        assert body2 == {"ok": True, "restarted": True, "cameras": 1}
        assert len(calls) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_win11_tray_image_and_callbacks():
    img = make_tray_image(64)
    assert img.size == (64, 64)
    assert img.mode == "RGBA"

    # Under pytest, tray spawning must stay disabled automatically.
    assert should_enable_tray(has_server=True, seconds=None) is False
    assert should_enable_tray(has_server=False, seconds=None) is False
    assert should_enable_tray(has_server=True, seconds=10.0) is False

    opened = []
    restarts = []
    quits = []
    created = {}

    class FakeMenuItem:
        def __init__(self, text, action, default=False):
            self.text = text
            self.action = action
            self.default = default

    class FakeMenu:
        def __init__(self, *items):
            self.items = list(items)

    class FakeIcon:
        def __init__(self, name, icon=None, title="", menu=None):
            self.name = name
            self.icon = icon
            self.title = title
            self.menu = menu
            self.stopped = threading.Event()
            created["instance"] = self

        def run(self):
            self.stopped.wait(2.0)

        def stop(self):
            self.stopped.set()

    fake_pystray = SimpleNamespace(Icon=FakeIcon, Menu=FakeMenu, MenuItem=FakeMenuItem)
    tray = Win11Tray(
        "http://127.0.0.1:8600/",
        on_restart=lambda: restarts.append(True),
        on_quit=lambda: quits.append(True),
        pystray_mod=fake_pystray,
        open_browser=lambda u: opened.append(u),
    )
    assert tray.start() is True
    icon = created["instance"]
    items = {item.text: item for item in icon.menu.items}
    assert list(items) == ["打开工作台", "重启分析服务", "退出"]

    items["打开工作台"].action(icon, items["打开工作台"])
    assert opened == ["http://127.0.0.1:8600/"]

    items["重启分析服务"].action(icon, items["重启分析服务"])
    deadline = time.monotonic() + 2.0
    while not restarts and time.monotonic() < deadline:
        time.sleep(0.02)
    assert restarts == [True]

    items["退出"].action(icon, items["退出"])
    assert quits == [True]
    assert icon.stopped.is_set()
    tray.stop()


def test_settings_js_supports_local_draft_expansion_and_real_restart():
    settings = read_ui_js("pages/settings.js")
    assert "understanding-local-body" in settings
    assert "local-model-path" in settings
    assert "local-model-apply" in settings
    assert "local-discovered-models" in settings
    assert "localExpanded" in settings
    assert "api.restartService()" in settings


def test_frozen_autostart_prefers_desktop_entry_over_backend(tmp_path, monkeypatch):
    from scam import win11_autostart

    install_dir = tmp_path / "SemanticCamera"
    backend_dir = install_dir / "backend"
    backend_dir.mkdir(parents=True)
    desktop_exe = install_dir / win11_autostart.USER_ENTRY_EXE
    backend_exe = backend_dir / "semantic-camera-backend.exe"
    desktop_exe.write_bytes(b"")
    backend_exe.write_bytes(b"")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(backend_exe))
    monkeypatch.delenv("SEMANTIC_CAMERA_INSTALL_DIR", raising=False)
    assert win11_autostart.launch_command() == f'"{desktop_exe.resolve()}"'

    desktop_exe.unlink()
    assert win11_autostart.launch_command() == f'"{backend_exe}"'


def test_desktop_main_suppresses_python_tray_and_restores_env(tmp_path, monkeypatch):
    import io
    from scam import win11_desktop

    cfg = tmp_path / "cameras.json"
    cfg.write_text('{"version":"0.3","cameras":[]}', encoding="utf-8")
    seen_env = {}

    def fake_runtime(argv, *, edition=None, stop_event=None, lifecycle_hook=None):
        seen_env["SCAM_NO_TRAY"] = os.environ.get("SCAM_NO_TRAY")
        return 0

    import os
    monkeypatch.setenv("SCAM_NO_TRAY", "0")
    monkeypatch.setattr(win11_desktop, "single_instance", lambda fn: fn)
    rc = win11_desktop.desktop_main.__wrapped__(
        ["--config", str(cfg)],
        runtime_main=fake_runtime,
        stdin=io.StringIO('{"schema":"scam.desktop/v1","command":"stop"}\n'),
    ) if hasattr(win11_desktop.desktop_main, "__wrapped__") else None
    if rc is None:
        # single_instance wraps directly without __wrapped__; verify via normal call with isolated LOCALAPPDATA
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localapp"))
        rc = win11_desktop.desktop_main(
            ["--config", str(cfg)],
            runtime_main=fake_runtime,
            stdin=io.StringIO('{"schema":"scam.desktop/v1","command":"stop"}\n'),
        )
    assert rc == 0
    assert seen_env.get("SCAM_NO_TRAY") == "1"
    assert os.environ.get("SCAM_NO_TRAY") == "0"
