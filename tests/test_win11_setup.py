import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scam import win11_setup
from scam.config import load_venue, validate_venue
from scam.win11_setup import (SetupHandler, SetupState, build_initial_venue,
                              setup_mode_payload, write_initial_config)


def _payload(**updates):
    data = {"camera_id": "front-door", "source_kind": "rtsp",
            "source": "rtsp://admin:secret@192.0.2.10:554/live",
            "detector_model": "C:/models/person.onnx",
            "monitor_only": False}
    data.update(updates)
    return data


class _Handler(SetupHandler):
    def __init__(self, path="/", body=None, state=None, token="token",
                 content_type="application/json"):
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        self.path = path
        self.headers = {"Content-Type": content_type,
                        "Content-Length": str(len(raw)),
                        "X-Setup-Token": token}
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._server = SimpleNamespace(
            state=state or SetupState("unused", token), shutdown=lambda: None)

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


def test_build_initial_venue_requires_honest_detection_choice():
    venue = build_initial_venue(_payload())
    assert validate_venue(venue) == []
    camera = venue["cameras"][0]
    assert camera["detector"]["engine"] == "onnx"
    assert camera["record_enabled"] is False
    assert camera["zones"] == []

    with pytest.raises(ValueError, match="仅预览不告警"):
        build_initial_venue(_payload(detector_model=""))
    preview = build_initial_venue(
        _payload(detector_model="", monitor_only=True))
    assert preview["cameras"][0]["detector"] == {"engine": "none"}


def test_build_initial_venue_accepts_display_name_only():
    """界面只填显示名：内部 id 由后端生成，不再让用户写相机 ID。"""
    venue = build_initial_venue({
        "name": "前门", "source_kind": "camera", "source": "0",
        "detector_model": "", "monitor_only": True,
    })
    camera = venue["cameras"][0]
    assert camera["id"] == "camera"
    assert camera["name"] == "前门"
    assert validate_venue(venue) == []

    with pytest.raises(ValueError):
        build_initial_venue({
            "source_kind": "camera", "source": "0", "monitor_only": True,
        })


def test_build_initial_venue_writes_recording_toggle_once():
    venue = build_initial_venue(_payload(
        detector_model="", monitor_only=True,
        record_enabled=True, record_retention_days=14))
    assert venue["recording"] == {
        "enabled": True, "retention_days": 14,
        "storage_root": os.path.join("storage", "recordings"),
    }
    assert venue["cameras"][0]["record_enabled"] is True


@pytest.mark.parametrize("updates", [
    {"camera_id": "../escape"},
    {"source_kind": "rtsp", "source": "http://camera/live"},
    {"source_kind": "camera", "source": "not-a-number"},
    {"source_kind": "unknown"},
    {"name": "x" * 65},
])
def test_build_initial_venue_rejects_untrusted_input(updates):
    with pytest.raises(ValueError):
        build_initial_venue(_payload(**updates))


def test_write_initial_config_is_utf8_and_never_overwrites(tmp_path):
    path = tmp_path / "中文目录" / "cameras.json"
    venue = build_initial_venue(_payload())
    write_initial_config(path, venue)
    assert load_venue(path) == venue

    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_initial_config(path, build_initial_venue(
            _payload(camera_id="other")))
    assert path.read_bytes() == original

    tiny = tmp_path / "tiny-existing.json"
    tiny.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_initial_config(tiny, venue)
    assert tiny.read_text(encoding="utf-8") == "{}"


def test_setup_page_is_the_new_ui_in_setup_mode():
    handler = _Handler(path="/")
    handler.do_GET()
    html = handler.wfile.getvalue().decode("utf-8")
    assert handler.status == 200
    # 只保留一套前端：入口页就是 scam/ui/index.html，带 setup 标记。
    assert 'data-mode="setup"' in html
    assert 'data-setup-token="token"' in html
    assert "js/main.js" in html
    # 老内联页的文案与内部概念一律不再出现。
    for legacy in ("接入第一路摄像头", "相机 ID", "人物检测模型路径",
                   "仅预览画面", "不产生目标告警"):
        assert legacy not in html
    assert "secret" not in html
    assert handler.response_headers["Cache-Control"] == "no-store"
    assert handler.response_headers["X-Content-Type-Options"] == "nosniff"
    csp = handler.response_headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp, "模块脚本必须被允许"


def test_setup_page_has_no_inline_page_left_in_source():
    source = Path(win11_setup.__file__).read_text(encoding="utf-8")
    assert "def _html(" not in source
    assert "<!doctype" not in source.lower()
    assert "</html>" not in source.lower()
    assert "<style>" not in source


def test_setup_serves_ui_assets_with_correct_mime():
    script = _Handler(path="/js/main.js")
    script.do_GET()
    assert script.status == 200
    assert "javascript" in script.response_headers["Content-Type"]
    assert b"boot(" in script.wfile.getvalue()

    styles = _Handler(path="/assets/tokens.css")
    styles.do_GET()
    assert styles.status == 200
    assert "text/css" in styles.response_headers["Content-Type"]


def test_setup_mode_payload_reports_flags_without_secrets(tmp_path):
    venue_path = tmp_path / "cameras.json"
    venue = {
        "cameras": [{
            "id": "old-cam", "name": "后门", "enabled": True,
            "source": "rtsp://a:b@10.0.0.5/live", "source_kind": "rtsp",
            "detector": {"engine": "none"}, "record_enabled": True,
        }],
        "recording": {"enabled": True, "retention_days": 12},
        "l3": {"enabled": True, "provider": "cloud",
               "api_key_ref": "cloud-old-cam"},
    }
    state = SetupState(str(venue_path), "tok", existing_venue=venue,
                       reconfigure=True, default_model_path="C:/models/x.onnx",
                       ffmpeg_available=False,
                       recovery_source=str(venue_path),
                       handoff_url="http://127.0.0.1:8600/")
    payload = setup_mode_payload(state)
    assert payload["mode"] == "setup"
    assert payload["recovery"] is True
    assert payload["reconfigure"] is True
    assert payload["ffmpeg_available"] is False
    assert payload["default_model"] == "C:/models/x.onnx"
    assert payload["next_url"] == "http://127.0.0.1:8600/"
    assert payload["prefill"]["name"] == "后门"
    assert payload["prefill"]["key_saved"] is True
    assert payload["prefill"]["record_retention_days"] == 12
    assert payload["presets"], "云端预设需要随接口下发"
    text = json.dumps(payload, ensure_ascii=False)
    for banned in ("api_key_ref", "cloud-old-cam"):
        assert banned not in text


def test_setup_post_requires_json_and_session_token(tmp_path):
    state = SetupState(str(tmp_path / "cameras.json"), "good")
    handler = _Handler(path="/api/setup", body=_payload(), state=state,
                       token="bad")
    handler.do_POST()
    assert handler.status == 403 and not state.saved.is_set()

    handler = _Handler(path="/api/setup", body=_payload(), state=state,
                       token="good", content_type="text/plain")
    handler.do_POST()
    assert handler.status == 415 and not state.saved.is_set()


@pytest.mark.parametrize("use_default", [True, False])
def test_setup_saves_bundle_ref_without_rewriting_custom_path(
        tmp_path, monkeypatch, use_default):
    from scam import detector_factory, win11_launcher
    from scam.model_registry import BUNDLED_DETECTOR_FILE, BUNDLED_DETECTOR_REF

    model = tmp_path / "new-install" / "models" / BUNDLED_DETECTOR_FILE
    model.parent.mkdir(parents=True)
    model.touch()
    monkeypatch.setattr(win11_launcher, "bundled_model_path", lambda: str(model))
    monkeypatch.setattr(detector_factory, "load_detector", lambda *a, **kw: object())
    state = SetupState(str(tmp_path / "cameras.json"), "good",
                       default_model_path=str(model))
    assert setup_mode_payload(state)["default_model_ref"] == BUNDLED_DETECTOR_REF
    chosen = (BUNDLED_DETECTOR_REF if use_default else
              str(tmp_path / "operator" / "models" / BUNDLED_DETECTOR_FILE))
    handler = _Handler(path="/api/setup", body=_payload(detector_model=chosen),
                       state=state, token="good")
    handler.do_POST()

    assert handler.status == 200
    saved = load_venue(state.config_path)["cameras"][0]["detector"]
    assert saved["model"] == chosen
    readiness = handler.json_body()["detector"][0]
    assert readiness["ready"] is use_default
    assert readiness["issue"] == (None if use_default else "detector_missing")


def test_setup_post_persists_once_without_returning_credentials(
        tmp_path, monkeypatch):
    state = SetupState(str(tmp_path / "cameras.json"), "good")
    started = []

    class ImmediateThread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            started.append(True)
            self.target()

    monkeypatch.setattr("scam.win11_setup.threading.Thread", ImmediateThread)
    handler = _Handler(path="/api/setup", body=_payload(), state=state,
                       token="good")
    handler.do_POST()
    response = handler.json_body()
    assert handler.status == 200 and response.get("ok") is True
    # 第 47 轮：保存响应新增 detector 就绪说明（保存成功 != 运行可用）。
    assert isinstance(response.get("detector"), list)
    assert "secret" not in handler.wfile.getvalue().decode("utf-8")
    assert state.saved.is_set() and started
    assert load_venue(state.config_path)["cameras"][0]["source"].startswith(
        "rtsp://")

    again = _Handler(path="/api/setup", body=_payload(), state=state,
                     token="good")
    again.do_POST()
    assert again.status == 409


def test_setup_connection_test_uses_backend_and_never_echoes_source(
        monkeypatch):
    calls = []

    def fake_probe(kind, source, *, timeout_s=5.0):
        calls.append((kind, source, timeout_s))
        return {"ok": True, "width": 1280, "height": 720,
                "screenshot": "ZmFrZQ==", "reasons": [],
                "elapsed_ms": 12}

    monkeypatch.setattr("scam.camera_probe.probe_camera", fake_probe)
    state = SetupState("unused", "tok")
    handler = _Handler(path="/api/setup/test", state=state, token="tok",
                       body={"source_kind": "rtsp",
                             "source": "rtsp://u:p@192.0.2.1/live"})
    handler.do_POST()
    payload = handler.json_body()
    assert handler.status == 200 and payload["ok"] is True
    assert calls and calls[0][1] == "rtsp://u:p@192.0.2.1/live"

    bad = _Handler(path="/api/setup/test", state=state, token="tok",
                   body={"source_kind": "rtsp", "source": "http://x"})
    bad.do_POST()
    assert bad.status == 400
    assert "http://x" not in bad.wfile.getvalue().decode("utf-8")


def test_setup_handoff_state_reports_saved_and_ready():
    state = SetupState("unused", "tok",
                       handoff_url="http://127.0.0.1:8600/")
    handler = _Handler(path="/api/setup/handoff", state=state)
    handler.do_GET()
    first = handler.json_body()
    # 第 39 轮：新增 expired/hold_s，用于告诉页面会话是否已到期。
    assert first["saved"] is False
    assert first["ready"] is False
    assert first["url"] == "http://127.0.0.1:8600/"
    assert first["expired"] is False
    assert first["hold_s"] > 0
    state.saved.set()
    state.handoff_ready.set()
    handler = _Handler(path="/api/setup/handoff", state=state)
    handler.do_GET()
    assert handler.json_body()["ready"] is True


def test_setup_open_folder_requires_token_and_opens_config_dir(
        tmp_path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows-only endpoint")
    venue_path = tmp_path / "cameras.json"
    state = SetupState(str(venue_path), "tok")
    opened = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(path),
                        raising=False)

    handler = _Handler(path="/api/setup/open-folder", state=state,
                       token="bad")
    handler.do_POST()
    assert handler.status == 403 and opened == []

    handler = _Handler(path="/api/setup/open-folder", state=state,
                       token="tok", content_type="text/plain")
    handler.do_POST()
    assert handler.status == 200 and opened == [str(tmp_path)]


def test_setup_ui_has_recovery_and_ffmpeg_banners():
    """恢复提示与 ffmpeg 缺失都必须走新界面横幅，而不是老页面。"""
    from tests.ui_assets import copy_flat, read_ui_js
    source = read_ui_js("pages/setup.js")
    assert "setup-recovery" in source
    assert "setup-ffmpeg" in source
    assert "info.recovery" in source
    assert "ffmpeg_available" in source
    assert "打开配置所在文件夹" in copy_flat()["setup.openFolder"]
    assert "原文件保留" in copy_flat()["setup.recoveryBody"]


def test_first_use_setup_hands_off_to_the_main_ui_after_save(tmp_path):
    """保存后临时服务要活到主界面就绪，页面才能在同一窗口跳过去。"""
    import re
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from scam.win11_setup import run_first_use_setup

    class MainHandler(BaseHTTPRequestHandler):
        def log_message(self, format_, *args):
            return

        def do_GET(self):
            body = b'{"ready": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    main = ThreadingHTTPServer(("127.0.0.1", 0), MainHandler)
    threading.Thread(target=main.serve_forever, daemon=True).start()
    main_url = "http://127.0.0.1:%d/" % main.server_port
    ready = threading.Event()
    opened = {}
    result = []

    def opener(url):
        opened["url"] = url
        ready.set()

    def run():
        result.append(run_first_use_setup(
            str(tmp_path / "cameras.json"), browser_opener=opener,
            ffmpeg_available=True, handoff_url=main_url,
            handoff_seconds=15.0))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert ready.wait(10), "设置服务没有打开"
        base = opened["url"]
        with urllib.request.urlopen(base, timeout=10) as response:
            html = response.read().decode("utf-8")
        token = re.search(r'data-setup-token="([^"]+)"', html).group(1)

        body = json.dumps({
            "name": "前门", "source_kind": "camera", "source": "0",
            "detector_model": "", "monitor_only": True,
        }).encode("utf-8")
        request = urllib.request.Request(
            base + "api/setup", data=body,
            headers={"Content-Type": "application/json",
                     "X-Setup-Token": token},
            method="POST")
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200
        assert load_venue(tmp_path / "cameras.json")["cameras"][0]["name"] == "前门"

        deadline = time.time() + 10
        handoff = {}
        while time.time() < deadline:
            with urllib.request.urlopen(base + "api/setup/handoff",
                                        timeout=5) as response:
                handoff = json.loads(response.read().decode("utf-8"))
            if handoff.get("ready"):
                break
            time.sleep(0.2)
        assert handoff.get("ready") is True
        assert handoff.get("url") == main_url
        thread.join(timeout=10)
        assert result == [True]
    finally:
        main.shutdown()
        main.server_close()
