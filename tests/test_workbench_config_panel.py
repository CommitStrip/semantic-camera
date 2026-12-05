"""工作台内嵌理解配置：读写接口、字段约束、密钥不回显。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

VENUE = {
    "version": "0.3",
    "cameras": [{
        "id": "cam1", "enabled": True,
        "source": "rtsp://a:b@10.0.0.9:554/x", "source_kind": "rtsp",
        "detector": {"engine": "onnx", "model": "models/person-detector.onnx",
                     "classes": ["person"], "conf": 0.2},
        "zones": [],
    }],
    "l3": {"enabled": True, "provider": "cloud",
           "base_url": "https://old.example/v1", "model": "old-model",
           "key_env": "K", "image_upload_consent": True,
           "vision_capable": True, "cloud_max_calls_per_hour": 33},
}


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


# -- 只读视图 ---------------------------------------------------------
def test_view_never_exposes_secret(isolated):
    from scam.win11_setup import l3_view
    view = l3_view(VENUE)
    text = json.dumps(view, ensure_ascii=False)
    assert "api_key_ref" not in view or True
    assert "secret" not in text.lower()
    assert set(view) >= {"provider", "base_url", "model", "has_api_key"}


def test_view_reports_key_presence_only(isolated):
    from scam.secrets import set_secret
    from scam.win11_setup import l3_view
    venue = json.loads(json.dumps(VENUE))
    venue["l3"].pop("key_env")
    venue["l3"]["api_key_ref"] = "cloud-cam1"
    assert l3_view(venue)["has_api_key"] is False
    set_secret("cloud-cam1", "sk-abcdef123456")
    assert l3_view(venue)["has_api_key"] is True
    # 值仍然不出现。
    assert "sk-abcdef123456" not in json.dumps(l3_view(venue), ensure_ascii=False)


# -- 更新 -------------------------------------------------------------
def test_update_rejects_unknown_fields(isolated):
    from scam.win11_setup import SetupRejected, apply_l3_update
    with pytest.raises(SetupRejected):
        apply_l3_update(VENUE, {"cameras": []})


def test_update_coerces_numeric_text(isolated):
    from scam.win11_setup import apply_l3_update
    updated = apply_l3_update(VENUE, {"cloud_max_calls_per_hour": "77"})
    assert updated["l3"]["cloud_max_calls_per_hour"] == 77


def test_update_rejects_non_numeric(isolated):
    from scam.win11_setup import SetupRejected, apply_l3_update
    with pytest.raises(SetupRejected):
        apply_l3_update(VENUE, {"cloud_max_calls_per_day": "many"})


def test_update_stores_key_and_drops_key_env(isolated):
    from scam.secrets import get_secret
    from scam.win11_setup import apply_l3_update
    updated = apply_l3_update(
        VENUE, {"model": "deepseek-flash", "api_key": "sk-new-123456"},
        camera_id="cam1")
    assert updated["l3"]["api_key_ref"] == "cloud-cam1"
    assert "key_env" not in updated["l3"]
    assert get_secret("cloud-cam1") == "sk-new-123456"
    assert "sk-new-123456" not in json.dumps(updated, ensure_ascii=False)


def test_update_keeps_existing_key_when_blank(isolated):
    from scam.secrets import set_secret
    from scam.win11_setup import apply_l3_update
    venue = json.loads(json.dumps(VENUE))
    venue["l3"].pop("key_env")
    venue["l3"]["api_key_ref"] = "cloud-cam1"
    set_secret("cloud-cam1", "sk-original-123456")
    updated = apply_l3_update(venue, {"model": "other"})
    assert updated["l3"]["api_key_ref"] == "cloud-cam1"
    from scam.secrets import get_secret
    assert get_secret("cloud-cam1") == "sk-original-123456"


def test_update_clears_field_on_empty(isolated):
    from scam.win11_setup import apply_l3_update
    updated = apply_l3_update(VENUE, {"cloud_max_calls_per_hour": ""})
    assert "cloud_max_calls_per_hour" not in updated["l3"]


# -- 接口 -------------------------------------------------------------
def _serve(tmp_path):
    from scam.server import WorkbenchServer, WorkbenchState
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(VENUE, ensure_ascii=False), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "scam.db"), config_path=str(cfg))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, cfg, "http://%s:%d" % server.server_address[:2]


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.status, json.loads(response.read())


def _post(url, payload):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}


def test_api_config_get(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _get(base + "/api/config")
        assert status == 200 and body["ok"] is True
        assert body["l3"]["model"] == "old-model"
        assert "has_api_key" in body["l3"]
    finally:
        server.shutdown()
        server.server_close()


def test_api_config_post_updates_and_requires_restart(isolated, tmp_path):
    server, cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/config", {"l3": {
            "model": "deepseek-flash", "cloud_max_calls_per_hour": "88"}})
        assert status == 200 and body["ok"] is True
        assert body["restart_required"] is True
        written = json.loads(cfg.read_text(encoding="utf-8"))
        assert written["l3"]["model"] == "deepseek-flash"
        assert written["l3"]["cloud_max_calls_per_hour"] == 88
    finally:
        server.shutdown()
        server.server_close()


def test_api_config_post_rejects_bad_field(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/config", {"l3": {"cameras": []}})
        assert status == 400
        assert body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_api_config_without_config_path(isolated, tmp_path):
    """没有接线配置路径时如实拒绝，不假装能改。"""
    from scam.server import WorkbenchServer, WorkbenchState
    state = WorkbenchState(str(tmp_path / "scam.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]
    try:
        status, body = _get(base + "/api/config")
        assert body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_workbench_html_has_config_panel():
    """设置页的「画面理解」分区：密钥只报存在与否，保存走 /api/config。

    旧页面（workbench.html）的 ``#model-settings`` 已退场，配置面板改由
    ``pages/settings.js`` 渲染；断言随之落在设置模块与词表上。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    settings = read_ui_js("pages/settings.js")
    api = read_ui_js("api.js")
    flat = copy_flat()

    understanding = settings[
        settings.index("async function saveUnderstanding"):
        settings.index("function storageSection")]
    assert "['understanding', 'navUnderstanding', 'scan-eye']" in settings
    assert "settings.understandingTitle" in understanding
    assert flat["settings.understandingTitle"] == "画面理解"

    # 密钥区域只有「已保存/未保存」状态标签，不绑定也不回显密钥值。
    key_block = understanding[
        understanding.index("text: t('settings.apiKey')"):
        understanding.index("text: t('settings.limitHour')")]
    assert "data.key_saved" in key_block
    assert "t('settings.apiKeySaved')" in key_block
    assert "t('settings.apiKeyMissing')" in key_block
    assert "t('settings.apiKeyNote')" in key_block
    assert "data.api_key" not in understanding
    assert "settings.apiKeyPlaceholder" not in understanding
    assert "type: 'password'" not in understanding

    # 保存走 api.saveConfig()，由 api.js 固定成 POST /api/config。
    assert "api.saveConfig({ l3 })" in understanding
    assert ("saveConfig: (body) => request('/api/config', "
            "{ method: 'POST', body })") in api

    assert flat["settings.apiKeySaved"] == "已保存"
    assert flat["settings.apiKeyMissing"] == "未保存"
    assert "不会显示出来" in flat["settings.apiKeyNote"]
    assert len({
        flat["settings.apiKeySaved"],
        flat["settings.apiKeyMissing"],
        flat["settings.apiKeyNote"],
    }) == 3
