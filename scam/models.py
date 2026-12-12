"""models.py —— 模型双通道 Provider（本地 ollama / 云端 OpenAI 兼容）。

纪律：
- 密钥只从环境变量读取（cloud.key_ref 指向环境变量名），源码/配置零凭据字面量；
- URL 三层校验：协议白名单 + 主机边界 + 解析后 IP 阻断私网/环回/链路本地/保留段；
- 本地通道（数据不出 NVR）允许环回与私网；云端通道强制 https+公网（SSRF 防线）；
- urllib 默认跟随重定向——用不跟随重定向的 opener 防重定向绕过 SSRF；
- 所有调用带超时；本地通道故障可返回 None，云端故障显式给出脱敏错误。
"""

import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.request
from urllib.parse import urlsplit

import numpy as np


def _post_json(url, body, timeout, headers=None):
    """POST JSON，不跟随重定向（防重定向绕过 SSRF 校验）。"""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          **(headers or {})})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _resolve_ips(host):
    try:
        return {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except socket.gaierror:
        return set()


#: 解析后 IPv4 的本地网段（SSRF 防线的唯一事实来源）。
#: 逐段显式列举而不用 is_private 的宽口径：Python 的 is_private 把
#: 198.18.0.0/15（基准测试段）、203.0.113.0/24（文档段）也算私网，而既有
#: 判定把它们当公网——云服务商与本机 DNS 代理（fake-ip）确实会落到这些段。
_LOCAL_NETWORKS_V4 = tuple(ipaddress.ip_network(net) for net in (
    "0.0.0.0/8",        # 未指定 / "本网络"
    "10.0.0.0/8",       # RFC1918
    "127.0.0.0/8",      # 环回
    "169.254.0.0/16",   # 链路本地
    "172.16.0.0/12",    # RFC1918
    "192.168.0.0/16",   # RFC1918
    "224.0.0.0/3",      # 组播 + 保留（>=224）
))

#: 解析后 IPv6 的本地网段。只有这些才算本地，其余 IPv6 一律公网。
_LOCAL_NETWORKS_V6 = tuple(ipaddress.ip_network(net) for net in (
    "::/128",           # 未指定
    "::1/128",          # 环回
    "fc00::/7",         # 唯一本地地址 ULA（含 fd00::/8）
    "fe80::/10",        # 链路本地
    "fec0::/10",        # 站点本地（已废弃，仍按本地）
    "ff00::/8",         # 组播
))


def _ip_is_local(ip):
    """解析后的 IP 是否属于本地（环回/私网/链路本地/ULA）。

    此前这里写的是「含冒号即 IPv6，IPv6 一律算本地」：任何双栈服务商
    （如 api.deepseek.com，有 AAAA 记录）都会被判成内网，云端理解被 SSRF
    防线误杀、直接不可用。现在按前缀逐条判断，公网 IPv6 判为公网。

    判不出来（非法地址、带 zone id 的 fe80::1%eth0 之类）一律按本地：
    防线宁可拒绝一个没看懂的目标，也不放行。
    """
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        mapped = addr.ipv4_mapped          # ::ffff:192.168.1.1 这类映射地址
        if mapped is not None:
            return _ip_is_local(str(mapped))
        return any(addr in net for net in _LOCAL_NETWORKS_V6)
    return any(addr in net for net in _LOCAL_NETWORKS_V4)


def validate_base(url, *, allow_local, allow_public):
    """校验 base URL：协议 + 主机 + 解析 IP 边界。返回 (scheme, host)。"""
    u = urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise ValueError("仅允许 http/https")
    host = u.hostname or ""
    if not host:
        raise ValueError("缺少主机名")
    ips = _resolve_ips(host)
    if not ips:
        raise ValueError(f"无法解析主机: {host}")
    local = {ip for ip in ips if _ip_is_local(ip)}
    public = ips - local
    if public and not allow_public:
        raise ValueError(f"公网地址未授权: {host}")
    if local and not allow_local:
        raise ValueError(f"本地/私网地址未授权: {host}")
    return host, ips


def _extract_json(text):
    s = text.find("{")
    e = text.rfind("}")
    if s < 0 or e <= s:
        return None
    try:
        return json.loads(text[s:e + 1])
    except json.JSONDecodeError:
        return None


def _load_tokenizer(auto_tokenizer, model_path):
    """加载 tokenizer，并在支持的版本上修正正则配置。

    transformers 5.x 会明确警告该 tokenizer 的正则模式不正确、
    "This will lead to incorrect tokenization"——也就是分词结果可能是错的。
    本地理解链用的正是这个模型，分词错了会直接影响理解质量。

    旧版本不认识这个关键字参数，因此带参数失败就退回原调用：
    宁可少一个修正，也不要因为版本差异起不来。
    """
    try:
        return auto_tokenizer.from_pretrained(
            model_path, trust_remote_code=True, fix_mistral_regex=True)
    except TypeError:
        # 该版本没有这个开关：退回原样加载。
        return auto_tokenizer.from_pretrained(
            model_path, trust_remote_code=True)


class CloudProviderError(RuntimeError):
    """Structured cloud error without original transport details."""

    def __init__(self, code, *, status=None, detail=None):
        self.code = str(code)
        self.status = status
        self.detail = detail
        message = self.code
        if status is not None:
            message += f":{status}"
        if detail is not None:
            message += f":{detail}"
        super().__init__(message)


class LocalOllama:
    """本地 ollama（OpenAI 兼容端点）。数据不出 NVR——仅允许环回/私网。"""

    name = "local"

    def __init__(self, base="http://127.0.0.1:11434", model="qwen3-vl:2b",
                 num_ctx=16384, num_predict=2048, timeout=90):
        validate_base(base, allow_local=True, allow_public=False)
        self.base = base.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_ctx = num_ctx
        self.num_predict = num_predict

    @staticmethod
    def _context_text(context):
        """把上下文渲染成纯文本。

        聊天接口的 system 消息 content 必须是字符串：直接塞 dict 会被接口拒绝，
        整次调用静默失败（实测表现为"环境识别永远 unavailable"）。这里统一
        序列化，保证任何调用方传 dict/None/字符串都能发出去。
        """
        if context is None:
            return ""
        if isinstance(context, str):
            return context
        try:
            return json.dumps(context, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(context)

    def understand(self, prompt, frames_b64, context=None):
        """frames_b64: 纯 base64 JPEG 列表（无 data: 前缀）。返回 JSON 或 None。"""
        body = {"model": self.model, "stream": False, "keep_alive": "30m",
                "messages": [{"role": "system", "content": self._context_text(context)},
                             {"role": "user", "content": prompt,
                              "images": frames_b64}],
                # 结构化输出是本通道的唯一契约（环境档案/命名都要求 JSON）。
                # 显式约束同时抑制小模型的重复退化：实测不加约束时非思考模型
                # 会退化成复读（"…有一个黑色的桌子"刷屏），加了才稳定出 JSON。
                "response_format": {"type": "json_object"},
                "options": {"temperature": 0,
                            "num_predict": self.num_predict,
                            "num_ctx": self.num_ctx,
                            "repeat_penalty": 1.15,
                            "repeat_last_n": 128}}
        try:
            resp = _post_json(self.base + "/v1/chat/completions", body, self.timeout)
            content = resp["choices"][0]["message"]["content"]
        except Exception:
            return None
        return _extract_json(content)


class CloudOpenAICompat:
    """云端 OpenAI 兼容 VLM（帧/内容会出 NVR——启用需管理员显式确认）。

    强制 https + 解析后 IP 全公网（DNS 也解析校验，防 DNS 重绑定绕过）；
    请求带 Authorization 头；图片走 OpenAI 标准 content parts（data URL）。
    """

    name = "cloud"

    def __init__(self, base, model, key_env="SCAM_CLOUD_KEY", timeout=60,
                 api_key=None, protocol="openai", max_tokens=None,
                 temperature=0.0, max_attempts=1,
                 retry_base_delay=0.5, retry_max_delay=8.0,
                 retry_after_cap=30.0):
        u = urlsplit(base)
        if u.scheme != "https":
            raise ValueError("云端通道必须 https")
        if u.username is not None or u.password is not None:
            raise ValueError("云端通道禁止 URL 凭据")
        if u.query or u.fragment:
            raise ValueError("云端通道禁止 URL 查询参数或片段")
        # 解析 DNS 后逐 IP 阻断私网/环回/链路本地（不只查字面 IP）
        self.host, _ = validate_base(base, allow_local=False, allow_public=True)
        self.base = base.rstrip("/")
        self.model = model
        # 密钥来源（按优先级）：
        #   1. 显式传入的 api_key（工作台界面填写的值，经本机密钥存储传入）
        #   2. 本机密钥存储里以 key_env 为引用名的值
        #   3. 环境变量 key_env（兼容既有部署）
        # 之所以加 2：此前只能靠环境变量，普通用户根本配不成。
        key = ""
        if isinstance(api_key, str) and api_key.strip():
            key = api_key.strip()
        else:
            try:
                from .secrets import get_secret
                key = get_secret(key_env) or ""
            except Exception:  # noqa: BLE001
                key = ""
            if not key:
                key = os.environ.get(key_env, "")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("云端通道缺少密钥")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
            raise ValueError("云端通道密钥包含控制字符")
        self.key = key
        # 协议：OpenAI 兼容 / Anthropic Messages / Gemini generateContent。
        # 显式选择而非自动嗅探：协议错了必须报错，不能静默改道。
        from .cloud_protocols import normalize_protocol
        self.protocol = normalize_protocol(protocol)
        self.max_tokens = max_tokens
        self.temperature = float(temperature or 0.0)
        # 重试：缺省 1 次（不重试），保持既有配置行为完全不变。
        # 显式配置后按 cloud_retry 的白名单重试瞬时失败。
        self.max_attempts = max(1, int(max_attempts or 1))
        self.retry_base_delay = float(retry_base_delay or 0.5)
        self.retry_max_delay = float(retry_max_delay or 8.0)
        self.retry_after_cap = float(retry_after_cap or 30.0)
        #: 每次尝试的重试决策历史（审计用；只记状态码与原因，不记报文）
        self._retry_history = []
        self.timeout = timeout
        #: 最近一次调用的服务端用量（None=还没有调用）。
        self._last_usage = None
        #: 逐次尝试的用量历史（含失败未知条目）+ 并发保护锁。
        self._usage_history = []
        self._usage_lock = threading.Lock()
        #: 最近一次调用的 usage（**仅作便利属性**，不做请求级保证）。
        self._request_usage = None
        #: 本次请求的端点/认证头覆盖（非 OpenAI 协议用；None=走历史路径）。
        #: 只由 _request_parts 在同一次调用的作用域内设置，调用结束即清空。
        self._request_url = None
        self._request_headers = None

    @staticmethod
    def _context_text(context):
        """Serialize context to deterministic chat text."""
        if context is None:
            return ""
        if isinstance(context, str):
            return context
        try:
            return json.dumps(context, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(context)

    #: 租户可识别的 usage 键 → 内部规范化键。各厂商字段名不同，
    #: 由适配层解释；表中没有的一律忽略，**不猜、不补 0**。
    #: 每个别名的官方依据见 tests/test_l3_usage_isolation.py 与
    #: 证据目录 usage-fields-basis.json。删掉了无官方依据的顶层裸
    #: reasoning_tokens——Kimi 的 reasoning_content 是**消息级字段**，
    #: 不是用量字段。
    _USAGE_FIELDS = (
        ("input_tokens", ("prompt_tokens", "input_tokens")),
        ("output_tokens", ("completion_tokens", "output_tokens")),
        # 缓存读取：DeepSeek 用 prompt_cache_hit_tokens；Kimi Chat 用
        # prompt_tokens_details.cached_tokens，Responses 用 input_tokens_details，
        # Messages API 用 cache_read_input_tokens。三者都是总输入的子集。
        ("cache_hit_tokens", ("prompt_cache_hit_tokens",
                              "prompt_tokens_details.cached_tokens",
                              "input_tokens_details.cached_tokens",
                              "cache_read_input_tokens")),
        # 缓存写入：Kimi 明示 cache_write_tokens / cache_creation_input_tokens。
        # 上一版遗漏，导致"缓存写入成本"完全看不见。
        ("cache_write_tokens",
         ("prompt_tokens_details.cache_write_tokens",
          "input_tokens_details.cache_write_tokens",
          "cache_creation_input_tokens")),
        ("cache_miss_tokens", ("prompt_cache_miss_tokens",)),
        # 思考用量：只是输出明细，**是** output_tokens 的子集。
        ("reasoning_tokens", ("completion_tokens_details.reasoning_tokens",
                              "output_tokens_details.reasoning_tokens")),
    )

    @classmethod
    def _usage_from_response(cls, response):
        """从响应体解析 token 用量；缺失字段为 None（未知），**绝不填 0**。

        不同厂商把用量放在 usage / usageMetadata 等不同位置，字段名也不同；
        这里只认表里列出的键，其余忽略。返回值的 source 表明这是服务端
        实测（provider）还是拿不到（unavailable）。

        解析本身**绝不抛异常**：调用方可能正在处理真实的请求错误，
        一个解析 bug 不能把原始错误替换掉（回归见
        test_parse_error_does_not_mask_original_error）。
        """
        usage = {name: None for name, _ in cls._USAGE_FIELDS}
        usage["source"] = "unavailable"
        try:
            if not isinstance(response, dict):
                return usage
            raw = response.get("usage")
            if raw is None:
                raw = response.get("usageMetadata")
            if not isinstance(raw, dict):
                return usage
            found = False
            for name, aliases in cls._USAGE_FIELDS:
                value = cls._lookup_usage(raw, aliases)
                if value is not None:
                    usage[name] = value
                    found = True
            if found:
                usage["source"] = "provider"
        except Exception:  # noqa: BLE001
            # 解析失败只让用量变未知，不影响调用方已拿到的响应。
            return {name: None for name, _ in cls._USAGE_FIELDS} | {
                "source": "unavailable"}
        return usage

    @staticmethod
    def _lookup_usage(raw, aliases):
        """按别名取值；支持 "a.b" 形态的嵌套键。非整数一律视为缺失。"""
        for key in aliases:
            node = raw
            ok = True
            for part in key.split("."):
                if not isinstance(node, dict) or part not in node:
                    ok = False
                    break
                node = node[part]
            if not ok:
                continue
            if isinstance(node, bool):
                continue
            if isinstance(node, int):
                return node
        return None

    def _usage_unknown(self):
        """未知用量（字段齐全但全为 None，source=unavailable）。"""
        usage = {name: None for name, _ in self._USAGE_FIELDS}
        usage["source"] = "unavailable"
        return usage

    def _set_usage(self, usage):
        """登记**本次请求**的用量：更新 last 并按尝试追加历史。

        线程安全：并发请求各写各的条目，后写者覆盖 last 但不丢历史。
        """
        entry = dict(usage or self._usage_unknown())
        lock = getattr(self, "_usage_lock", None)
        history = getattr(self, "_usage_history", None)
        if lock is None:
            self._last_usage = entry
            if history is not None:
                history.append(entry)
            return
        with lock:
            self._last_usage = entry
            if history is None:
                history = self._usage_history = []
            history.append(entry)
            # 有界：只留最近 32 次尝试，避免长跑无限增长
            if len(history) > 32:
                del history[:len(history) - 32]

    def _record_failure_usage(self):
        """请求失败：把本次用量记成**未知**，绝不残留上一次的成功值。"""
        self._set_usage(self._usage_unknown())

    def usage_history(self):
        """逐次尝试的用量（含失败未知条目），供审计与重试核算。"""
        history = getattr(self, "_usage_history", None)
        if not isinstance(history, list):
            return []
        return [dict(item) for item in history]

    def last_usage(self):
        """**共享**的"最近一次"用量；并发时**不保证属于你的这次请求**。

        这是实例级共享态：多线程共用同一 provider 时，后完成的请求会覆盖
        它。请求级用量请用 ``understand_text()`` / ``understand()`` 的返回值
        （或异常上的 ``usage`` 属性），不要靠这里反查。

        保留它是因为既有调用方（探针、健康面、单线程场景）仍在使用，
        行为与之前一致；未调用/未返回时字段全为 None。
        """
        usage = getattr(self, "_last_usage", None)
        if isinstance(usage, dict):
            return dict(usage)
        return self._usage_unknown()

    @property
    def last_request_usage(self):
        """最近一次**本实例**调用的 usage（便利属性，同样不做请求级保证）。

        真正需要"我这次"的用量时，请直接用返回值里的 usage。
        """
        usage = getattr(self, "_request_usage", None)
        if isinstance(usage, dict):
            return dict(usage)
        return self._usage_unknown()

    @staticmethod
    def _safe_status(exc):
        status = getattr(exc, "code", None)
        if type(status) is int and 100 <= status <= 599:
            return status
        try:
            text = str(exc)
        except Exception:
            return None
        match = re.search(r"\bHTTP\s+([1-5]\d\d)\b", text, re.IGNORECASE)
        return int(match.group(1)) if match else None

    def _chat_url(self):
        """拼 chat/completions 地址；兼容"前缀已带 /v1"与"不带"两种写法。

        此前固定追加 "/v1/chat/completions"，对形如
        `https://host/compatible-mode/v1` 的前缀会拼成 `/v1/v1/...`，
        请求必然 404——而这类前缀正是主流服务商文档给的形式。
        """
        base = self.base.rstrip("/")
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def _message_content(self, prompt, frames_b64, context):
        content = [{"type": "text", "text": prompt}]
        for b64 in frames_b64:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/jpeg;base64,"
                                                + b64}})
        return {"model": self.model, "stream": False, "temperature": 0,
                "messages": [{"role": "system",
                              "content": self._context_text(context)},
                             {"role": "user", "content": content}]}

    def _build_request(self, prompt, frames_b64, context):
        """按当前协议构造 (url, headers, body)。

        OpenAI 兼容协议的请求体与历史实现逐字节一致；另两种协议由
        cloud_protocols 负责翻译，上层重试/错误分类/记账都不变。
        """
        from .cloud_protocols import build_request
        return build_request(
            self.protocol, base=self.base, model=self.model,
            api_key=self.key, prompt=prompt, frames_b64=frames_b64,
            context=context, max_tokens=self.max_tokens,
            temperature=self.temperature)

    def _post_with_retry(self, url, body, headers):
        """带退避的重试；是否重试由 cloud_retry 的纯策略决定。

        只重试已知瞬时的失败（429 / 5xx / 传输层超时或连接重置）。
        401/403/400/404 与**响应体结构错误**一律不重试：前者重试无意义
        （还会触发作废策略），后者说明服务端已答复，重发等于重复计费。
        """
        from . import cloud_retry
        attempts = max(1, int(getattr(self, "max_attempts", 1) or 1))
        last = None
        for attempt in range(1, attempts + 1):
            try:
                return _post_json(url, body, self.timeout, headers)
            except Exception as exc:  # noqa: BLE001 - 分类后要么重试要么抛出
                last = exc
                status = self._safe_status(exc)
                detail = None
                if status is None:
                    detail = type(exc).__name__
                    reason = getattr(exc, "reason", None)
                    if reason is not None:
                        detail = type(reason).__name__ or detail
                should, delay, why = cloud_retry.decide(
                    attempt=attempt, max_attempts=attempts, status=status,
                    transport_detail=detail,
                    headers=(getattr(exc, "headers", None) or {}),
                    retry_after_cap=getattr(self, "retry_after_cap",
                                            cloud_retry.DEFAULT_RETRY_AFTER_CAP))
                # 记录本次尝试的重试决策，供审计（不记报文）
                history = getattr(self, "_retry_history", None)
                if isinstance(history, list):
                    history.append({"attempt": attempt, "status": status,
                                    "detail": detail, "retry": bool(should),
                                    "delay_s": delay, "reason": why})
                if not should:
                    raise
                time.sleep(delay)
        raise last if last is not None else RuntimeError("retry_exhausted")

    def _complete(self, body):
        """发一次请求并解析。**签名保持单参数**：既有桩/测试与调用方
        都按 _complete(body) 覆写或调用；协议差异由 body 自带的 url/headers
        携带（见 _request_parts），不改这个入口的形状。
        """
        # url/headers 由调用方通过 _complete_with 传入的局部值决定；
        # 直接调 _complete(body) 的既有代码仍走 OpenAI 历史路径。
        url = getattr(self, "_request_url", None) or self._chat_url()
        headers = getattr(self, "_request_headers", None) or {
            "Authorization": f"Bearer {self.key}"}
        try:
            resp = self._post_with_retry(url, body, headers)
        except Exception as exc:
            # 请求失败：本次用量记未知，绝不残留上一次的成功值。
            self._record_failure_usage()
            status = self._safe_status(exc)
            if status is not None:
                # 限流时尽量带上服务端建议的重试秒数；只记数字，不记报文。
                detail = None
                if status == 429:
                    try:
                        raw = (getattr(exc, "headers", None) or {}).get(
                            "Retry-After")
                        if isinstance(raw, str) and raw.strip().isdigit():
                            detail = "retry_after=%d" % int(raw.strip())
                    except Exception:  # noqa: BLE001
                        detail = None
                raise CloudProviderError("cloud_http_error",
                                         status=status, detail=detail) from None
            # URLError 的 reason 才是真实原因（timeout / gaierror / refused）；
            # 只留外层类型名会把"超时"和"断网"混成同一类。
            detail = type(exc).__name__
            reason = getattr(exc, "reason", None)
            if reason is not None:
                detail = type(reason).__name__ or detail
            raise CloudProviderError(
                "cloud_transport_failed", detail=detail) from None
        # 服务端用量先解析出来；即使 message 结构异常，已经产生的计费用量
        # 也不该丢（GLM 官方明确"未收到完整响应不代表不计费"）。
        message, usage = self._parse_response(resp)
        return message, usage

    def _parse_response(self, resp):
        """把响应体拆成 (message, usage)，**usage 随返回值一起交给本次调用方**。

        为什么不用共享的 _last_usage：并发时后完成的请求会覆盖它，先完成的
        调用方随后读到别人的用量。请求级绑定必须走返回值。

        失败语义：message 结构异常时抛 CloudProviderError，但**异常上带 usage**
        （已经收到的真实用量不能因为后续解析失败而被丢弃）。
        """
        # 用 getattr 兜底：测试/外部工具可能用 __new__ 构造只装了部分状态的
        # 实例，此时缺 protocol 字段应退回历史 OpenAI 语义，而不是 AttributeError。
        if getattr(self, "protocol", "openai") != "openai":
            return self._parse_protocol_response(resp)
        usage = self._usage_from_response(resp)
        self._set_usage(usage)   # 保留实例级历史，供审计；不作为请求级来源
        try:
            message = resp["choices"][0]["message"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            error = CloudProviderError(
                "cloud_bad_response", detail=type(exc).__name__)
            # 已发生的用量挂到异常上，调用方可据此计费/审计。
            error.usage = usage
            raise error from None
        return message, usage

    def _parse_protocol_response(self, resp):
        """非 OpenAI 协议的响应解析：统一成 (message, usage)。

        message 归一成 {"content": text} 的形状，让上层理解链不必区分协议；
        usage 由 cloud_protocols 按各协议字段名映射，缺失记 None。
        """
        from .cloud_protocols import parse_response
        try:
            text, usage = parse_response(self.protocol, resp)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            # 文本取不到也要把已产生的用量留下来（计费已经发生）
            from .cloud_protocols import _usage_for
            usage = _usage_for(self.protocol, resp)
            self._set_usage(usage)
            error = CloudProviderError(
                "cloud_bad_response", detail=type(exc).__name__)
            error.usage = usage
            raise error from None
        self._set_usage(usage)
        return {"content": text}, usage

    def _request_body(self, prompt, frames_b64, context):
        """构造本次 body，并把非 OpenAI 协议需要的 url/headers 放进本次槽位。

        槽位只在本次调用内生效（调用方在 finally 里清空），因此并发下不会串。
        OpenAI 协议两者都保持 None，_complete 走历史路径，逐字节不变。
        """
        if getattr(self, "protocol", "openai") == "openai":
            return self._message_content(prompt, frames_b64, context)
        url, headers, body = self._build_request(prompt, frames_b64, context)
        self._request_url = url
        self._request_headers = headers
        return body

    def understand(self, prompt, frames_b64, context=None):
        """结构化通道：要求模型返回 JSON（环境识别等）。

        返回值语义不变（JSON 或 None）；本次请求的 usage 由
        ``last_call_usage`` 单独取，见该属性说明。
        """
        try:
            body = self._request_body(prompt, frames_b64, context)
            message, usage = self._complete(body)
        finally:
            self._request_url = None
            self._request_headers = None
        self._request_usage = usage
        return _extract_json(message.get("content") if isinstance(
            message, dict) else None)

    def understand_text(self, prompt, frames_b64, context=None):
        """自由文本通道：画面理解需要的就是一句话描述，不是 JSON。

        此前理解链复用 understand()，而它会做 JSON 解析，纯文本一律
        被解析成 None——云端配置正确也永远拿不到描述（已实测复现）。

        **返回值里带上本次请求的 usage**（请求级绑定）：并发时调用方
        不能靠共享的 last_usage 反查自己那次的用量。
        """
        try:
            body = self._request_body(prompt, frames_b64, context)
            message, usage = self._complete(body)
        finally:
            self._request_url = None
            self._request_headers = None
        self._request_usage = usage
        text = ""
        if isinstance(message, dict):
            text = message.get("content") or ""
        text = (text or "").strip()
        return {"text": text, "usage": usage} if text else {
            "error": "empty_text", "usage": usage}


# C173-A3 dtype 方案 B：唯一合法 dtype 名单。只接受规范名（不猜别名、
# 不做大小写归一）；其他值在构造时明确拒绝（ValueError），绝不静默降级。
_L3_DTYPE_CHOICES = ("float32", "bfloat16")


class LocalTransformers:
    """本地 transformers VLM（如 InternVL3.5-1B）——数据不出 NVR。

    延迟加载（首次 understand 才加载模型），接口与 LocalOllama 对齐：
    understand(prompt, frames_b64, context) → dict 或 None。
    C-136 B2：加载阶段可被调用方预算约束——load(timeout_s) 显式有界预加载
    （超时返回 False、加载线程残留如实），缺省路径零变化。
    C-135 §8：有序多帧真实输入——全部帧按序进模型（多图占位符 + pixel_values
    按 patch 拼接，协议见 _understand_ordered）；None 项=显式缺帧（prompt
    标注，不伪造）；frames_meta 携带逐帧身份/时间/分支标签进 prompt。
    C173-A3 dtype 方案 B：``dtype`` 显式选择模型精度。缺省 None=FP32（与
    既有调用逐字节一致；显式 torch_dtype 参数保留——HF 快照 config 自带
    torch_dtype: bfloat16，省略参数会静默变 BF16，绝不那样做）。``float32``
    与缺省等价；``bfloat16`` 才改变加载与 pixel_values 精度（两处由同一
    self.dtype 经 _torch_dtype() 派生，同源防漂移）。加载失败如实上抛，
    **绝不自动回退 FP32**（回退会让 BF16 实验前提失真）。约束记忆：
    CPU BF16 加载可行但生成慢（C169/C171 实测）；量化/模型版本/生成预算/
    设备选择不在本参数职责内。最近一次调用的 请求精度(dtype_requested)
    与实际精度(model_dtype/pixel_values_dtype) 由 ``_last_call_info`` 如实
    记录（实际取不到时如实 None，绝不编造）。

    ``precision_mode="mixed_vision_fp32"`` 需显式 ``dtype="bfloat16"``：
    视觉塔与投影为FP32，语言权重/跨模态特征为BF16；默认uniform不转换。
    该模式不量化、不减少帧或输出预算、不自动回退；实际分组件精度进入调用快照。
    """

    name = "transformers"

    def __init__(self, model_path="OpenGVLab/InternVL3_5-1B-Instruct",
                 timeout=120, dtype=None, precision_mode=None,
                 attention_implementation=None, vision_chunk_size=None,
                 max_new_tokens=200, device=None):
        # 单次生成的最大 token 数：200 约等于 250 汉字。要更完整的描述就调大，
        # 代价是解码时间增加；调小会截断在半句上，属于信息丢失。
        self.max_new_tokens = int(max_new_tokens or 200)
        self.model_path = model_path
        self.model_id = model_path.split("/")[-1]
        self._model = None
        self._tokenizer = None
        self._transform = None
        self.timeout = timeout
        # C173-A3：构造只做字符串校验（不 import torch，延迟加载语义不变）
        if dtype is None:
            dtype = "float32"
        dtype = str(dtype)
        if dtype not in _L3_DTYPE_CHOICES:
            raise ValueError(
                "不支持的 dtype {!r}（仅允许 {}；显式拒绝，绝不静默降级）"
                .format(dtype, "/".join(repr(c) for c in _L3_DTYPE_CHOICES)))
        self.dtype = dtype
        self.precision_mode = "uniform" if precision_mode is None else precision_mode
        if self.precision_mode not in ("uniform", "mixed_vision_fp32"):
            raise ValueError("unsupported precision_mode")
        if self.precision_mode == "mixed_vision_fp32" and self.dtype != "bfloat16":
            raise ValueError("mixed_vision_fp32 requires explicit bfloat16 language dtype")
        if attention_implementation is not None and attention_implementation not in ("eager", "sdpa"):
            raise ValueError("unsupported attention_implementation")
        if vision_chunk_size is not None and (type(vision_chunk_size) is not int or vision_chunk_size != 1):
            raise ValueError("vision_chunk_size supports only explicit integer 1")
        self.attention_implementation = attention_implementation
        self.vision_chunk_size = vision_chunk_size
        self.device = device
        self._resolved_device = None
        # 最近一次真实调用的事实记录（捕获测试/证据用；只读，不影响行为）
        self._last_call_info = None
        #: 本地推理**没有服务端用量回传**：字段恒为 None（未知），绝不记 0。
        #: 想拿 token 只能靠本机 tokenizer/协议估算，那是另一类口径。
        self._last_usage = None
        # 有界加载状态（C-136 load(timeout_s) 预算入口；单飞，残留如实）
        self._load_lock = threading.Lock()
        self._load_thread = None
        self._load_error = None

    def _torch_dtype(self):
        """C173-A3：加载 dtype 与 pixel_values dtype 的**唯一派生源**。

        两处必须同源（同一 self.dtype 派生），杜绝"改了加载忘了输入"的
        混合精度漂移；torch 延迟导入——构造仍零 import。
        """
        import torch
        return torch.bfloat16 if self.dtype == "bfloat16" else torch.float32

    def _configure_precision(self, model):
        """Opt-in FP32 vision/projector with BF16 language; no fallback or cache writes.

        InternVL's extract_feature owns vision+projector. Cast at that boundary,
        preserving every image and its order; ordinary FP32/BF16 paths are untouched.
        """
        if self.precision_mode == "uniform":
            return
        import torch
        import types
        if getattr(model, "_scam_mixed_vision_configured", False):
            raise ValueError("mixed precision already configured")
        components = [getattr(model, name, None)
                      for name in ("vision_model", "mlp1", "language_model")]
        if (not all(isinstance(item, torch.nn.Module) for item in components)
                or not callable(getattr(model, "extract_feature", None))):
            raise ValueError("mixed_vision_fp32 requires vision_model, mlp1, language_model and extract_feature")
        if any(p.dtype != torch.bfloat16 for p in model.language_model.parameters()
               if p.is_floating_point()):
            raise ValueError("mixed precision requires BF16 language weights")
        original = model.extract_feature
        model.vision_model.float()
        model.mlp1.float()

        def extract_feature(this, pixel_values):
            return original(pixel_values.to(torch.float32)).to(torch.bfloat16)

        model.extract_feature = types.MethodType(extract_feature, model)
        model._scam_mixed_vision_configured = True

    def _configure_attention(self, model):
        """Select the installed language-model implementation; never change vision.

        Default None preserves upstream behavior. No fallback if explicit selection
        fails; SDPA has floating-point rounding differences, not a quality guarantee.
        """
        if self.attention_implementation is None:
            return
        language = getattr(model, "language_model", None)
        setter = getattr(language, "set_attn_implementation", None)
        if not callable(setter):
            raise ValueError("attention selection requires language-model setter")
        setter(self.attention_implementation)
        actual = getattr(getattr(language, "config", None), "_attn_implementation", None)
        if actual != self.attention_implementation:
            raise RuntimeError("attention selection not effective")

    def _configure_vision_execution(self, model):
        """Bound visual intermediates, not evidence: every image remains in order.

        Only the visual feature extraction is sequential; language receives the
        concatenated full sequence. This is not model batching or parallel inference.
        """
        if self.vision_chunk_size is None:
            return
        import torch
        import types
        if getattr(model, "_scam_vision_execution_configured", False):
            raise ValueError("vision execution already configured")
        original = getattr(model, "extract_feature", None)
        if not callable(original):
            raise ValueError("vision execution requires extract_feature")
        chunk_size = self.vision_chunk_size

        def extract_feature(this, pixel_values):
            return torch.cat([original(part) for part in pixel_values.split(chunk_size, dim=0)], dim=0)

        model.extract_feature = types.MethodType(extract_feature, model)
        model._scam_vision_execution_configured = True

    def _ensure_loaded(self):
        if self._model is not None:
            return
        from transformers import AutoTokenizer, AutoModel
        from transformers.modeling_utils import PreTrainedModel
        # transformers 5.x 兼容：InternVL 自定义代码缺少 all_tied_weights_keys
        if not hasattr(PreTrainedModel, "all_tied_weights_keys"):
            PreTrainedModel.all_tied_weights_keys = {}
        # InternVL 自定义 __init__ 不接受 dtype 参数（用 torch_dtype）；
        # C173-A3：显式传参（缺省 FP32 与既有合同一致），失败如实上抛，
        # 绝不自动回退 FP32。
        model = AutoModel.from_pretrained(
            self.model_path, torch_dtype=self._torch_dtype(),
            low_cpu_mem_usage=True, trust_remote_code=True).eval()
        self._configure_precision(model)
        self._configure_attention(model)
        self._configure_vision_execution(model)
        from .hf_vlm import resolve_torch_device
        resolved_device = resolve_torch_device(self.device)
        if resolved_device:
            model = model.to(resolved_device)
        self._resolved_device = resolved_device
        self._model = model
        self._tokenizer = _load_tokenizer(
            AutoTokenizer, self.model_path)
        import torchvision.transforms as T
        self._transform = T.Compose([
            T.Lambda(lambda img: img.convert("RGB")
                     if img.mode != "RGB" else img),
            T.Resize((448, 448), interpolation=T.InterpolationMode.BICUBIC),
            T.ToTensor(),
            T.Normalize(mean=[0.485, 0.456, 0.406],
                        std=[0.229, 0.224, 0.225]),
        ])

    def load(self, timeout_s=None):
        """显式预加载模型（延迟加载的预算化入口；C-136 B2 参数化）。

        - ``timeout_s`` 为 None 或 <=0：在调用线程内同步加载（与既有
          _ensure_loaded 延迟加载语义一致，无额外上限）；
        - ``timeout_s > 0``：加载在辅助线程内执行并限时等待。就绪返回
          True；预算内未完成返回 False——加载线程不可中止，仍存活的
          残留由 :meth:`load_thread_alive` 如实呈现，绝不假装已停止；
          加载失败上抛原异常（失败非终态，可再次调用）。

        并发调用单飞合并：同一时刻至多一个加载线程（其余调用汇入同一
        次加载等待）。默认参数零变化——既有调用方（environment/
        semantic_updater/slow_core 的延迟加载路径）行为不受影响。
        """
        if self._model is not None:
            return True
        if timeout_s is None or float(timeout_s) <= 0:
            with self._load_lock:
                if self._model is None:
                    self._ensure_loaded()
            return True
        deadline = time.monotonic() + float(timeout_s)
        with self._load_lock:
            if self._model is not None:
                return True
            if self._load_thread is None or not self._load_thread.is_alive():
                self._load_error = None
                self._load_thread = threading.Thread(
                    target=self._load_worker_once, name="scam-models-load",
                    daemon=True)
                self._load_thread.start()
        # 不持锁 join：加载线程内部需要 _load_lock 推进 _ensure_loaded。
        self._load_thread.join(max(deadline - time.monotonic(), 0.0))
        if self._model is not None:
            return True
        if self._load_thread.is_alive():
            return False   # 预算内未完成；线程残留如实（不可中止）
        if self._load_error is not None:
            raise self._load_error
        return self._model is not None

    def load_thread_alive(self):
        """有界加载的辅助线程是否仍存活（加载超时残留的如实口径）。"""
        t = self._load_thread
        return bool(t is not None and t.is_alive())

    def _load_worker_once(self):
        """加载线程体：结果进 self._model / 失败进 self._load_error
        （不假装成功；失败非终态）。"""
        try:
            with self._load_lock:
                if self._model is None:
                    self._ensure_loaded()
        except BaseException as exc:  # noqa: BLE001 - 原样存证交 load() 上抛
            self._load_error = exc

    def understand(self, prompt, frames_b64, context=None, frames_meta=None):
        """frames_b64: 纯 base64 JPEG 列表（无 data: 前缀）；None 项=显式缺帧
        （跳过该图并在 prompt 标注「第 N 帧缺失」，绝不伪造图像）。
        frames_meta: 与 frames_b64 等长的可选元信息列表（None 项或 dict；
        dict 的 branch/frame_id/t_capture_ms/timestamp_kind 键会渲染进
        prompt 逐帧标签，键序冻结）。
        返回 JSON dict 或 None（既有失败语义不变；需要异常分类的调用方用
        understand_frames()）。C-135 §8：全部有序帧真实进模型（C-134 前只
        取 frames_b64[:1] 的缺陷已修）。
        """
        try:
            return self._understand_ordered(prompt, frames_b64, context,
                                            frames_meta)
        except Exception:
            return None

    def understand_frames(self, prompt, frames_b64, frames_meta=None):
        """understand 的显式失败版本：异常上抛（供 win11_l3 适配层分类为
        model_unavailable/infer_failed 等），返回值语义与 understand 一致。
        """
        try:
            return self._understand_ordered(prompt, frames_b64, None,
                                            frames_meta)
        finally:
            # 本地推理不经服务端，用量字段保持 None（未知）。
            self._last_usage = {"input_tokens": None, "output_tokens": None,
                                "cache_hit_tokens": None,
                                "cache_miss_tokens": None,
                                "reasoning_tokens": None,
                                "source": "unavailable"}

    def last_usage(self):
        """本地模型的用量口径：**未知**（无服务端回传），绝不是 0。

        调用方要区分"没花 token"与"不知道花了多少"——本地推理属于后者。
        真正的 token 只能由本机 tokenizer（文本）与该模型协议的每图 token
        数（图像）分别估算，且必须标注为估算。
        """
        usage = getattr(self, "_last_usage", None)
        if isinstance(usage, dict):
            return dict(usage)
        return {"input_tokens": None, "output_tokens": None,
                "cache_hit_tokens": None, "cache_miss_tokens": None,
                "reasoning_tokens": None, "source": "unavailable"}

    @staticmethod
    def _frame_label(position, meta):
        """第 N 帧的确定性标签：`第N帧[branch=…;frame=…;t=…;kind=…]`。"""
        parts = []
        if isinstance(meta, dict):
            for key, tag in (("branch", "branch"), ("frame_id", "frame"),
                             ("t_capture_ms", "t"), ("timestamp_kind", "kind")):
                value = meta.get(key)
                if value is not None:
                    parts.append(f"{tag}={value}")
        label = f"第{position}帧"
        if parts:
            label += "[" + ";".join(parts) + "]"
        return label

    def _understand_ordered(self, prompt, frames_b64, context=None,
                            frames_meta=None):
        """C-135 §8 有序多帧真实推理路径（失败抛异常，分类归调用方）。

        上游多图协议（本机 HF 缓存快照 5648fa26 的 modeling_internvl_chat.py，
        不凭文档猜）：
        - chat() L271-273：num_patches_list 缺省=[pixel_values.shape[0]]，
          断言 len(pixel_values) == sum(num_patches_list)——每项=一张图的
          patch 展开段数，pixel_values 沿 patch 维按帧序拼接；
        - chat() L294-296：按序把 question 中每个 `<image>` 占位符替换为
          `<img>` + `<IMG_CONTEXT>`*num_image_token*num_patches + `</img>`
          （num_image_token=(448//14)**2*0.25=256，config: force_image_size
          448 / patch_size 14 / downsample_ratio 0.5；本类固定 Resize(448,448)
          → 每帧恰 1 个 patch 段）；
        - generate() L332-345：input_ids 中 IMG_CONTEXT 位置按
          vit_embeds.reshape(-1,C) 顺序填入——pixel_values 行序=帧序=
          占位符序，三者的第 2/3 帧对应关系由此成立。
        加载只走 _ensure_loaded 既有本地受控路径（trust_remote_code 读本机
        HF 缓存）；本方法不设任何全局环境变量、不触网。
        """
        import base64
        import io
        self._ensure_loaded()
        import torch
        from PIL import Image

        frames = list(frames_b64 or [])
        if not frames:
            raise ValueError("frames_b64 为空")
        missing = [i + 1 for i, b in enumerate(frames) if b is None]
        try:
            io_dtype = self._torch_dtype()   # C173-A3：与加载 dtype 同源
            patches = []
            for b64 in frames:
                if b64 is None:
                    continue
                img = Image.open(io.BytesIO(base64.b64decode(b64)))
                patches.append(self._transform(img).unsqueeze(0)
                               .to(io_dtype))
        except Exception as exc:
            raise ValueError(f"帧解码失败: {exc}") from exc
        if not patches:
            raise ValueError("全部帧缺失（无实际图像输入）")
        # pixel_values 按帧序沿 patch 维拼接：[Σpatch, 3, 448, 448]
        pv = torch.cat(patches, dim=0)
        if getattr(self, "_resolved_device", None):
            pv = pv.to(self._resolved_device)
        num_patches_list = [t.shape[0] for t in patches]
        n_present = len(patches)

        # prompt 组装：调用方自带 <image> 占位符时数量必须=实际帧数（不符
        # 如实拒绝，绝不静默错位）；否则由本层渲染逐帧段——缺帧段只写标注、
        # 无占位符，保证占位符数==图像数（上游 generate 的硬协议）。
        markers = prompt.count("<image>")
        if markers:
            if markers != n_present:
                raise ValueError(
                    f"prompt <image> 占位符数 {markers} != 实际帧数 "
                    f"{n_present}")
            full_prompt = prompt
        elif n_present == 1 and not frames_meta:
            # 既有单图路径字节级兼容（C-134 前行为）
            ctx = ""
            if context:
                ctx = (json.dumps(context, ensure_ascii=False)
                       if isinstance(context, dict) else str(context))
            full_prompt = "<image>\n" + (ctx + "\n" if ctx else "") + prompt
        else:
            meta = list(frames_meta) if frames_meta else []
            lines = []
            for i, b64 in enumerate(frames):
                head = self._frame_label(i + 1,
                                         meta[i] if i < len(meta) else None)
                if b64 is None:
                    lines.append(f"{head}：（第{i + 1}帧缺失，无图像输入）")
                else:
                    lines.append(f"{head}: <image>")
            full_prompt = "\n".join(lines) + "\n" + prompt

        # 调用事实快照（捕获测试/真实运行证据断言第二/三帧真实进模型）
        # C173-A3：请求精度 vs 实际精度如实可查；实际 model dtype 取不到
        # （无参/假模型）时如实 None，绝不编造。
        try:
            model_dtype = str(next(self._model.parameters()).dtype)
        except Exception:               # noqa: BLE001 - 观测失败不影响计算
            model_dtype = None
        self._last_call_info = {
            "frames_input": len(frames),
            "images_into_model": n_present,
            "missing_frame_positions": missing,
            "num_patches_list": list(num_patches_list),
            "pixel_values_shape": list(pv.shape),
            "prompt_marker_count": full_prompt.count("<image>"),
            "dtype_requested": self.dtype,
            "model_dtype": ("mixed" if self.precision_mode == "mixed_vision_fp32" else model_dtype),
            "pixel_values_dtype": str(pv.dtype),
        }
        if self.precision_mode == "mixed_vision_fp32":
            self._last_call_info["precision_mode"] = self.precision_mode
            components = {}
            for name in ("vision_model", "mlp1", "language_model"):
                try:
                    components[name] = str(next(getattr(self._model, name).parameters()).dtype)
                except (AttributeError, StopIteration):
                    components[name] = None
            self._last_call_info["component_dtypes"] = components
        if self.attention_implementation is not None:
            self._last_call_info["attention_requested"] = self.attention_implementation
            language = getattr(self._model, "language_model", None)
            self._last_call_info["language_attention"] = getattr(
                getattr(language, "config", None), "_attn_implementation", None)
        if self.vision_chunk_size is not None:
            self._last_call_info["vision_chunk_size"] = self.vision_chunk_size
        with torch.no_grad():
            result = self._model.chat(
                self._tokenizer, pv, full_prompt,
                generation_config=dict(
                    max_new_tokens=self.max_new_tokens,
                    do_sample=False),
                num_patches_list=num_patches_list)
        # 尝试提取 JSON（与 LocalOllama 对齐）
        extracted = _extract_json(result)
        return extracted if extracted else {"text": result.strip()}


def build_local_transformers(model_path, *, timeout=120, dtype=None,
                            precision_mode=None,
                            attention_implementation=None,
                            vision_chunk_size=None, max_new_tokens=None,
                            device=None):
    """构造本地 transformers VLM。**唯一**的装配入口。

    为什么单独抽出来：环境识别与事件理解原本各自拼一遍参数，
    结果新增一个选项（如 max_new_tokens）就得改两处，漏一处就静默失效。
    """
    options = {key: value for key, value in (
        ("precision_mode", precision_mode),
        ("attention_implementation", attention_implementation),
        ("vision_chunk_size", vision_chunk_size),
        ("max_new_tokens", max_new_tokens),
        ("device", device)) if value is not None}
    return LocalTransformers(model_path, timeout=timeout, dtype=dtype,
                             **options)


def build_provider(cfg):
    """cfg: {"channel": "local"|"cloud"|"transformers", ...} → provider 实例；
    异常返回 None。"""
    if not isinstance(cfg, dict):
        return None
    ch = cfg.get("channel", "local")
    try:
        if ch == "local":
            return LocalOllama(cfg.get("base", "http://127.0.0.1:11434"),
                               cfg.get("model", "qwen3-vl:2b"),
                               cfg.get("num_ctx", 16384),
                               cfg.get("num_predict", 2048),
                               cfg.get("timeout", 90))
        if ch == "cloud":
            # key_ref/api_key_ref 是本机密钥存储里的引用名；api_key 是直接值。
            key_ref = (cfg.get("api_key_ref") or cfg.get("key_ref")
                       or cfg.get("key_env") or "SCAM_CLOUD_KEY")
            return CloudOpenAICompat(cfg.get("base", ""),
                                     cfg.get("model", ""),
                                     key_ref,
                                     cfg.get("timeout", 60),
                                     api_key=cfg.get("api_key"),
                                     # 协议显式选择：openai/anthropic/gemini。
                                     # 缺省 openai 保持既有配置行为不变。
                                     protocol=cfg.get("protocol", "openai"),
                                     max_tokens=cfg.get("max_tokens"),
                                     temperature=cfg.get("temperature", 0.0),
                                     max_attempts=cfg.get("max_attempts", 1),
                                     retry_after_cap=cfg.get(
                                         "retry_after_cap", 30.0))
        if ch == "transformers":
            return build_local_transformers(
                cfg.get("model_path", "OpenGVLab/InternVL3_5-1B-Instruct"),
                timeout=cfg.get("timeout", 120),
                dtype=cfg.get("dtype"),
                precision_mode=cfg.get("precision_mode"),
                attention_implementation=cfg.get("attention_implementation"),
                vision_chunk_size=cfg.get("vision_chunk_size"),
                max_new_tokens=cfg.get("max_new_tokens"),
                device=cfg.get("device"))
        if ch == "hf-vlm":
            # 通用 HF 视觉语言模型（processor + generate）：不绑定模型族。
            # 与 transformers 通道并列而非替换——后者保留给 InternVL，
            # 既有配置行为逐字节不变。
            from .hf_vlm import build_hf_vision_provider
            return build_hf_vision_provider(cfg)
    except (ValueError, KeyError, socket.gaierror):
        return None
    return None
