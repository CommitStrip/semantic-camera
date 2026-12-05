"""云端多协议适配层：把三种主流视觉模型协议统一成"一次调用"。

为什么需要
----------
原实现只认 OpenAI 兼容协议（``/chat/completions``）。这在国产厂商里够用（DeepSeek、
智谱、百炼、火山、月之暗面都提供兼容端点），但覆盖面到此为止：Anthropic 的
Messages API 与 Google 的 generateContent 请求体结构完全不同，发过去必然报错。
用户手里有这些 Key 也用不上——这不是"少一个选项"，是"整个平台不可用"。

本模块把差异收敛在两个函数里
----------------------------
``build_request(...)``   协议 → (url, headers, body)
``parse_response(...)``   协议 → (text, usage)

上层的重试、错误分类、用量记账、并发语义全部不动。

三套协议的实测差异（不是凭印象，依据见各分支注释）
--------------------------------------------------
| 维度 | OpenAI 兼容 | Anthropic Messages | Gemini generateContent |
|---|---|---|---|
| 认证 | ``Authorization: Bearer`` | ``x-api-key`` + 版本头 | ``x-goog-api-key`` |
| 图像 | ``image_url`` 内联 data URL | ``image`` + ``source.base64`` | ``inlineData``（camel） |
| 提示 | ``messages`` 角色化 | ``system`` 单独字段 | ``systemInstruction`` 单独字段 |
| 输出 | ``choices[0].message.content`` | ``content[]` 里找 text 块 | ``candidates[0].content.parts`` |
| 用量位置 | ``usage`` | ``usage``（字段名不同） | ``usageMetadata`` |

纪律
----
* 不做协议自动嗅探后静默改道：协议由配置显式选择，错了就报错。
* 用量字段缺失一律 None（未知），**绝不填 0**。
* 不猜测端点前缀：``/v1`` 已带与未带都处理（沿用既有归一逻辑）。
"""

from __future__ import annotations

#: 支持的协议标识
PROTOCOLS = ("openai", "anthropic", "gemini")

#: Anthropic 要求的 API 版本头（缺了会 400，不是可选项）
ANTHROPIC_VERSION = "2023-06-01"


class ProtocolError(ValueError):
    """协议名不认识或请求构造失败（配置错，不是运行时故障）。"""


def normalize_protocol(name):
    """把用户写法归一到三种协议之一；不认识就抛错（不静默回退 openai）。"""
    text = str(name or "").strip().lower()
    if text in ("", "openai", "openai-compatible", "openai_compatible"):
        return "openai"
    if text in ("anthropic", "claude", "messages"):
        return "anthropic"
    if text in ("gemini", "google", "google-genai", "generativelanguage"):
        return "gemini"
    raise ProtocolError(
        "unsupported_protocol: %r（支持 %s）" % (name, "/".join(PROTOCOLS)))


def _join(base, suffix):
    """拼端点：base 已带该后缀前缀时不重复拼（``/v1`` 的两种写法都接受）。"""
    root = str(base or "").rstrip("/")
    if not root:
        raise ProtocolError("base_url 为空")
    tail = suffix.lstrip("/")
    if root.endswith("/" + tail):
        return root
    if root.endswith("/v1") and tail.startswith("v1/"):
        return root + "/" + tail[3:]
    return root + "/" + tail


def chat_url(protocol, base):
    """各协议的对话端点。"""
    if protocol == "openai":
        root = str(base or "").rstrip("/")
        if root.endswith("/v1"):
            return root + "/chat/completions"
        return root + "/v1/chat/completions"
    if protocol == "anthropic":
        return _join(base, "v1/messages")
    if protocol == "gemini":
        # Gemini 的模型名在路径里：{base}/v1beta/models/{model}:generateContent
        # model 由 build_request 拼进去，这里返回模板。
        # 用户常把 base 写成 https://host/v1 或 .../v1beta（照 OpenAI 习惯）：
        # 这两种都要能拼对，否则会得到 /v1/v1beta 这种必然 404 的地址。
        root = str(base or "").rstrip("/")
        for tail in ("/v1beta", "/v1"):
            if root.endswith(tail):
                root = root[: -len(tail)]
                break
        return root + "/v1beta/models/{model}:generateContent"
    raise ProtocolError("unsupported_protocol: %r" % (protocol,))


def headers_for(protocol, api_key):
    """各协议的认证头。"""
    if protocol == "openai":
        return {"Authorization": "Bearer " + str(api_key or "")}
    if protocol == "anthropic":
        return {"x-api-key": str(api_key or ""),
                "anthropic-version": ANTHROPIC_VERSION}
    if protocol == "gemini":
        return {"x-goog-api-key": str(api_key or "")}
    raise ProtocolError("unsupported_protocol: %r" % (protocol,))


def _context_text(context):
    """上下文渲染成纯文本（dict/None/str 都要能发出去）。"""
    import json
    if context is None:
        return ""
    if isinstance(context, str):
        return context
    try:
        return json.dumps(context, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(context)


def build_request(protocol, *, base, model, api_key, prompt, frames_b64,
                  context=None, max_tokens=None, temperature=0.0,
                  frames_url=None):
    """构造一次请求。

    返回 ``(url, headers, body)``；body 是可直接 json.dumps 的 dict。
    ``frames_b64`` 是纯 base64 JPEG（无 data: 前缀），顺序即模型看到的顺序。
    ``frames_url`` 是 **https 图片地址**列表：与 base64 二选一。走 URL 时
    本地不读图、不编码，省带宽也省内存；部分厂商只接受其中一种形式。
    """
    protocol = normalize_protocol(protocol)
    frames = [f for f in (frames_b64 or []) if isinstance(f, str) and f]
    urls = [u for u in (frames_url or []) if isinstance(u, str) and u]
    if urls and frames:
        raise ProtocolError(
            "frames_b64 与 frames_url 只能二选一（同一请求混用会重复计费）")
    for url in urls:
        if not url.lower().startswith(("https://", "http://")):
            raise ProtocolError("图片地址必须是 http(s)：%r" % (url[:40],))
    ctx = _context_text(context)
    user_text = prompt if not ctx else (ctx + "\n\n" + prompt)
    headers = headers_for(protocol, api_key)
    headers["Content-Type"] = "application/json"

    if protocol == "openai":
        content = [{"type": "text", "text": user_text}]
        for frame in frames:
            content.append({"type": "image_url",
                            "image_url": {"url": "data:image/jpeg;base64," + frame}})
        # URL 形式：OpenAI 兼容协议直接放 http(s) 地址，不内联
        for image_url in urls:
            content.append({"type": "image_url",
                            "image_url": {"url": image_url}})
        body = {
            "model": model,
            "stream": False,
            "temperature": temperature,
            "messages": [{"role": "user", "content": content}],
        }
        if max_tokens:
            body["max_tokens"] = int(max_tokens)
        return chat_url(protocol, base), headers, body

    if protocol == "anthropic":
        # Anthropic：system 是顶层字段；图像块是 image + source{type:base64}
        blocks = []
        for frame in frames:
            blocks.append({"type": "image",
                           "source": {"type": "base64",
                                      "media_type": "image/jpeg",
                                      "data": frame}})
        # Anthropic 的 URL 图像是另一种 source 类型（type=url）
        for image_url in urls:
            blocks.append({"type": "image",
                           "source": {"type": "url",
                                      "url": image_url}})
        blocks.append({"type": "text", "text": prompt})
        body = {
            "model": model,
            "max_tokens": int(max_tokens or 1024),   # 字段必填，缺了 400
            "temperature": temperature,
            "messages": [{"role": "user", "content": blocks}],
        }
        if ctx:
            body["system"] = ctx
        return chat_url(protocol, base), headers, body

    if protocol == "gemini":
        # Gemini：字段名是 camelCase；图像用 inlineData；系统提示单独字段
        parts = [{"text": prompt}]
        for frame in frames:
            parts.append({"inlineData": {"mimeType": "image/jpeg", "data": frame}})
        # Gemini 的外部图片用 fileData（不是 inlineData）
        for image_url in urls:
            parts.append({"fileData": {"mimeType": "image/jpeg",
                                       "fileUri": image_url}})
        generation = {"temperature": temperature}
        if max_tokens:
            generation["maxOutputTokens"] = int(max_tokens)
        body = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": generation,
        }
        if ctx:
            body["systemInstruction"] = {"parts": [{"text": ctx}]}
        url = chat_url(protocol, base).replace("{model}", str(model))
        return url, headers, body

    raise ProtocolError("unsupported_protocol: %r" % (protocol,))


def _pick_text(protocol, data):
    """从响应体里取出模型输出文本；取不到抛 KeyError 交给上层分类。"""
    if protocol == "openai":
        return data["choices"][0]["message"]["content"]
    if protocol == "anthropic":
        # content 是块数组：可能有 thinking 块，只取 text 块并按序拼接
        blocks = data["content"]
        texts = [b.get("text") for b in blocks
                 if isinstance(b, dict) and b.get("type") == "text"]
        joined = "".join(t for t in texts if isinstance(t, str))
        if not joined:
            raise KeyError("content")
        return joined
    if protocol == "gemini":
        parts = data["candidates"][0]["content"]["parts"]
        texts = [p.get("text") for p in parts
                 if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if not texts:
            raise KeyError("parts")
        return "".join(texts)
    raise ProtocolError("unsupported_protocol: %r" % (protocol,))


def _usage_for(protocol, data):
    """把各协议用量映射到内部规范键；缺失一律 None（未知），绝不填 0。

    内部键与 CloudOpenAICompat._USAGE_FIELDS 一致。各字段的厂商依据：
    * Anthropic Messages：``input_tokens`` / ``output_tokens`` /
      ``cache_read_input_tokens`` / ``cache_creation_input_tokens``
    * Gemini usageMetadata：``promptTokenCount`` / ``candidatesTokenCount`` /
      ``cachedContentTokenCount`` / ``thoughtsTokenCount``
    """
    unknown = {"input_tokens": None, "output_tokens": None,
               "cache_hit_tokens": None, "cache_write_tokens": None,
               "cache_miss_tokens": None, "reasoning_tokens": None,
               "source": "unavailable"}
    if not isinstance(data, dict):
        return unknown
    usage = dict(unknown)
    found = False

    def take(node, key):
        nonlocal found
        if not isinstance(node, dict):
            return None
        value = node.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        found = True
        return value

    if protocol == "openai":
        raw = data.get("usage")
        if isinstance(raw, dict):
            usage["input_tokens"] = take(raw, "prompt_tokens")
            usage["output_tokens"] = take(raw, "completion_tokens")
            details = raw.get("prompt_tokens_details")
            usage["cache_hit_tokens"] = take(details, "cached_tokens")
            out_details = raw.get("completion_tokens_details")
            usage["reasoning_tokens"] = take(out_details, "reasoning_tokens")
    elif protocol == "anthropic":
        raw = data.get("usage")
        if isinstance(raw, dict):
            usage["input_tokens"] = take(raw, "input_tokens")
            usage["output_tokens"] = take(raw, "output_tokens")
            usage["cache_hit_tokens"] = take(raw, "cache_read_input_tokens")
            usage["cache_write_tokens"] = take(raw, "cache_creation_input_tokens")
    elif protocol == "gemini":
        raw = data.get("usageMetadata")
        if isinstance(raw, dict):
            usage["input_tokens"] = take(raw, "promptTokenCount")
            usage["output_tokens"] = take(raw, "candidatesTokenCount")
            usage["cache_hit_tokens"] = take(raw, "cachedContentTokenCount")
            usage["reasoning_tokens"] = take(raw, "thoughtsTokenCount")

    usage["source"] = "provider" if found else "unavailable"
    return usage


def parse_response(protocol, data):
    """解析一次响应；返回 ``(text, usage)``。

    文本取不到抛 KeyError（上层转成 cloud_bad_response）；usage 无论文本是否
    可用都先算出来——已产生的计费用量不该因为结构异常而丢失。
    """
    protocol = normalize_protocol(protocol)
    usage = _usage_for(protocol, data)
    return _pick_text(protocol, data), usage
