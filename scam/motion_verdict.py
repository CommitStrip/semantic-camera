"""motion_verdict.py —— 让理解模型判定"这次运动值不值得描述"。

为什么需要它：几何门控（帧差面积、质心位移）只能看出"像素动了多少"，
分不清树枝随风摆动和人弯腰捡东西——两者面积相近、质心都近似不动。
真正能分辨的只有**看到画面的一方**。所以门控只做粗筛，
把"可能是真活动"的候选交给模型，由它回答值不值得记一笔。

设计约束：
- 判定必须便宜：单张缩略图 + 极短输出，不让判定本身变成主要开销。
- 失败即放行：模型不可用时宁可多记一条，也不静默丢掉真实活动。
"""

from __future__ import annotations

import re

VERDICT_PROMPT = (
    "这是一路监控摄像头的画面。请只回答一个问题："
    "画面里的变化是否值得作为一条事件记录下来？\n"
    "值得记录的：有人、车辆、动物等活动物体进入或移动，有人在做动作。\n"
    "不值得记录的：光线明暗变化、树枝/窗帘随风摆动、摄像头噪点、"
    "树叶阴影晃动这类自然的持续抖动。\n"
    "只回答一个字：值得 / 不值得。不要解释。"
)

_YES = re.compile(r"值得")
_NO = re.compile(r"不值得")


def parse_verdict(text):
    """解析模型回答；无法判断时返回 None（调用方按放行处理）。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    # 先查否定词："不值得"里也含"值得"，顺序不能反。
    if _NO.search(raw):
        return False
    if _YES.search(raw):
        return True
    return None


def ask(l3_client, frame_bgr, *, prompt=None):
    """问模型这一帧值不值得记录。返回 True/False/None（None=判不了，放行）。"""
    if l3_client is None or frame_bgr is None:
        return None
    understand = getattr(l3_client, "understand_frames", None)
    if not callable(understand):
        return None
    try:
        result = understand(prompt or VERDICT_PROMPT, [frame_bgr])
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(result, dict) or result.get("error"):
        return None
    text = result.get("text") or result.get("content") or ""
    return parse_verdict(text)