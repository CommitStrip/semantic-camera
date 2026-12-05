"""请求结果与 usage 的直接绑定回归（第 7 轮收口）。

背景：上一轮把 usage 存在 provider 的 `_last_usage` 上并加了锁。加锁只解决
"写入不撕裂"，**不解决"读到的不是我这次请求的"**——并发时后完成的请求会
覆盖 `_last_usage`，先完成的调用方随后读到别人的用量。

正确做法：usage 必须**随本次调用的返回值一起返回**，调用方不再二次读共享态。

本文件锁定：
1. 返回结果自带 usage（请求级绑定），并发交错不串。
2. 失败调用的 usage 是未知，且不残留上一次成功值。
3. **已收到响应但解析失败**时，保留该响应里真实的 usage（不是未知）。
4. 重试各次独立留痕。
"""

from __future__ import annotations

import threading

import pytest


def _resp(prompt_t=100, completion_t=10, hit=None, write=None):
    usage = {"prompt_tokens": prompt_t, "completion_tokens": completion_t}
    details = {}
    if hit is not None:
        details["cached_tokens"] = hit
    if write is not None:
        details["cache_write_tokens"] = write
    if details:
        usage["prompt_tokens_details"] = details
    return {"choices": [{"message": {"content": "ok"}}], "usage": usage}


def _provider():
    """不走网络的最小 provider：只装配 usage 相关状态。"""
    from scam.models import CloudOpenAICompat
    p = CloudOpenAICompat.__new__(CloudOpenAICompat)
    p._last_usage = None
    p._usage_history = []
    p._usage_lock = threading.Lock()
    p.model = "deepseek-flash"
    return p


# ---- 一、结果自带 usage（请求级绑定）----

def test_result_carries_its_own_usage():
    """_complete 必须把 usage 与 message 一起返回。"""
    p = _provider()
    message, usage = p._parse_response(_resp(prompt_t=321))
    assert message["content"] == "ok"
    assert usage["input_tokens"] == 321


def test_concurrent_calls_get_their_own_usage():
    """并发交错：每个调用方拿到的是自己的 usage，不是共享 last。"""
    p = _provider()
    results = {}
    barrier = threading.Barrier(6)

    def worker(n):
        barrier.wait()
        message, usage = p._parse_response(_resp(prompt_t=n * 1000))
        # 故意在"拿到结果之后"再等一会儿，制造共享 last 被覆盖的窗口
        threading.Event().wait(0.01)
        results[n] = usage["input_tokens"]

    threads = [threading.Thread(target=worker, args=(n,))
               for n in range(1, 7)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for n in range(1, 7):
        assert results[n] == n * 1000, (n, results[n])


# ---- 二、失败不残留 ----

def test_failed_call_reports_unknown():
    p = _provider()
    p._set_usage(p._usage_from_response(_resp(prompt_t=777)))
    assert p.last_usage()["input_tokens"] == 777
    p._record_failure_usage()
    assert p.last_usage()["input_tokens"] is None


# ---- 三、已收到响应但解析失败：保留真实 usage ----

def test_usage_survives_message_parse_failure():
    """响应体拿到了、usage 也在，只是 message 结构不对——
    这时用量已经真实产生，必须保留而不是记未知。"""
    p = _provider()
    body = {"usage": {"prompt_tokens": 654, "completion_tokens": 32},
            "choices": []}   # 没有 message
    usage = p._usage_from_response(body)
    with pytest.raises(Exception) as info:
        p._parse_response(body)
    # 异常必须带上已发生用量的 usage，而不是丢成 None
    carried = getattr(info.value, "usage", None)
    assert carried is not None, "失败异常必须携带已收到的真实 usage"
    assert carried["input_tokens"] == 654


# ---- 四、重试各次留痕 ----

def test_retry_history_keeps_each_attempt():
    p = _provider()
    p._set_usage(p._usage_from_response(_resp(prompt_t=10)))
    p._record_failure_usage()
    p._set_usage(p._usage_from_response(_resp(prompt_t=20)))
    hist = p.usage_history()
    assert [h["input_tokens"] for h in hist] == [10, None, 20]


# ---- 五、last_usage 不再被当作请求级接口 ----

def test_last_usage_is_documented_as_shared():
    """last_usage 保留但明确是共享态；请求级请用返回值。"""
    p = _provider()
    doc = (p.last_usage.__doc__ or "")
    assert "共享" in doc or "shared" in doc.lower(), (
        "last_usage 的 docstring 必须说明它是共享态、不保证属于调用方")