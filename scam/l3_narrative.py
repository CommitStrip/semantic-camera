"""l3_narrative.py —— 事件叙事层：回答“为什么”与“接下来可能怎样”。

愿景判据：只能回答“是什么、在哪里”的是感知系统；能回答“为什么”和
“接下来会怎样”的，才是语义系统。这一层就是补这句话的能力。

三条硬约束（对应“信任层”）：

1. **它是推断，不是事实**：结果与事件事实分开存放，绝不改写事件本身；
2. **必须给出依据**，且依据只能来自已有观察与描述，不能凭空补画面；
3. **必须显式写出不确定项**；判不出来就写“无法判断”，不许编。

输出严格三段，便于机器校验与人工质询。
"""

from __future__ import annotations

import re
import time

#: 三段固定前缀。要求固定格式是为了**可校验**：缺段即视为不合格，
#: 而不是把一段自由文本当成叙事。
SECTIONS = ("依据", "推断", "不确定")

PROMPT_TEMPLATE = (
    "下面是同一个监控事件按时间顺序的记录。请只用这些材料回答，"
    "不要补充材料里没有的东西，不要编造时间、地点或身份。\n"
    "事件时间区间：{window}\n"
    "检测到的对象：{facts}\n"
    "过程记录（按时间先后）：\n{timeline}\n"
    "最新画面描述：{description}\n"
    "推断只能用来解释材料里已有的事实，不要引入材料中没有的人物、身份、"
    "职业或物品；不确定的部分不要猜。\n"
    "请严格按三行输出：\n"
    "依据：你依据上面哪些内容（只写材料里有的）\n"
    "推断：可能发生了什么、为什么；没有把握就写“无法判断”\n"
    "不确定：你不知道什么\n"
)

_PATTERNS = {
    name: re.compile(r"^\s*" + name + r"\s*[:：]\s*(.*)$")
    for name in SECTIONS
}


def _clock(epoch):
    """把时间戳转成人能读的写法；模型不需要看 epoch 秒。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(epoch)))
    except (TypeError, ValueError, OSError):
        return "未知"


def build_prompt(*, window, facts, description, timeline=None):
    """构造叙事提示词。空材料如实写“无”，不编。

    timeline 是事件内的分段描述 [(起始时刻, 文本), ...]，按时间排好。
    它才是叙事的真正依据：单条描述只能说明某一刻，跨事件的"为什么"
    必须靠过程推出来。为空时退回只给最新那条（旧调用方兼容）。
    """
    if window:
        window_text = "起于 %s，约 %s 秒" % (
            _clock(window[0]),
            int(round(float(window[1]) - float(window[0]))))
    else:
        window_text = "无"
    fact_text = "、".join(str(item) for item in (facts or ())) or "无（未做对象检测）"
    lines = []
    for entry in (timeline or ()):
        try:
            start, text = entry[0], entry[1]
        except (TypeError, IndexError):
            continue
        stamp = _offset_label(window, start)
        body = str(text or "").strip()
        if body:
            lines.append("- %s%s" % (stamp, body))
    timeline_text = "\n".join(lines) if lines else "无分段记录"
    return PROMPT_TEMPLATE.format(window=window_text, facts=fact_text,
                                 timeline=timeline_text,
                                 description=(description or "无"))


def _offset_label(window, start):
    """把分段起点写成"第 N 秒"，模型不需要看 epoch 秒。"""
    try:
        base = float(window[0])
        at = float(start)
    except (TypeError, ValueError, IndexError):
        return ""
    offset = max(0.0, at - base)
    return "第 %d 秒：" % int(round(offset))


def parse_narrative(text):
    """把三段输出解析成字典；返回 (narrative, problems)。

    problems 非空表示这一版叙事不合格——不合格就不入库，
    宁可不写，也不写一段无法质询的推断。
    """
    narrative = {name: "" for name in SECTIONS}
    for line in str(text or "").splitlines():
        for name, pattern in _PATTERNS.items():
            match = pattern.match(line)
            if match and not narrative[name]:
                narrative[name] = match.group(1).strip()
    problems = [name for name in SECTIONS if not narrative[name]]
    return narrative, problems


_UNKNOWN_WORDS = ("无法判断", "不确定", "看不清", "无法确定", "不能确定")


def is_honest_unknown(narrative):
    """叙事是否如实承认了“判不出来”。

    两段都算：推断里写了“无法判断”，或不确定段承认看不清，
    都属于诚实表达——这是统计口径，不是失败。
    """
    narrative = narrative or {}
    for section in ("推断", "不确定"):
        text = narrative.get(section) or ""
        if any(word in text for word in _UNKNOWN_WORDS):
            return True
    return False


def build_payload(narrative, model_ref):
    """叙事入库用的负载：与事实分离，并标明这是推断。"""
    return {
        "layer": "narrative",
        "inference": True,
        "basis": narrative.get("依据") or "",
        "inference_text": narrative.get("推断") or "",
        "unknown": narrative.get("不确定") or "",
        "model_ref": model_ref,
        "honest_unknown": is_honest_unknown(narrative),
    }


def to_text(narrative):
    """人读形式：三段并列，便于逐段质询。"""
    return "\n".join("%s：%s" % (name, (narrative or {}).get(name) or "")
                     for name in SECTIONS)
