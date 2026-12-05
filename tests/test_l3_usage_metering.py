"""usage 逐调用计量回归：服务端用量必须被采集，且未知与零严格区分。

背景（2026-11-16 审计）：全库 grep prompt_tokens / completion_tokens / usage
除磁盘用量外**没有任何命中**——云端返回的 usage 从未被读取，导致"估算 token"
与"实际计费 token"无法区分。本地模型没有服务端 usage，必须记 unknown 而不是 0。

纪律：
- 服务端给了什么就记什么；没给的字段记 None（未知），**绝不记 0**。
- 估算值单独放在 *_est 字段，不能与实测混在同一个键里。
"""

from __future__ import annotations

import json

import pytest


# ---- 一、本地模型：没有服务端 usage ----------------------------------------

def test_local_usage_is_unknown_not_zero():
    from scam.models import LocalTransformers
    # 本地类不依赖真模型即可暴露 usage 接口
    assert hasattr(LocalTransformers, "last_usage")
    # 未调用过 → 全 None
    class _P(LocalTransformers):
        def __init__(self):  # 跳过真实加载
            self._last_usage = None
    p = _P()
    usage = p.last_usage()
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None
    assert usage["cache_hit_tokens"] is None
    assert usage["source"] == "unavailable"


# ---- 二、云端：从响应体解析 usage -----------------------------------------

def test_cloud_usage_parsed_from_openai_shape():
    from scam.models import CloudOpenAICompat
    body = {"usage": {"prompt_tokens": 1234, "completion_tokens": 56,
                      "prompt_cache_hit_tokens": 1000,
                      "prompt_cache_miss_tokens": 234}}
    usage = CloudOpenAICompat._usage_from_response(body)
    assert usage["input_tokens"] == 1234
    assert usage["output_tokens"] == 56
    assert usage["cache_hit_tokens"] == 1000
    assert usage["cache_miss_tokens"] == 234
    assert usage["source"] == "provider"


def test_cloud_usage_without_usage_field_is_unknown():
    """服务端没给 usage → 未知，不是 0。"""
    from scam.models import CloudOpenAICompat
    usage = CloudOpenAICompat._usage_from_response({"choices": []})
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None
    assert usage["source"] == "unavailable"


def test_cloud_usage_partial_fields_keep_none():
    """只给部分字段时，缺的仍是 None，不能补 0。"""
    from scam.models import CloudOpenAICompat
    body = {"usage": {"prompt_tokens": 10}}
    usage = CloudOpenAICompat._usage_from_response(body)
    assert usage["input_tokens"] == 10
    assert usage["output_tokens"] is None
    assert usage["cache_hit_tokens"] is None


def test_cloud_usage_ignores_non_numeric():
    from scam.models import CloudOpenAICompat
    body = {"usage": {"prompt_tokens": "abc", "completion_tokens": None}}
    usage = CloudOpenAICompat._usage_from_response(body)
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None


# ---- 三、估算与实测分开 ----------------------------------------------------

def test_estimate_never_mixed_into_measured():
    from scam.models import CloudOpenAICompat
    body = {"usage": {"prompt_tokens": 100, "completion_tokens": 5}}
    usage = CloudOpenAICompat._usage_from_response(body)
    # 实测字段只由服务端填；估算另有 *_est 键，且此处不应存在实测以外的值
    assert "input_tokens_est" not in usage
    assert usage["input_tokens"] == 100


# ---- 四、后端把 usage 透出 -------------------------------------------------

def test_backend_last_usage_available():
    from scam.win11_l3_backend import LocalTransformersL3Backend
    # 后端必须提供 last_usage() 供探针/记录读取
    assert hasattr(LocalTransformersL3Backend, "last_usage")


# ---- 五、云端后端同样透出 --------------------------------------------------

def test_cloud_backend_last_usage_available():
    from scam.cloud_l3 import CloudVisionBackend
    assert hasattr(CloudVisionBackend, "last_usage")
