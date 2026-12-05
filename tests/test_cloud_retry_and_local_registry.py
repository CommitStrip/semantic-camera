"""重试退避、URL 图像、本地登记簿的合同测试。

三条都是"最大化兼容"的延伸，锁住不可退化的性质：

1. 重试只针对**已知瞬时**失败（429/5xx/传输层超时）；凭据错、协议错、响应体
   结构错误一律不重试——后者重发等于重复计费。
2. 图片既能内联 base64 也能给 https 地址，三协议各自的字段形式正确；两者混用
   被拒绝（会重复计费）。
3. 本机模型可登记为可选：只写登记簿、不搬文件；同名冲突拒绝而非静默覆盖；
   注销不删模型文件。
"""

from __future__ import annotations

import json
import os

import pytest

from scam import cloud_retry


# ---------------------------------------------------------------- 一、重试策略

def test_retryable_statuses_are_whitelist():
    for status in (429, 500, 502, 503, 504):
        assert cloud_retry.is_retryable_status(status), status
    for status in (400, 401, 403, 404, 409, 422, 451):
        assert not cloud_retry.is_retryable_status(status), status


def test_auth_and_bad_request_never_retried():
    """凭据错重试会触发作废策略；4xx 重试永远同样失败。"""
    for status in (400, 401, 403, 404):
        should, delay, reason = cloud_retry.decide(attempt=1, status=status)
        assert should is False
        assert delay == 0.0
        assert reason.startswith("not_retryable")


def test_transport_retry_only_for_recoverable_kinds():
    assert cloud_retry.decide(attempt=1, transport_detail="TimeoutError")[0] is True
    assert cloud_retry.decide(
        attempt=1, transport_detail="ConnectionResetError")[0] is True
    # DNS 解析失败：域名错了，重试不会让它变对
    assert cloud_retry.decide(attempt=1, transport_detail="gaierror")[0] is False


def test_attempts_are_capped():
    should, _, reason = cloud_retry.decide(attempt=3, max_attempts=3, status=503)
    assert should is False
    assert reason == "attempts_exhausted"


def test_retry_after_is_honored_but_capped():
    """服务端建议的等待要采纳，但不接受"等几小时"。"""
    assert cloud_retry.retry_after_seconds({"Retry-After": "2"}, cap=30) == 2.0
    assert cloud_retry.retry_after_seconds({"Retry-After": "99999"}, cap=30) == 30.0
    assert cloud_retry.retry_after_seconds({"Retry-After": "soon"}, cap=30) is None
    assert cloud_retry.retry_after_seconds({}, cap=30) is None


def test_backoff_grows_and_is_bounded():
    first = cloud_retry.backoff_delay(1, base=1.0, cap=8.0, jitter=False)
    third = cloud_retry.backoff_delay(3, base=1.0, cap=8.0, jitter=False)
    assert first < third
    assert cloud_retry.backoff_delay(10, base=1.0, cap=8.0, jitter=False) == 8.0


def test_jitter_keeps_delay_within_bounds():
    for _ in range(20):
        delay = cloud_retry.backoff_delay(2, base=1.0, cap=8.0, jitter=True)
        assert 1.0 <= delay <= 2.0


# ---------------------------------------------------------------- 二、URL 图像

def _body(protocol, **kwargs):
    from scam.cloud_protocols import build_request
    _, _, body = build_request(protocol, base="https://api.example.com",
                               model="m", api_key="k", prompt="p",
                               **kwargs)
    return body


def test_url_images_use_correct_field_per_protocol():
    urls = ["https://cdn.example.com/f.jpg"]
    openai = json.dumps(_body("openai", frames_b64=[], frames_url=urls))
    anth = json.dumps(_body("anthropic", frames_b64=[], frames_url=urls))
    gem = json.dumps(_body("gemini", frames_b64=[], frames_url=urls))
    assert "cdn.example.com" in openai
    # Anthropic 的 URL 图像是 source.type=url
    assert '"url"' in anth and "cdn.example.com" in anth
    # Gemini 的外部图片用 fileData（不是 inlineData）
    assert "fileData" in gem and "cdn.example.com" in gem


def test_mixing_base64_and_url_is_rejected():
    """混用会把同一张图发两遍，重复计费。"""
    from scam.cloud_protocols import ProtocolError, build_request
    with pytest.raises(ProtocolError):
        build_request("openai", base="https://x", model="m", api_key="k",
                      prompt="p", frames_b64=["AAAA"],
                      frames_url=["https://cdn.example.com/f.jpg"])


def test_non_http_image_url_is_rejected():
    from scam.cloud_protocols import ProtocolError, build_request
    with pytest.raises(ProtocolError):
        build_request("openai", base="https://x", model="m", api_key="k",
                      prompt="p", frames_b64=[], frames_url=["file:///etc/passwd"])


# ---------------------------------------------------------------- 三、本地登记

def _model_dir(root, name, model_type="qwen3_5"):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "config.json").write_text(
        json.dumps({"model_type": model_type}), encoding="utf-8")
    (directory / "model.safetensors").write_bytes(b"x" * 8)
    return directory


def test_register_then_list(tmp_path):
    from scam import local_model_registry as reg
    directory = _model_dir(tmp_path, "mine")
    item = reg.register(tmp_path, "mine", directory)
    assert item["model_type"] == "qwen3_5"
    assert "mine" in reg.load(tmp_path)


def test_registration_rejects_non_model_dir(tmp_path):
    from scam import local_model_registry as reg
    empty = tmp_path / "not-a-model"
    empty.mkdir()
    with pytest.raises(ValueError):
        reg.register(tmp_path, "bad", empty)


def test_registration_rejects_path_separator_in_name(tmp_path):
    from scam import local_model_registry as reg
    directory = _model_dir(tmp_path, "ok")
    with pytest.raises(ValueError):
        reg.register(tmp_path, "../evil", directory)


def test_same_name_different_path_is_refused_not_overwritten(tmp_path):
    """静默覆盖会让用户以为在用 A，实际换成了 B。"""
    from scam import local_model_registry as reg
    first = _model_dir(tmp_path, "a")
    second = _model_dir(tmp_path, "b")
    reg.register(tmp_path, "shared", first)
    with pytest.raises(ValueError):
        reg.register(tmp_path, "shared", second)
    assert reg.load(tmp_path)["shared"]["path"] == str(first.resolve())


def test_unregister_does_not_delete_model_files(tmp_path):
    from scam import local_model_registry as reg
    directory = _model_dir(tmp_path, "keep")
    reg.register(tmp_path, "keep", directory)
    assert reg.unregister(tmp_path, "keep") is not None
    assert not reg.load(tmp_path)
    # 模型文件必须还在——删数据要用户显式操作
    assert (directory / "model.safetensors").is_file()


def test_registry_file_is_atomic_json(tmp_path):
    from scam import local_model_registry as reg
    directory = _model_dir(tmp_path, "atomic")
    reg.register(tmp_path, "atomic", directory)
    raw = (tmp_path / reg.REGISTRY_FILENAME).read_text(encoding="utf-8")
    data = json.loads(raw)   # 必须是完整可解析的 JSON
    assert data["schema"] == reg.SCHEMA
    assert "atomic" in data["models"]
