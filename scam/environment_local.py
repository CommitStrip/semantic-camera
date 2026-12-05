"""environment_local.py —— 用本地理解模型做环境识别。

为什么需要：环境基线默认走 `LocalOllama`，它要求本机运行 Ollama 服务。
在未安装 Ollama 的机器上基线永远建不起来，"按变化跳过检测"的策略因此
从不生效（已实测：进程无、端口 11434 不通、基线状态恒为 required）。

本模块复用项目已有的本地理解模型（数据不出本机，接口与其他 provider 对齐），
把它的散文输出解析成环境档案。

实测依据（同一画面，三种提示词各跑多次）：
- 要求严格 JSON → 空输出，或 "床头柜上的物品" 连续重复 12 次以上；
- 要求编号列表 → "书架上的物品" 重复 3 次；
- **要求"五个问题、每行一个"的散文格式 → 三次全部成功，五个字段齐全，零重复。**

1B 参数模型无法稳定产出严格 JSON，因此这里不要求 JSON，改为
**散文格式 + 稳健解析**，并对解析结果做完整性校验（缺字段即失败，
绝不拿半份档案当基线）。
"""

from __future__ import annotations

#: 散文格式的字段名（与提示词严格一致）。
FIELDS = ("场景类型", "画面要素", "照明情况", "风险提示", "建议关注区域")

#: 生成提示词：散文五问，明确不要 JSON、不要重复。
#: 不要把这段改成"只输出 JSON"——实测会退化成重复或空输出。
PROMPT = (
    "用简短中文回答五个问题，每行一个，格式“名称：内容”，"
    "不要输出JSON，不要重复：\n"
    "场景类型：\n画面要素：\n照明情况：\n风险提示：\n建议关注区域：")


def parse_prose(text):
    """把散文五行解析成环境档案字段；缺字段返回 None（不拼凑）。

    只接受"名称：内容"形式。重复字段取**第一次**出现（模型偶发重复时
    保留首个，不累积垃圾）。
    """
    if not isinstance(text, str) or not text.strip():
        return None
    parsed = {}
    for line in text.splitlines():
        line = line.strip()
        if "：" in line:
            name, value = line.split("：", 1)
        elif ":" in line:
            name, value = line.split(":", 1)
        else:
            continue
        name = name.strip().lstrip("-*0123456789. ").strip()
        if name in FIELDS and name not in parsed:
            parsed[name] = value.strip()
    if any(name not in parsed or not parsed[name] for name in FIELDS):
        return None
    return parsed


def to_profile(parsed):
    """把解析结果映射为环境档案结构（与既有 _validate_profile 对齐）。"""
    if not parsed:
        return None
    # 画面要素按常见分隔符切成条目；切不动就整句作为单条，不伪造数量。
    raw = parsed["画面要素"]
    items = [part.strip() for part in raw.replace("、", ",").split(",")]
    elements = [item for item in items if item][:32]
    if not elements:
        elements = [raw]
    zones = [parsed["建议关注区域"]]
    return {
        "scene_type": parsed["场景类型"],
        "elements": elements,
        "lighting": parsed["照明情况"],
        "risk_notes": parsed["风险提示"],
        "suggested_zones": zones,
    }


class LocalProseEnvironment:
    """把本地理解模型的散文输出包装成环境识别 provider。

    接口与其他 provider 一致：`understand(prompt, frames_b64, context)`。
    但**忽略调用方传入的 prompt**，改用本模块的散文提示词——
    因为严格 JSON 提示词在本模型上会失败。这一点必须显式，不能静默改写。
    """

    name = "local"

    def __init__(self, model, *, prompt=None):
        self.model = model
        self.prompt = prompt or PROMPT
        self.prompt_overridden = True

    def understand(self, prompt=None, frames_b64=None, context=None):
        """返回档案 dict；任何一步失败返回 None。

        返回**档案本身**而不是包一层：调用方用 _extract_json 取结果，
        它接受 dict；包一层会导致校验拿到没有字段的外壳而判 invalid
        （已实测复现）。
        """
        if not frames_b64:
            return None
        result = self._call_model(frames_b64, context or {})
        if result is None:
            return None
        text = ""
        if isinstance(result, dict):
            text = result.get("text") or result.get("description") or ""
        elif isinstance(result, str):
            text = result
        if not text.strip():
            return None
        return to_profile(parse_prose(text))

    def _call_model(self, frames_b64, context):
        """按模型接口调用；失败返回 None（绝不伪造结果）。

        收敛链实际注入的是 L3 后端（只有 understand_frames，接受 BGR 帧），
        而裸 provider 用 understand（接受 base64）。两种都要支持，
        否则真实链路里环境识别永远失败。
        """
        understand = getattr(self.model, "understand", None)
        if callable(understand):
            try:
                return understand(self.prompt, frames_b64, context=context)
            except Exception:  # noqa: BLE001
                return None
        frames_method = getattr(self.model, "understand_frames", None)
        if callable(frames_method):
            frames = self._decode_frames(frames_b64)
            if not frames:
                return None
            try:
                return frames_method(self.prompt, frames, None)
            except Exception:  # noqa: BLE001
                return None
        return None

    @staticmethod
    def _decode_frames(frames_b64):
        """base64 → BGR 帧；任一帧解不出来就整体失败（不跳过、不补假帧）。"""
        try:
            import base64

            import cv2
            import numpy as np
        except Exception:  # noqa: BLE001
            return []
        decoded = []
        for item in frames_b64:
            try:
                raw = base64.b64decode(item)
                frame = cv2.imdecode(np.frombuffer(raw, np.uint8),
                                     cv2.IMREAD_COLOR)
            except Exception:  # noqa: BLE001
                return []
            if frame is None:
                return []
            decoded.append(frame)
        return decoded
