"""云端 API 配置体验：密钥存储、服务商预设、向导落库。

这些测试锁定的都是"用户能不能配得成"这件事——
此前密钥只能靠环境变量提供，配置界面里让用户填环境变量名，
普通用户根本配不出来。
"""

from __future__ import annotations

import json

import pytest


@pytest.fixture()
def isolated_secrets(tmp_path, monkeypatch):
    """把密钥目录指向临时目录，避免碰到真实用户数据。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


def test_secret_roundtrip(isolated_secrets):
    from scam.secrets import delete_secret, get_secret, has_secret, set_secret
    assert set_secret("cloud-cam1", "sk-test-abcdef123456") is True
    assert has_secret("cloud-cam1") is True
    assert get_secret("cloud-cam1") == "sk-test-abcdef123456"
    assert delete_secret("cloud-cam1") is True
    assert has_secret("cloud-cam1") is False


def test_secret_file_is_separate_from_venue(isolated_secrets):
    """密钥文件必须独立存放，便于档案被复制/分享时不带走密钥。"""
    from scam.secrets import secrets_path, set_secret
    set_secret("cloud-cam1", "sk-test-abcdef123456")
    path = secrets_path()
    assert path.is_file()
    assert "secrets.json" in str(path)


def test_secret_rejects_invalid_ref(isolated_secrets):
    from scam.secrets import set_secret
    assert set_secret("../escape", "x") is False
    assert set_secret("", "x") is False
    assert set_secret("ok-name", "") is False
    assert set_secret("ok-name", "has\x01control") is False


def test_mask_never_reveals_full_secret(isolated_secrets):
    from scam.secrets import mask
    masked = mask("sk-test-abcdef123456")
    assert "sk-test-abcdef" not in masked
    assert masked.startswith("********")


def test_l3_accepts_api_key_ref():
    from scam.config import validate_l3_config
    cfg = {"enabled": True, "provider": "cloud",
           "base_url": "https://api.example.com/v1", "model": "m",
           "image_upload_consent": True, "vision_capable": True,
           "api_key_ref": "cloud-cam1"}
    assert validate_l3_config(cfg) == []


def test_l3_still_rejects_literal_secret():
    """密钥字面值绝不允许进配置——这条约束不能因为好用而放弃。"""
    from scam.config import validate_l3_config
    cfg = {"enabled": True, "provider": "cloud",
           "base_url": "https://api.example.com/v1", "model": "m",
           "image_upload_consent": True, "vision_capable": True,
           "api_key": "sk-should-not-be-here"}
    assert validate_l3_config(cfg) != []


def test_l3_requires_some_key_source():
    from scam.config import validate_l3_config
    cfg = {"enabled": True, "provider": "cloud",
           "base_url": "https://api.example.com/v1", "model": "m",
           "image_upload_consent": True, "vision_capable": True}
    assert validate_l3_config(cfg) != []


def test_l3_key_env_still_supported():
    """既有部署用环境变量，必须继续可用。"""
    from scam.config import validate_l3_config
    cfg = {"enabled": True, "provider": "cloud",
           "base_url": "https://api.example.com/v1", "model": "m",
           "image_upload_consent": True, "vision_capable": True,
           "key_env": "MY_API_KEY"}
    assert validate_l3_config(cfg) == []


def test_presets_have_required_fields():
    from scam.cloud_presets import public_presets
    presets = public_presets()
    assert len(presets) >= 4
    for item in presets:
        assert set(item) >= {"id", "label", "base_url", "model", "note"}
    ids = [item["id"] for item in presets]
    assert len(ids) == len(set(ids)), "预设 id 必须唯一"
    # 至少要有自定义入口，否则无法接入未预置的服务商。
    assert "custom" in ids


def test_preset_by_id():
    from scam.cloud_presets import preset_by_id
    item = preset_by_id("dashscope")
    assert item is not None and item["base_url"].startswith("https://")
    assert preset_by_id("nope") is None


def test_probe_rejects_incomplete_input():
    from scam.cloud_presets import probe
    assert probe("", "m", "k")["ok"] is False
    assert probe("https://x/v1", "", "k")["ok"] is False
    assert probe("https://x/v1", "m", "")["ok"] is False


def test_wizard_stores_key_as_reference(tmp_path, isolated_secrets):
    """向导收到的密钥要落进本机密钥存储，档案里只出现引用名。"""
    from scam.secrets import get_secret
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue({
        "camera_id": "cam1",
        "source_kind": "rtsp",
        "source": "rtsp://user:pass@10.0.0.2:554/Streaming/Channels/101",
        "detector_model": "",
        "monitor_only": True,
        "l3": {
            "enabled": True,
            "provider": "cloud",
            "base_url": "https://api.example.com/v1",
            "model": "vision-model",
            "api_key": "sk-from-ui-123456",
            "image_upload_consent": True,
            "vision_capable": True,
        },
    })
    l3 = venue["l3"]
    assert "api_key" not in l3, "密钥字面值绝不能写进场所档案"
    assert l3.get("api_key_ref"), "必须留下引用名"
    assert get_secret(l3["api_key_ref"]) == "sk-from-ui-123456"
    # 整个档案序列化后都不能出现密钥内容。
    assert "sk-from-ui-123456" not in json.dumps(venue, ensure_ascii=False)


def test_setup_ui_has_preset_and_key_input():
    """配置模式的理解步骤必须让用户选服务商、直接填密钥。"""
    from tests.ui_assets import read_ui_js
    source = read_ui_js("pages/setup.js")
    assert "setup-cloud-provider" in source, "缺少服务商选择"
    assert "setup-cloud-key" in source, "缺少密钥输入框"
    assert "type: 'password'" in source, "密钥输入框必须是密码类型"
    assert "setup.cloudKeyNote" in source, "必须写明密钥只保存在本机"

#: 公网 IP 字面值：绕开本机 DNS，隔离验证"密钥解析"本身。
#: 用域名会让测试依赖本机 DNS（本机代理劫持会解析成内网地址而被拒）。
PUBLIC_BASE = "https://1.1.1.1/v1"


def test_provider_resolves_key_from_secret_store(isolated_secrets):
    """界面填的密钥经本机密钥存储后必须能被 provider 取到。"""
    from scam.models import CloudOpenAICompat
    from scam.secrets import set_secret
    set_secret("cloud-cam1", "sk-test-abcdef123456")
    provider = CloudOpenAICompat(PUBLIC_BASE, "m", "cloud-cam1")
    assert provider.key == "sk-test-abcdef123456"


def test_provider_accepts_explicit_key():
    from scam.models import CloudOpenAICompat
    provider = CloudOpenAICompat(PUBLIC_BASE, "m", "unused",
                                 api_key="sk-direct-999")
    assert provider.key == "sk-direct-999"


def test_provider_falls_back_to_env(isolated_secrets, monkeypatch):
    """既有部署用环境变量，必须继续可用。"""
    from scam.models import CloudOpenAICompat
    monkeypatch.setenv("MY_TEST_ENV", "sk-from-env-777")
    provider = CloudOpenAICompat(PUBLIC_BASE, "m", "MY_TEST_ENV")
    assert provider.key == "sk-from-env-777"


def test_provider_rejects_missing_key(isolated_secrets):
    from scam.models import CloudOpenAICompat
    with pytest.raises(ValueError):
        CloudOpenAICompat(PUBLIC_BASE, "m", "NO_SUCH_KEY_ANYWHERE")


def test_provider_rejects_plain_http():
    """云端通道必须 https——这条安全约束不能因为配置方便而放松。"""
    from scam.models import CloudOpenAICompat
    with pytest.raises(ValueError):
        CloudOpenAICompat("http://1.1.1.1/v1", "m", "x", api_key="k")


def test_provider_rejects_url_credentials():
    from scam.models import CloudOpenAICompat
    with pytest.raises(ValueError):
        CloudOpenAICompat("https://user:pass@1.1.1.1/v1", "m", "x",
                          api_key="k")


def test_build_provider_passes_key_ref(isolated_secrets):
    """测试密钥只写进临时目录，绝不写进用户真实的密钥文件。"""
    from scam.models import build_provider
    from scam.secrets import set_secret
    set_secret("cloud-cam1", "sk-test-abcdef123456")
    provider = build_provider({"channel": "cloud", "base": PUBLIC_BASE,
                               "model": "m", "api_key_ref": "cloud-cam1"})
    assert provider is not None
    assert provider.key == "sk-test-abcdef123456"

def _start_setup_server(tmp_path):
    """起一个真实的本机设置服务，用于端点级测试。"""
    import threading

    from scam.win11_setup import SetupServer, SetupState
    state = SetupState(str(tmp_path / "venue.json"), "tok-test")
    server = SetupServer(state)
    server.shutdown_on_saved = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, "http://%s:%d" % (host, port)


def _post(base, path, payload, token="tok-test"):
    import json as _json
    import urllib.error
    import urllib.request
    request = urllib.request.Request(
        base + path,
        data=_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Setup-Token": token},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, _json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, _json.loads(body)
        except ValueError:
            return exc.code, {}


def test_unknown_post_route_is_404(tmp_path):
    server, base = _start_setup_server(tmp_path)
    try:
        status, _body = _post(base, "/api/other", {})
        assert status == 404
    finally:
        server.shutdown()
        server.server_close()


def test_probe_reason_is_readable(tmp_path):
    """失败原因必须是给人看的中文，不是异常类型名。"""
    from scam.cloud_presets import probe
    result = probe("", "m", "k")
    assert result["ok"] is False
    assert "API 前缀" in result["reason"]

def test_presets_declare_verification_date():
    """预设必须声明核对日期：模型名会变，"可能过时"要让用户看得见。"""
    import re

    from scam.cloud_presets import VERIFIED_AT
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", VERIFIED_AT)


def test_presets_carry_source_links():
    """除自定义外，每个预设都要能追溯到官方文档。"""
    from scam.cloud_presets import public_presets
    for item in public_presets():
        if item["id"] == "custom":
            continue
        assert item.get("source", "").startswith("https://"), (
            "%s 缺少官方文档链接" % (item["id"],))


def test_preset_models_are_not_stale():
    """回归守卫：这些是被用户指出过的过时模型名，不得再出现。"""
    from scam.cloud_presets import public_presets
    models = " ".join(item["model"] for item in public_presets()).lower()
    for stale in ("glm-4v", "gpt-4o", "moonshot-v1-8k-vision",
                  "doubao-vision-pro-32k", "qwen-vl-max"):
        assert stale not in models, "预设里仍残留过时模型 %s" % (stale,)


def test_setup_mode_payload_shows_verification_date():
    """接口与界面都必须把核对日期显示出来，不能只写在代码注释里。"""
    from scam.cloud_presets import VERIFIED_AT
    from scam.win11_setup import SetupState, setup_mode_payload
    from tests.ui_assets import copy_flat, read_ui_js
    payload = setup_mode_payload(SetupState("unused", "token"))
    assert payload["preset_verified_at"] == VERIFIED_AT
    source = read_ui_js("pages/setup.js")
    assert "preset_verified_at" in source
    assert "{date}" in copy_flat()["setup.cloudNote"]

def test_every_preset_declares_vision_status():
    """每个预设都必须声明视觉能力状态，不允许含糊。"""
    from scam.cloud_presets import public_presets
    for item in public_presets():
        assert item.get("vision") in ("confirmed", "unverified"), (
            "%s 未声明 vision 状态" % (item["id"],))


def test_zhipu_preset_uses_vision_model_not_text_model():
    """回归守卫：glm-5.3 本身是文本模型，无法识图；必须用视觉型号。"""
    from scam.cloud_presets import preset_by_id
    item = preset_by_id("zhipu")
    assert item["model"] != "glm-5.3", "不能预填纯文本模型"
    assert "flash" in item["model"], "视觉型号带 flash 后缀"
    assert item["vision"] == "confirmed"



def test_probe_success_implies_vision_ok():
    """连通性测试本身带图片：成功即证明模型能识图。"""
    import inspect

    from scam.cloud_presets import probe
    source = inspect.getsource(probe)
    assert "vision_ok" in source
    # 请求里必须真的带图片，否则"证明视觉能力"无从谈起。
    assert "image_url" in source


def test_setup_ui_warns_about_unverified_vision():
    """未核实视觉能力的服务商必须有一句可见提示。"""
    from tests.ui_assets import copy_flat, read_ui_js
    source = read_ui_js("pages/setup.js")
    assert "setup.cloudUnverified" in source
    assert "unverified" in source
    assert "尚未核实" in copy_flat()["setup.cloudUnverified"]

def test_deepseek_preset_is_first_and_vision_confirmed():
    """用户指定的首选：V4.1-Flash-1017，官方声明支持图像理解。"""
    from scam.cloud_presets import public_presets
    first = public_presets()[0]
    assert first["id"] == "deepseek"
    assert first["model"] == "deepseek-flash"
    assert first["vision"] == "confirmed"
    assert first["base_url"].startswith("https://api.deepseek.com")


def test_deepseek_preset_avoids_non_vision_variant():
    """同系列 v4-pro 不支持图像理解，绝不能被预填。"""
    from scam.cloud_presets import preset_by_id
    item = preset_by_id("deepseek")
    assert "pro" not in item["model"], "预填了不支持图像理解的型号"


def test_all_named_presets_claim_confirmed_vision():
    """除自定义外，预置型号都必须是已核实支持图片的。"""
    from scam.cloud_presets import public_presets
    for item in public_presets():
        if item["id"] == "custom":
            continue
        assert item["vision"] == "confirmed", (
            "%s 预填了未核实视觉能力的型号" % (item["id"],))

def test_setup_ui_applies_preset_when_cloud_is_selected():
    """选中云端时不能只选了服务商、前缀与模型还是空的。"""
    from tests.ui_assets import read_ui_js
    source = read_ui_js("pages/setup.js")
    assert "function applyPreset(" in source
    assert "applyPreset(presetList()[0].id)" in source
    assert "cloudBase = preset.base_url" in source
    assert "cloudModel = preset.model" in source

# -- 本地回退与调用上限（界面 → 配置）-------------------------------
def _cloud_payload(extra_l3=None):
    l3 = {
        "enabled": True,
        "provider": "cloud",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "api_key": "sk-test-1234567890",
        "image_upload_consent": True,
        "vision_capable": True,
    }
    if extra_l3:
        l3.update(extra_l3)
    return {
        "camera_id": "cam1",
        "source_kind": "rtsp",
        "source": "rtsp://user:pass@10.0.0.2:554/x",
        "detector_model": "",
        "monitor_only": True,
        "l3": l3,
    }


def test_wizard_saves_fallback_model_path(isolated_secrets):
    """云端配置必须能保存本地回退模型，否则回退后端永远构建不出来。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_cloud_payload(
        {"model_path": "D:/models/local-vlm"}))
    assert venue["l3"]["model_path"] == "D:/models/local-vlm"


def test_wizard_coerces_quota_text_to_int(isolated_secrets):
    """界面传的是文本，落库必须是整数，否则校验会拒绝。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_cloud_payload(
        {"cloud_max_calls_per_hour": "120",
         "cloud_max_calls_per_day": "2000"}))
    assert venue["l3"]["cloud_max_calls_per_hour"] == 120
    assert venue["l3"]["cloud_max_calls_per_day"] == 2000


def test_wizard_drops_empty_quota(isolated_secrets):
    """留空表示不限，不能写成 0 或空字符串。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue(_cloud_payload(
        {"cloud_max_calls_per_hour": "",
         "cloud_max_calls_per_day": ""}))
    assert "cloud_max_calls_per_hour" not in venue["l3"]
    assert "cloud_max_calls_per_day" not in venue["l3"]


def test_wizard_rejects_non_numeric_quota(isolated_secrets):
    from scam.win11_setup import SetupRejected, build_initial_venue
    with pytest.raises(SetupRejected):
        build_initial_venue(_cloud_payload(
            {"cloud_max_calls_per_hour": "abc"}))


def test_setup_ui_has_fallback_and_quota_fields():
    from tests.ui_assets import read_ui_js
    source = read_ui_js("pages/setup.js")
    assert "setup-cloud-fallback" in source
    assert "setup-cloud-max-hour" in source
    assert "setup-cloud-max-day" in source
    assert "cloudFallback" in source
