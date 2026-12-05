"""cloud_presets.py —— 云端图片理解服务商预设与连通性自检。

为什么要预设：
配置云端 API 此前要用户自己找 HTTPS 前缀、自己查模型名、还要会设
环境变量。绝大多数用户卡在这一步，于是"云端能显著提升理解质量"这件事
只能停留在文档里。

参考成熟做法的三条要点（同类工具体验）：
1. **预置服务商**：选一个服务商，前缀与推荐模型自动填好；
2. **只填密钥**：用户唯一必须提供的就是 API Key；
3. **当场可用性检查**：保存前就能知道能不能连通，而不是启动后才发现。

纪律：
- 预设只是**建议值**，用户可以全部改掉；绝不锁定；
- 连通性检查会**真实发起一次请求**并把图片发出去，因此必须由用户
  显式触发，且检查前明确告知会发生什么；
- 检查失败要给出可读原因（前缀错、密钥错、模型不支持图片），
  不吞异常也不伪造成功。
"""

from __future__ import annotations

#: 预设：base_url 写全前缀；model 选各家已知支持图片输入的模型。
#: 顺序按国内可访问性大致排列，仅作参考，不构成推荐。
#: 预设的核对日期：模型名会随服务商更新而变，
#: 界面上把这个日期显示出来，让"可能过时"这件事是可见的，
#: 而不是让用户以为预填值一定还能用。
VERIFIED_AT = "2026-10-28"

PRESETS = (
    {
        # 首选：V4.1-Flash-1017，官方文档明确"图像理解：支持"。
        # 注意同名系列里 v4-pro 不支持图像理解，不能混用。
        "id": "deepseek",
        "label": "DeepSeek（V4.1 Flash）",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "vision": "confirmed",
        "note": "deepseek-flash 即 V4.1-Flash-1017，支持图像理解；同系列 v4-pro 不支持",
        "source": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/",
    },
    {
        "id": "zhipu",
        "label": "智谱（GLM 视觉）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        # 必须是视觉（VLM）型号：glm-5.3 本身是文本模型，不能识图。
        "model": "glm-5.3-flash",
        "vision": "confirmed",
        "note": "选的是视觉型号；纯文本型号（如不带 flash 的）无法识图",
        "source": "https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash",
    },
    {
        "id": "dashscope",
        "label": "阿里云百炼（通义千问 VL）",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen3-vl-plus",
        "vision": "confirmed",
        "note": "型号名带 VL 表示视觉语言模型；纯文本型号无法识图",
        "source": "https://www.alibabacloud.com/help/model-studio/qwen-api-via-dashscope",
    },
    {
        "id": "ark",
        "label": "火山方舟（豆包视觉）",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-seed-2-1-pro-260915",
        "vision": "confirmed",
        "note": "该型号在方舟的图片理解文档中给出；请以控制台接入点为准",
        "source": "https://docs.volcengine.com/docs/ark/image-understanding",
    },
    {
        "id": "moonshot",
        "label": "Moonshot（Kimi 视觉）",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "kimi-k3.1-pro",
        "vision": "confirmed",
        "note": "官方视觉模型文档中明确支持图片与视频输入",
        "source": "https://platform.kimi.com/docs/guide/use-kimi-vision-model",
    },
    {
        "id": "custom",
        "label": "自定义（自行填写前缀与模型）",
        "base_url": "",
        "model": "",
        "vision": "unverified",
        "note": "任何 OpenAI 兼容的视觉接口都可以接入；模型名请照抄控制台并确认支持图片",
        "source": "",
    },
)


def preset_by_id(preset_id):
    """按 id 取预设；未知返回 None。"""
    for item in PRESETS:
        if item["id"] == preset_id:
            return dict(item)
    return None


def public_presets():
    """给界面用的预设列表（纯数据，不含任何密钥）。"""
    return [dict(item) for item in PRESETS]


#: 检查用提示词：只要能通、能读图即可，越小越省费用。
PROBE_PROMPT = "只回答两个字：可以"

#: 检查用最小图片（1x1 白色 PNG）。
_PROBE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def _classify_error(status, body):
    """把失败归类成用户能看懂的中文原因。"""
    text = (body or "").lower()
    if status in (401, 403):
        return "密钥无效或没有权限"
    if status == 404:
        return "前缀或模型名不对（接口路径不存在）"
    if status == 429:
        return "额度不足或触发限流"
    if status and status >= 500:
        return "服务端异常，可能是临时故障"
    if "model" in text and ("not" in text or "unsupported" in text):
        return "该模型不支持图片输入，请换视觉模型"
    return "请求失败（状态码 %s）" % (status,)


def probe(base_url, model, api_key, timeout=20.0):
    """真实发起一次最小视觉请求，验证前缀/密钥/模型三者是否可用。

    返回 {"ok": bool, "reason": str, "status": int|None}。
    **会外发一张 1x1 图片**——调用方必须先取得用户同意。
    """
    if not isinstance(base_url, str) or not base_url.strip():
        return {"ok": False, "reason": "缺少 API 前缀", "status": None}
    if not isinstance(model, str) or not model.strip():
        return {"ok": False, "reason": "缺少模型名", "status": None}
    if not isinstance(api_key, str) or not api_key.strip():
        return {"ok": False, "reason": "缺少 API 密钥", "status": None}
    import json
    import urllib.error
    import urllib.request

    payload = {
        "model": model.strip(),
        "max_tokens": 8,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROBE_PROMPT},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + _PROBE_PNG_B64}},
            ],
        }],
    }
    # 与前缀已带 /v1 的写法兼容：否则会拼成 /v1/v1/chat/completions。
    root = base_url.rstrip("/")
    endpoint = (root + "/chat/completions" if root.endswith("/v1")
                else root + "/v1/chat/completions")
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key.strip(),
        },
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:  # 带状态码的失败
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return {"ok": False, "reason": _classify_error(exc.code, body),
                "status": exc.code}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False,
                "reason": "无法连接（%s）" % (type(exc).__name__,),
                "status": None}
    if status != 200:
        return {"ok": False, "reason": _classify_error(status, body),
                "status": status}
    # 能返回内容即认为可用；具体内容不参与判定，避免把回答当凭证。
    try:
        json.loads(body)
    except ValueError:
        return {"ok": False, "reason": "返回不是 JSON，可能前缀指向了网页",
                "status": status}
    # 这次请求**带了图片**并成功了，所以它同时证明了该模型能接受图片输入。
    # 这是本项目唯一可信的"视觉能力"证据：预设里的型号名可能过时，
    # 用户勾选的"支持图片"也只是声明，只有真实请求能证伪。
    return {"ok": True, "reason": "连通正常，且已确认该模型可接受图片输入",
            "status": status, "vision_ok": True}
