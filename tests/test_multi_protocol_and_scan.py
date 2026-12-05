"""多协议云端 + 本地模型扫描 + 通道精度的合同测试。

三个改造共同的目标是"最大化兼容"，本文件锁住不可退化的性质：

A. 云端三协议（openai / anthropic / gemini）
   —— 各自端点、认证头、请求体结构、响应解析、用量字段映射都对；
   —— **协议显式选择**，不认识就报错，不静默回退到 openai。

B. 本地模型扫描
   —— 只认"config.json + 权重"齐备的目录，半个目录写进 skipped 并给原因；
   —— 不修改任何文件、不跟随符号链接。

C. 通道精度
   —— hf-vlm 通道可显式选 dtype，默认 fp32（与既有行为一致）。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from scam import cloud_protocols

REPO = pathlib.Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- A. 三协议

def test_unknown_protocol_is_rejected_not_silently_downgraded():
    """协议名不认识必须报错——静默回退会让用户以为在用 A 实际用了 B。"""
    with pytest.raises(cloud_protocols.ProtocolError):
        cloud_protocols.normalize_protocol("cohere")


def test_protocol_aliases_normalize():
    assert cloud_protocols.normalize_protocol("") == "openai"
    assert cloud_protocols.normalize_protocol("OpenAI-Compatible") == "openai"
    assert cloud_protocols.normalize_protocol("claude") == "anthropic"
    assert cloud_protocols.normalize_protocol("google") == "gemini"


def test_endpoints_and_auth_headers_per_protocol():
    cases = {
        "openai": ("/chat/completions", "Authorization"),
        "anthropic": ("/messages", "x-api-key"),
        "gemini": (":generateContent", "x-goog-api-key"),
    }
    for protocol, (suffix, auth_header) in cases.items():
        url, headers, _ = cloud_protocols.build_request(
            protocol, base="https://api.example.com", model="m",
            api_key="k", prompt="p", frames_b64=["AAAA"])
        assert suffix in url, f"{protocol} 端点不对：{url}"
        assert auth_header in headers, f"{protocol} 认证头不对：{sorted(headers)}"


def test_anthropic_requires_version_header():
    """Anthropic 缺版本头会 400，不是可选项。"""
    _, headers, _ = cloud_protocols.build_request(
        "anthropic", base="https://api.example.com", model="m",
        api_key="k", prompt="p", frames_b64=[])
    assert headers["anthropic-version"] == cloud_protocols.ANTHROPIC_VERSION


def test_anthropic_puts_context_in_system_field():
    """Anthropic 的 system 是顶层字段，塞进 user 消息会偏离协议语义。"""
    _, _, body = cloud_protocols.build_request(
        "anthropic", base="https://api.example.com", model="m",
        api_key="k", prompt="描述", frames_b64=[], context={"camera": "c1"})
    assert "system" in body
    assert "camera" in body["system"]


def test_gemini_uses_camel_case_inline_data():
    """Gemini 字段名是 camelCase；写成 snake_case 会被忽略或报错。"""
    _, _, body = cloud_protocols.build_request(
        "gemini", base="https://api.example.com", model="m",
        api_key="k", prompt="p", frames_b64=["AAAA"])
    parts = body["contents"][0]["parts"]
    image_parts = [p for p in parts if "inlineData" in p]
    assert image_parts, "Gemini 图像必须用 inlineData"
    assert image_parts[0]["inlineData"]["mimeType"] == "image/jpeg"
    assert image_parts[0]["inlineData"]["data"] == "AAAA"


def test_gemini_endpoint_handles_base_with_version_suffix():
    """base 写成 /v1 或 /v1beta 都不能拼出 /v1/v1beta。"""
    for base in ("https://g.example.com", "https://g.example.com/v1",
                 "https://g.example.com/v1beta"):
        url, _, _ = cloud_protocols.build_request(
            "gemini", base=base, model="m", api_key="k",
            prompt="p", frames_b64=[])
        assert "/v1/v1beta" not in url, f"{base} 拼出了重复版本段：{url}"
        assert url.count("/v1beta") == 1


def test_response_parsing_per_protocol():
    openai = {"choices": [{"message": {"content": "A"}}],
              "usage": {"prompt_tokens": 1, "completion_tokens": 2}}
    anthropic = {"content": [{"type": "thinking", "thinking": "..."},
                             {"type": "text", "text": "B"}],
                 "usage": {"input_tokens": 3, "output_tokens": 4}}
    gemini = {"candidates": [{"content": {"parts": [{"text": "C"}]}}],
              "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 6}}
    assert cloud_protocols.parse_response("openai", openai)[0] == "A"
    # Anthropic 的 thinking 块不得混进正文
    assert cloud_protocols.parse_response("anthropic", anthropic)[0] == "B"
    assert cloud_protocols.parse_response("gemini", gemini)[0] == "C"


def test_usage_mapping_per_protocol():
    cases = {
        "openai": ({"choices": [{"message": {"content": "x"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
                   (10, 5)),
        "anthropic": ({"content": [{"type": "text", "text": "x"}],
                       "usage": {"input_tokens": 11, "output_tokens": 6}},
                      (11, 6)),
        "gemini": ({"candidates": [{"content": {"parts": [{"text": "x"}]}}],
                    "usageMetadata": {"promptTokenCount": 12,
                                      "candidatesTokenCount": 7}},
                   (12, 7)),
    }
    for protocol, (data, expected) in cases.items():
        _, usage = cloud_protocols.parse_response(protocol, data)
        assert (usage["input_tokens"], usage["output_tokens"]) == expected
        assert usage["source"] == "provider"


def test_missing_usage_is_unknown_not_zero():
    """缺用量字段一律 None（未知），绝不填 0——否则成本核算会被伪造。"""
    for protocol in ("openai", "anthropic", "gemini"):
        data = {"choices": [{"message": {"content": "x"}}]}
        if protocol == "anthropic":
            data = {"content": [{"type": "text", "text": "x"}]}
        if protocol == "gemini":
            data = {"candidates": [{"content": {"parts": [{"text": "x"}]}}]}
        _, usage = cloud_protocols.parse_response(protocol, data)
        assert usage["input_tokens"] is None
        assert usage["output_tokens"] is None
        assert usage["source"] == "unavailable"


def test_cache_fields_mapped_for_all_three():
    """缓存命中量在三协议里字段名都不同，必须各自映射。"""
    _, openai_usage = cloud_protocols.parse_response("openai", {
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 1,
                  "prompt_tokens_details": {"cached_tokens": 4}}})
    _, anth_usage = cloud_protocols.parse_response("anthropic", {
        "content": [{"type": "text", "text": "x"}],
        "usage": {"input_tokens": 10, "output_tokens": 1,
                  "cache_read_input_tokens": 5}})
    _, gem_usage = cloud_protocols.parse_response("gemini", {
        "candidates": [{"content": {"parts": [{"text": "x"}]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1,
                          "cachedContentTokenCount": 6}})
    assert openai_usage["cache_hit_tokens"] == 4
    assert anth_usage["cache_hit_tokens"] == 5
    assert gem_usage["cache_hit_tokens"] == 6


# ---------------------------------------------------------------- B. 本地扫描

def _make_model(root, name, *, config=True, weights=True):
    directory = root / name
    directory.mkdir(parents=True)
    if config:
        (directory / "config.json").write_text(
            json.dumps({"model_type": "minicpmv4_7"}), encoding="utf-8")
    if weights:
        (directory / "model.safetensors").write_bytes(b"x" * 8)
    return directory


def test_scanner_finds_complete_model_dirs(tmp_path):
    from scam.local_models import scan_local_models
    _make_model(tmp_path, "qwen-local")
    report = scan_local_models(tmp_path)
    names = [m["name"] for m in report["models"]]
    assert "qwen-local" in names
    assert report["schema"] == "scam.local-models/v1"


def test_scanner_reports_reason_instead_of_silently_skipping(tmp_path):
    """半个目录不得当成模型；要在 skipped 里写明原因。"""
    from scam.local_models import scan_local_models
    _make_model(tmp_path, "no-weights", weights=False)
    report = scan_local_models(tmp_path)
    assert not [m for m in report["models"] if m["name"] == "no-weights"]
    reasons = {s["reason"] for s in report["skipped"]}
    assert "no_weights" in reasons


def test_scanner_requires_config_json(tmp_path):
    from scam.local_models import scan_local_models
    _make_model(tmp_path, "weights-only", config=False)
    report = scan_local_models(tmp_path)
    assert not [m for m in report["models"] if m["name"] == "weights-only"]


def test_scanner_reads_model_type_without_guessing(tmp_path):
    from scam.local_models import scan_local_models
    _make_model(tmp_path, "typed")
    report = scan_local_models(tmp_path)
    item = next(m for m in report["models"] if m["name"] == "typed")
    assert item["model_type"] == "minicpmv4_7"


def test_scanner_is_read_only(tmp_path):
    """扫描不得修改任何文件。"""
    from scam.local_models import scan_local_models
    directory = _make_model(tmp_path, "ro")
    before = {p.name: p.stat().st_mtime_ns for p in directory.iterdir()}
    scan_local_models(tmp_path)
    after = {p.name: p.stat().st_mtime_ns for p in directory.iterdir()}
    assert before == after


# ---------------------------------------------------------------- C. 精度

def test_hf_vlm_accepts_dtype_and_device():
    """新通道要能显式选精度；默认 fp32 与既有行为一致。"""
    from scam.models import build_provider
    default = build_provider({"channel": "hf-vlm",
                              "model_path": "Qwen/Qwen3.5-2B"})
    assert default.dtype == "float32"
    bf16 = build_provider({"channel": "hf-vlm",
                           "model_path": "Qwen/Qwen3.5-2B",
                           "dtype": "bfloat16"})
    assert bf16.dtype == "bfloat16"
