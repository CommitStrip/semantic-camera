"""配置修改向导：预填、原子覆盖、首次路径不被误覆盖。"""

from __future__ import annotations

import json

import pytest

from scam.win11_setup import (
    SetupRejected, SetupState, build_initial_venue, prefill_from_venue,
    write_config_atomic, write_initial_config)


VENUE = {
    "version": "0.3",
    "cameras": [{
        "id": "old-cam", "enabled": True,
        "source": "rtsp://a:b@10.0.0.5:554/x", "source_kind": "rtsp",
        "detector": {"engine": "onnx", "model": "models/person-detector.onnx",
                     "classes": ["person"], "conf": 0.2},
        "zones": [],
    }],
    "l3": {"enabled": True, "provider": "cloud",
           "base_url": "https://old.example/v1", "model": "old-model",
           "key_env": "K", "image_upload_consent": True,
           "vision_capable": True, "cloud_max_calls_per_hour": 33,
           "api_key_ref": "cloud-old-cam"},
}


# -- 预填 -------------------------------------------------------------
def test_prefill_never_exposes_secrets():
    """预填数据里绝不能出现密钥或其引用以外的敏感内容。"""
    filled = prefill_from_venue(VENUE)
    text = json.dumps(filled, ensure_ascii=False).lower()
    for banned in ("api_key", "secret", "sk-"):
        assert banned not in text
    # 引用名本身不是密钥，但也不应回显到表单里。
    assert "api_key_ref" not in filled


def test_prefill_keeps_editable_fields():
    filled = prefill_from_venue(VENUE)
    assert filled["camera_id"] == "old-cam"
    assert filled["l3_provider"] == "cloud"
    assert filled["cloud_model"] == "old-model"
    assert filled["cloud_max_hour"] == 33


def test_prefill_empty_for_missing_venue():
    assert prefill_from_venue(None) == {}
    assert prefill_from_venue({}) == {}


# -- 写入语义 ---------------------------------------------------------
def test_exclusive_write_refuses_existing(tmp_path):
    """首次配置路径必须继续拒绝覆盖。"""
    path = tmp_path / "venue.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_initial_config(str(path), VENUE)
    with pytest.raises(FileExistsError):
        write_config_atomic(str(path), VENUE)      # 默认不覆盖


def test_atomic_overwrite_replaces_and_keeps_backup(tmp_path):
    """编辑模式：原子替换并保留上一版为 .bak。"""
    path = tmp_path / "venue.json"
    path.write_text(json.dumps({"old": True}), encoding="utf-8")
    write_config_atomic(str(path), VENUE, overwrite=True)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["l3"]["model"] == "old-model"
    assert path.with_suffix(".json.bak").is_file()
    backup = json.loads(path.with_suffix(".json.bak").read_text(
        encoding="utf-8"))
    assert backup == {"old": True}


def test_atomic_overwrite_leaves_no_temp_files(tmp_path):
    path = tmp_path / "venue.json"
    path.write_text("{}", encoding="utf-8")
    write_config_atomic(str(path), VENUE, overwrite=True)
    leftovers = [p.name for p in tmp_path.iterdir() if ".tmp" in p.name]
    assert leftovers == []


# -- 会话模式 ---------------------------------------------------------
def test_state_defaults_to_first_run_mode(tmp_path):
    state = SetupState(str(tmp_path / "venue.json"), "tok")
    assert state.reconfigure is False
    assert state.existing_venue is None


def test_state_reconfigure_carries_existing(tmp_path):
    state = SetupState(str(tmp_path / "venue.json"), "tok",
                       existing_venue=VENUE, reconfigure=True)
    assert state.reconfigure is True
    assert state.existing_venue == VENUE


def test_mode_payload_prefills_existing_values(tmp_path, monkeypatch):
    """编辑模式下配置模式接口必须带上当前配置，免得用户全部重填。"""
    import urllib.request
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server, _path, base = _serve(tmp_path, reconfigure=True)
    try:
        with urllib.request.urlopen(base + "/api/mode", timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    finally:
        server.shutdown()
        server.server_close()
    assert payload["mode"] == "setup"
    assert payload["reconfigure"] is True
    prefill = payload["prefill"]
    assert prefill["camera_id"] == "old-cam"
    assert prefill["l3_provider"] == "cloud"
    assert prefill["cloud_model"] == "old-model"
    assert prefill["cloud_base_url"] == "https://old.example/v1"
    assert prefill["key_saved"] is True
    # 页面拿到的预填值里仍然没有密钥本身或密钥引用名。
    text = json.dumps(payload, ensure_ascii=False)
    for banned in ("api_key_ref", "sk-", "cloud-old-cam"):
        assert banned not in text


# -- 提交覆盖 ---------------------------------------------------------
def _payload(model="new-model", quota="88"):
    return {
        "camera_id": "old-cam", "source_kind": "rtsp",
        "source": "rtsp://a:b@10.0.0.5:554/x",
        "detector_model": "models/person-detector.onnx",
        "monitor_only": False,
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://api.deepseek.com",
               "model": model, "api_key": "sk-rc-test-1234",
               "vision_capable": True, "image_upload_consent": True,
               "cloud_max_calls_per_hour": quota},
    }


def _serve(tmp_path, *, reconfigure):
    import threading
    from http.server import ThreadingHTTPServer

    from scam.win11_setup import SetupHandler

    path = tmp_path / "venue.json"
    path.write_text(json.dumps(VENUE), encoding="utf-8")
    state = SetupState(str(path), "tok-rc",
                       existing_venue=VENUE if reconfigure else None,
                       reconfigure=reconfigure)

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False

        def __init__(self, st):
            self.state = st
            super().__init__(("127.0.0.1", 0), SetupHandler)
            self.daemon_threads = True

    server = Server(state)
    server.shutdown_on_saved = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, path, "http://%s:%d" % server.server_address[:2]


def _post(base, payload, token="tok-rc"):
    import urllib.error
    import urllib.request
    request = urllib.request.Request(
        base + "/api/setup", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Setup-Token": token},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def test_reconfigure_overwrites_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server, path, base = _serve(tmp_path, reconfigure=True)
    try:
        status, body = _post(base, _payload())
        assert status == 200 and body.get("ok") is True
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["l3"]["model"] == "new-model"
        assert written["l3"]["cloud_max_calls_per_hour"] == 88
        # 密钥依然不落配置。
        assert "sk-rc-test-1234" not in path.read_text(encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()


def test_first_run_still_refuses_to_overwrite(tmp_path, monkeypatch):
    """首次配置模式下，即使文件已存在也必须拒绝，不能悄悄覆盖别人的现场。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    server, path, base = _serve(tmp_path, reconfigure=False)
    try:
        status, _body = _post(base, _payload())
        assert status == 409
        # 原配置未被改动。
        assert json.loads(path.read_text(encoding="utf-8")) == VENUE
    finally:
        server.shutdown()
        server.server_close()
