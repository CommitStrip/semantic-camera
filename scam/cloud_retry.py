"""云端请求的重试与退避策略（纯策略，不做 IO）。

为什么单独一个模块
------------------
重试逻辑一旦和网络代码混在一起就没法测：要么真的去打接口，要么靠 sleep 把
测试拖慢。这里只回答一个纯函数问题——**这次失败该不该重试、等多久**——
调用方负责 sleep 与真正重发。于是策略可以被穷举测试，而不用碰网络。

什么该重试（白名单，不是黑名单）
--------------------------------
只重试**已知瞬时**的两类：

* HTTP 429 限流；
* HTTP 5xx 服务端故障；
* 传输层超时 / 连接被重置。

其余一律不重试：401/403（凭据错，重试只会触发作废策略）、404（端点写成
错的，重试无用）、400（请求体不合协议，重试永远同样失败）、以及**任何
响应体结构错误**——那说明服务端已经答复了，重发等于重复计费。

尊重服务端建议
--------------
``Retry-After`` 存在时用它，但**封顶**：服务端偶尔会给出几小时的等待，
命令行里那样等等于挂死。封顶值可配置。
"""

from __future__ import annotations

import random

#: 默认可重试的状态码（429 + 5xx）
RETRYABLE_STATUS = (429, 500, 502, 503, 504)

#: 默认最大尝试次数（含首次）
DEFAULT_MAX_ATTEMPTS = 3

#: 首次退避秒数与上限（指数退避，带抖动）
DEFAULT_BASE_DELAY = 0.5
DEFAULT_MAX_DELAY = 8.0

#: 服务端 Retry-After 的封顶秒数：不接受"等几小时"这种建议
DEFAULT_RETRY_AFTER_CAP = 30.0


def is_retryable_status(status):
    """状态码是否属于可重试集合。"""
    if not isinstance(status, int) or isinstance(status, bool):
        return False
    return status in RETRYABLE_STATUS


def is_retryable_transport(detail):
    """传输层失败是否可重试。

    ``detail`` 是错误类型名（调用方已归一）。只认"连接层面可能恢复"的几种；
    DNS 解析失败（gaierror）不重试——域名错了，重试不会让它变对。
    """
    text = str(detail or "").lower()
    if not text:
        return False
    for token in ("timeout", "timedout", "connectionreset", "connectionaborted",
                  "remotedisconnected", "connectionerror", "eof"):
        if token in text:
            return True
    return False


def retry_after_seconds(headers, cap=DEFAULT_RETRY_AFTER_CAP):
    """从响应头取 Retry-After（秒）。返回 None 表示没有可用值。

    只接受纯数字形式（HTTP-date 形式罕见，且换算会引入时区歧义；拿不到
    就退回指数退避）。
    """
    if not headers:
        return None
    try:
        raw = None
        for key in ("Retry-After", "retry-after"):
            raw = headers.get(key)
            if raw is not None:
                break
    except Exception:  # noqa: BLE001 - 头部对象形态各异，取不到就当没有
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    value = float(int(text))
    if cap is not None and cap > 0:
        value = min(value, float(cap))
    return max(0.0, value)


def backoff_delay(attempt, *, base=DEFAULT_BASE_DELAY, cap=DEFAULT_MAX_DELAY,
                  jitter=True):
    """第 attempt 次失败后的等待秒数（attempt 从 1 开始）。

    指数退避 + 抖动：固定间隔会让并发客户端同步重试，把限流的服务端压得
    更狠。抖动使重试散开。
    """
    index = max(1, int(attempt))
    delay = min(float(cap), float(base) * (2 ** (index - 1)))
    if jitter:
        # 半抖动：取 [delay/2, delay]，既散开又不会退到几乎不等待
        delay = delay * (0.5 + 0.5 * random.random())
    return round(delay, 3)


def decide(*, attempt, max_attempts=DEFAULT_MAX_ATTEMPTS, status=None,
           transport_detail=None, headers=None, base=DEFAULT_BASE_DELAY,
           cap=DEFAULT_MAX_DELAY, retry_after_cap=DEFAULT_RETRY_AFTER_CAP):
    """判断本次失败后是否重试，以及等多久。

    返回 ``(should_retry, delay_seconds, reason)``。

    ``reason`` 是给日志与用户看的**依据**（``rate_limited`` / ``server_error`` /
    ``transport_transient`` / ``attempts_exhausted`` / ``not_retryable:<code>``），
    这样"为什么不重试"不必靠猜。
    """
    if attempt >= max_attempts:
        return False, 0.0, "attempts_exhausted"

    if status is not None:
        if not is_retryable_status(status):
            return False, 0.0, "not_retryable:%s" % (status,)
        reason = "rate_limited" if status == 429 else "server_error"
        server_hint = retry_after_seconds(headers, retry_after_cap)
        delay = server_hint if server_hint is not None else backoff_delay(
            attempt, base=base, cap=cap)
        return True, delay, reason

    if transport_detail is not None:
        if not is_retryable_transport(transport_detail):
            return False, 0.0, "not_retryable_transport:%s" % (transport_detail,)
        return True, backoff_delay(attempt, base=base, cap=cap), \
            "transport_transient"

    return False, 0.0, "no_signal"
