"""macOS 平台适配、系统集成、Apple Silicon 加速与桌面壳构建契约测试。"""

from __future__ import annotations

import errno
import json
import os
import plistlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scam.detector_base import create_ort_session, default_ort_providers
from scam.editions import (
    MACOS_WORKSTATION,
    WIN11_WORKSTATION,
    current_edition,
    get_edition,
    platform_error,
)
from scam.hf_vlm import resolve_torch_device
from scam.instance_lock import bind_error_message, bind_workbench
from scam import macos as macos_entry
from scam import platform as scam_platform
from scam import ui_api, win11_autostart, win11_desktop, win11_toast


def test_macos_edition_registration_and_guard():
    assert get_edition("macos") is MACOS_WORKSTATION
    assert get_edition("win11") is WIN11_WORKSTATION
    assert get_edition() is WIN11_WORKSTATION
    assert current_edition("darwin") is MACOS_WORKSTATION
    assert current_edition("win32") is WIN11_WORKSTATION
    assert platform_error(MACOS_WORKSTATION, "darwin") is None
    assert "macOS" in platform_error(MACOS_WORKSTATION, "win32")
    assert "Windows 11" in platform_error(WIN11_WORKSTATION, "darwin")


def test_macos_entry_runs_setup_once_and_passes_edition(monkeypatch, tmp_path):
    config = tmp_path / "cameras.json"
    monkeypatch.setattr(macos_entry, "platform_error", lambda edition: None)
    monkeypatch.setattr(
        macos_entry,
        "MACOS_WORKSTATION",
        SimpleNamespace(
            default_config=lambda: str(config),
            default_host="127.0.0.1",
            key="macos",
        ),
    )
    setup_calls = []
    runtime_calls = []

    def fake_setup(path, *, default_model_path=None):
        setup_calls.append((path, default_model_path))
        config.write_text("{}", encoding="utf-8")
        return True

    monkeypatch.setattr(macos_entry, "run_first_use_setup", fake_setup)
    monkeypatch.setattr(macos_entry, "bundled_model_path", lambda: None)
    monkeypatch.setattr(
        macos_entry,
        "run_runtime",
        lambda argv, edition: runtime_calls.append((argv, edition)) or 0,
    )

    assert macos_entry.main(["--port", "9998"]) == 0
    assert len(setup_calls) == 1
    assert runtime_calls[0][1] == "macos"

    setup_calls.clear()
    assert macos_entry.main([]) == 0
    assert setup_calls == []


def test_macos_app_data_dir_and_find_ffmpeg(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    data_dir = scam_platform.app_data_dir()
    assert data_dir.endswith(os.path.join("Library", "Application Support", "semantic-camera"))

    (tmp_path / "bin").mkdir()
    ff = tmp_path / "bin" / "ffmpeg"
    ff.write_bytes(b"fake")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert scam_platform.find_ffmpeg() == str(ff)


def test_bind_workbench_handles_macos_eaddrinuse(tmp_path):
    attempts = []

    class _FakeServer:
        def __init__(self, port):
            self.server_port = port

        def server_close(self):
            pass

    def fake_factory(_state, *, host, port, **_kw):
        attempts.append(port)
        if port == 8600:
            raise OSError(errno.EADDRINUSE, "Address already in use")
        return _FakeServer(port)

    srv = bind_workbench(fake_factory, None, root=tmp_path, port=8600)
    assert srv.server_port == 8601
    assert attempts == [8600, 8601]
    assert "占用" in bind_error_message(OSError(errno.EADDRINUSE, "in use"))
    assert "拒绝" in bind_error_message(OSError(errno.EACCES, "denied"))


def test_open_data_dir_uses_open_on_macos(monkeypatch, tmp_path):
    db = tmp_path / "events.db"
    db.write_bytes(b"")
    state = SimpleNamespace(convergence_db=str(db))
    launched = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "darwin")
    import subprocess
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, **_kw: launched.append(cmd) or SimpleNamespace(),
    )
    res = ui_api.open_data_dir(state)
    assert res == {"ok": True, "path": str(tmp_path)}
    assert launched == [["open", str(tmp_path)]]


def test_macos_toast_uses_osascript_argv_safely():
    captured = []
    res = win11_toast.send_toast(
        '语义摄像头 "测试"',
        '门口有人; do shell script "bad"',
        runner=lambda cmd: captured.append(cmd),
        platform="darwin",
    )
    assert res == {"ok": True}
    assert len(captured) == 1
    cmd = captured[0]
    assert "osascript" in cmd[0]
    assert cmd[-3:] == ["--", '语义摄像头 "测试"', '门口有人; do shell script "bad"']


def test_macos_launch_agent_autostart_roundtrip(tmp_path):
    backend = win11_autostart._MacLaunchAgentBackend(agents_dir=tmp_path)
    assert win11_autostart.is_enabled(registry=backend) is False

    res_on = win11_autostart.set_enabled(
        True, command='"/usr/bin/python3" -m scam.macos', registry=backend
    )
    assert res_on["ok"] is True
    assert res_on["enabled"] is True
    assert backend.plist_path.is_file()
    with backend.plist_path.open("rb") as fh:
        plist = plistlib.load(fh)
    assert plist["Label"] == win11_autostart.MACOS_LAUNCH_AGENT_LABEL
    assert plist["ProgramArguments"] == ["/usr/bin/python3", "-m", "scam.macos"]
    assert plist["RunAtLoad"] is True
    assert win11_autostart.is_enabled(registry=backend) is True

    res_off = win11_autostart.set_enabled(False, registry=backend)
    assert res_off == {"ok": True, "enabled": False}
    assert not backend.plist_path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe select test")
def test_desktop_bridge_watch_stdin_posix_pipe():
    import threading
    r_fd, w_fd = os.pipe()
    r_file = os.fdopen(r_fd, "r", encoding="utf-8")
    stop_event = threading.Event()
    bridge = win11_desktop.DesktopBackendBridge(
        stop_event, host="127.0.0.1", port=8600, page="workbench"
    )
    try:
        thread = bridge.watch_stdin(r_file)
        cmd = json.dumps({"schema": win11_desktop.SCHEMA, "command": "stop"}) + "\n"
        os.write(w_fd, cmd.encode("utf-8"))
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert stop_event.is_set()
    finally:
        try:
            os.close(w_fd)
        except OSError:
            pass
        r_file.close()


def test_apple_silicon_ort_providers_and_fallback(monkeypatch):
    monkeypatch.delenv("SCAM_DISABLE_COREML", raising=False)
    assert default_ort_providers(
        ["CoreMLExecutionProvider", "CPUExecutionProvider"], platform="darwin"
    ) == ["CoreMLExecutionProvider", "CPUExecutionProvider"]

    monkeypatch.setenv("SCAM_DISABLE_COREML", "1")
    assert default_ort_providers(
        ["CoreMLExecutionProvider", "CPUExecutionProvider"], platform="darwin"
    ) == ["CPUExecutionProvider"]

    monkeypatch.delenv("SCAM_DISABLE_COREML", raising=False)
    calls = []

    class _FakeOrt:
        @staticmethod
        def get_available_providers():
            return ["CoreMLExecutionProvider", "CPUExecutionProvider"]

        @staticmethod
        def SessionOptions():
            return SimpleNamespace(intra_op_num_threads=2, log_severity_level=3)

        @staticmethod
        def InferenceSession(path, opts, providers=None):
            calls.append(list(providers))
            if "CoreMLExecutionProvider" in providers:
                raise RuntimeError("CoreML graph unsupported")
            return SimpleNamespace(providers=providers)

    monkeypatch.setitem(sys.modules, "onnxruntime", _FakeOrt)
    monkeypatch.setattr(sys, "platform", "darwin")
    sess = create_ort_session("dummy.onnx")
    assert sess.providers == ["CPUExecutionProvider"]
    assert calls == [
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        ["CPUExecutionProvider"],
    ]


def test_resolve_torch_device_mps():
    fake_torch_mps = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True)),
    )
    assert resolve_torch_device(None, torch_mod=fake_torch_mps) is None
    assert resolve_torch_device("auto", torch_mod=fake_torch_mps) == "mps"
    assert resolve_torch_device("mps", torch_mod=fake_torch_mps) == "mps"

    fake_torch_cpu = SimpleNamespace(
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
    )
    assert resolve_torch_device("auto", torch_mod=fake_torch_cpu) == "cpu"
    with pytest.raises(RuntimeError, match="MPS"):
        resolve_torch_device("mps", torch_mod=fake_torch_cpu)


def test_macos_info_plist_camera_and_loopback_permissions():
    plist_path = Path(__file__).resolve().parent.parent / "desktop" / "macos" / "Info.plist"
    raw = plist_path.read_text(encoding="utf-8").replace("__VERSION__", "0.2.1")
    data = plistlib.loads(raw.encode("utf-8"))
    assert data["NSCameraUsageDescription"]
    assert data["NSLocalNetworkUsageDescription"]
    assert data["NSAppTransportSecurity"]["NSAllowsLocalNetworking"] is True


def test_rtmdet_auto_providers_fall_back_to_cpu_on_inference_error(monkeypatch):
    import numpy as np
    from scam import rtmdet_detector

    class FakeInput:
        name = "input"
        shape = [1, 3, 64, 64]

    class FakeSession:
        def __init__(self, providers):
            self.providers = providers

        def get_inputs(self):
            return [FakeInput()]

        def get_providers(self):
            return self.providers

        def run(self, _names, _feeds):
            if self.providers[0] == "CoreMLExecutionProvider":
                raise RuntimeError("CoreML static output shape rank mismatch")
            return [np.zeros((1, 0, 5), dtype=np.float32)]

    created = []

    def fake_create(model_path, providers=None, options=None):
        session = FakeSession(providers or ["CoreMLExecutionProvider", "CPUExecutionProvider"])
        created.append(session.providers)
        return session

    monkeypatch.setattr(rtmdet_detector, "create_ort_session", fake_create)
    monkeypatch.setattr(rtmdet_detector, "session_options", lambda: None)
    frame = np.zeros((32, 32, 3), dtype=np.uint8)

    detector = rtmdet_detector.RTMDet("model.onnx", classes=["person"])
    assert detector.detect(frame) == []
    assert created[-1] == ["CPUExecutionProvider"]

    strict = rtmdet_detector.RTMDet(
        "model.onnx", classes=["person"],
        providers=["CoreMLExecutionProvider", "CPUExecutionProvider"])
    with pytest.raises(RuntimeError):
        strict.detect(frame)


def test_stale_bundled_model_path_follows_moved_app(tmp_path, monkeypatch):
    """应用移动后，配置里旧安装位置的随包模型路径改用当前随包模型，而不是报模型缺失。"""
    from scam import detector_factory, win11_launcher

    current = tmp_path / "new.app" / "_internal" / "models" / "rtmdet-n-person.onnx"
    current.parent.mkdir(parents=True)
    current.write_bytes(b"not-a-real-model")
    monkeypatch.setattr(win11_launcher, "bundled_model_path", lambda: str(current))
    stale = str(tmp_path / "old.app" / "_internal" / "models" / "rtmdet-n-person.onnx")
    plan = detector_factory.plan_detector(stale)
    assert plan.issue != "detector_missing"
    assert plan.model_path == str(current)
    custom = detector_factory.plan_detector(str(tmp_path / "mine" / "rtmdet-n-person.onnx"))
    assert custom.issue == "detector_missing"
