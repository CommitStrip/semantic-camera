"""cloud_errors.py —— 把云端失败归成用户能行动的原因，而不是一串内部码。

云端请求失败时，底层只留下 ``code:status:detail`` 这样的短码。把它直接显示给
用户毫无用处（"cloud_http_error:401"）。这里做唯一一次归一：

- 401 / 403 → 密钥或权限问题（``cloud_auth_failed``）
- 402       → 账户额度用尽（``cloud_quota_exhausted``）
- 429       → 被限流，尽量带 ``retry_after_s``（``cloud_rate_limited``）
- 超时       → ``cloud_timeout``
- 断网/DNS/连接失败 → ``cloud_offline``
- 5xx / 其它云端响应 → ``cloud_server_error``

归一后的结果只含固定原因码、可选的重试秒数和截断后的原始短码，**不含**
请求地址、密钥、请求体或响应正文。界面按原因码取文案，绝不再解析内部字符串。
"""

from __future__ import annotations

import re

AUTH_FAILED = "cloud_auth_failed"
QUOTA_EXHAUSTED = "cloud_quota_exhausted"
RATE_LIMITED = "cloud_rate_limited"
TIMEOUT = "cloud_timeout"
OFFLINE = "cloud_offline"
SERVER_ERROR = "cloud_server_error"

#: 界面可展示的全部原因码（顺序即展示优先级）。
CODES = (AUTH_FAILED, QUOTA_EXHAUSTED, RATE_LIMITED, TIMEOUT, OFFLINE,
         SERVER_ERROR)

_STATUS_RE = re.compile(r"(?<!\d)(4\d\d|5\d\d)(?!\d)")
_RETRY_RE = re.compile(r"retry[-_ ]?after(?:[-_ ]?s)?\s*[=: ]\s*(\d{1,5})",
                       re.IGNORECASE)


def _status_of(text):
    match = _STATUS_RE.search(text)
    if not match:
        return None
    return int(match.group(1))


def _retry_after(text):
    match = _RETRY_RE.search(text)
    if not match:
        return None
    try:
        value = int(match.group(1))
    except (TypeError, ValueError):
        return None
    # 1 小时以上的建议重试时间不合理，按未知处理，不伪造数字。
    return value if 0 <= value <= 3600 else None


def classify(text):
    """原始错误短码 → ``{code, retry_after_s, detail}``；非云端错误返回 None。

    ``detail`` 只保留原短码的前 160 个字符（底层已经过滤过控制字符）；
    它只用于高级页排查，不用于界面主文案。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    low = raw.lower()
    status = _status_of(low)
    retry_after = _retry_after(low)
    code = None
    if AUTH_FAILED in low or status in (401, 403):
        code = AUTH_FAILED
    elif (QUOTA_EXHAUSTED in low or "cloud_budget_exceeded" in low
          or status == 402):
        code = QUOTA_EXHAUSTED
    elif (RATE_LIMITED in low or "rate_limit" in low or "too many requests" in low
          or status == 429):
        code = RATE_LIMITED
    elif TIMEOUT in low or "timed out" in low or "timeout" in low:
        code = TIMEOUT
    elif (OFFLINE in low or "cloud_transport_failed" in low
          or "unreachable" in low or "connection" in low or "gaierror" in low
          or "network" in low or "dns" in low or "urlopen" in low
          or "urlerror" in low or "getaddrinfo" in low
          or "name resolution" in low):
        code = OFFLINE
    elif SERVER_ERROR in low or (status is not None and status >= 500):
        code = SERVER_ERROR
    if code is None:
        return None
    return {"code": code, "retry_after_s": retry_after,
            "detail": raw[:160]}


def from_status(status, retry_after=None):
    """HTTP 状态码 → 归一结果（供新写的云端通道直接复用）。"""
    if status in (401, 403):
        code = AUTH_FAILED
    elif status == 402:
        code = QUOTA_EXHAUSTED
    elif status == 429:
        code = RATE_LIMITED
    elif status is not None and status >= 500:
        code = SERVER_ERROR
    else:
        return None
    seconds = None
    if retry_after is not None:
        try:
            seconds = int(retry_after)
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None and not 0 <= seconds <= 3600:
            seconds = None
    return {"code": code, "retry_after_s": seconds, "detail": str(status)}
