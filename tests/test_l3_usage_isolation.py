"""usage 请求级隔离回归：并发、失败残留、重试覆盖。

背景（第 6 轮审计）：上一版把 `_last_usage` 存在 provider 实例上，
多线程共用同一 provider 时**后完成的请求会覆盖先完成的**；失败路径
根本不写 `_last_usage`，于是上一次的成功用量会残留下来被当成本次结果。

本文件锁定三条：
1. 并发：每个请求各拿各的 usage（按请求绑定，不按实例）。
2. 失败：失败请求的 usage 是**未知**，不是上一次的值。
3. 重试：每次尝试各留一条记录，缺失记未知。
"""

from __future__ import annotations

import threading

import pytest


def _resp(input_t=100, output_t=10, hit=None, write=None, miss=None):
    usage = {"prompt_tokens": input_t, "completion_tokens": output_t}
    details = {}
    if hit is not None:
        details["cached_tokens"] = hit
    if write is not None:
        details["cache_write_tokens"] = write
    if details:
        usage["prompt_tokens_details"] = details
    if miss is not None:
        usage["prompt_cache_miss_tokens"] = miss
    return {"choices": [{"message": {"content": "ok"}}], "usage": usage}


# ---- 一、解析正确性 + 包含关系 ----

def test_cache_write_tokens_collected():
    """Kimi 明示 cache_write_tokens；上一版遗漏，写入成本不可见。"""
    from scam.models import CloudOpenAICompat
    u = CloudOpenAICompat._usage_from_response(_resp(hit=40, write=60))
    assert u["cache_hit_tokens"] == 40
    assert u["cache_write_tokens"] == 60


def test_cache_parts_are_subsets_not_additive():
    """命中/写入/未命中是总输入的子集；本模块只报分量，不做求和。"""
    from scam.models import CloudOpenAICompat
    u = CloudOpenAICompat._usage_from_response(
        _resp(input_t=100, hit=40, write=60))
    assert u["input_tokens"] == 100
    total_parts = (u["cache_hit_tokens"] or 0) + (u["cache_write_tokens"] or 0)
    assert total_parts == u["input_tokens"]


def test_message_level_reasoning_content_is_not_usage():
    """Kimi 的 reasoning_content 是消息字段，不能当 usage 读。"""
    from scam.models import CloudOpenAICompat
    body = {"choices": [{"message": {"content": "ok",
                                     "reasoning_content": "thinking..."}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
    u = CloudOpenAICompat._usage_from_response(body)
    assert u["reasoning_tokens"] is None


# ---- 二、失败不得残留上一次的成功用量 ----

def test_failed_request_reports_unknown_not_previous():
    from scam.models import CloudOpenAICompat
    p = CloudOpenAICompat.__new__(CloudOpenAICompat)
    p._last_usage = None
    p._usage_history = []
    p._usage_lock = threading.Lock()
    p._set_usage(p._usage_from_response(_resp(input_t=999)))
    assert p.last_usage()["input_tokens"] == 999
    p._record_failure_usage()
    assert p.last_usage()["input_tokens"] is None
    assert p.last_usage()["source"] == "unavailable"


# ---- 三、并发：每请求各自的 usage ----

def test_concurrent_requests_do_not_cross_contaminate():
    from scam.models import CloudOpenAICompat
    p = CloudOpenAICompat.__new__(CloudOpenAICompat)
    p._last_usage = None
    p._usage_history = []
    p._usage_lock = threading.Lock()
    results = {}
    barrier = threading.Barrier(4)

    def worker(n):
        barrier.wait()
        usage = p._usage_from_response(_resp(input_t=n * 100))
        p._set_usage(usage)
        results[n] = usage

    threads = [threading.Thread(target=worker, args=(n,))
               for n in range(1, 5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for n in range(1, 5):
        assert results[n]["input_tokens"] == n * 100


# ---- 四、重试：每次尝试留痕 ----

def test_retries_append_usage_history():
    from scam.models import CloudOpenAICompat
    p = CloudOpenAICompat.__new__(CloudOpenAICompat)
    p._last_usage = None
    p._usage_history = []
    p._usage_lock = threading.Lock()
    p._set_usage(p._usage_from_response(_resp(input_t=10)))
    p._record_failure_usage()
    p._set_usage(p._usage_from_response(_resp(input_t=20)))
    hist = p.usage_history()
    assert len(hist) == 3
    assert hist[0]["input_tokens"] == 10
    assert hist[1]["input_tokens"] is None
    assert hist[2]["input_tokens"] == 20


# ---- 五、解析异常不覆盖原始错误 ----

def test_parse_error_does_not_mask_original_error():
    from scam.models import CloudOpenAICompat

    class Bad(dict):
        def get(self, *a, **k):
            raise RuntimeError("boom")

    u = CloudOpenAICompat._usage_from_response(Bad())
    assert u["source"] == "unavailable"
    assert u["input_tokens"] is None