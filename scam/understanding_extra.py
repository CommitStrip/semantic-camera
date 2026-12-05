"""understanding_extra.py —— 一次调用，多个产出。

问题（用户指出）：我们让模型只做一件事——描述。但同一次看图，模型还能给出
"有几个人、什么姿态、彼此什么关系"。这些都是下游真正要用的信息，而再问一次
就是浪费一次调用。

做法：把输出约束成固定三段，机器可解析：

    描述：一句话说明发生了什么
    人：几个人，各自站着/坐着/躺卧/蹲着（看不清就写不清楚）
    关系：人与人之间或与物体的位置关系；没有就写无

**解析失败不猜**：宁可只存原文，也不把猜测塞进结构化字段。
"""

from __future__ import annotations

import re

# 通用化（第 11 轮）：主字段改为「对象」，不再假定画面里都是人。
# 「人」保留为**兼容别名**——历史记录里存的是旧字段，解析仍要能读；
# 新记录一律写「对象」。
SECTIONS = ("描述", "对象", "关系")
LEGACY_ALIASES = {"对象": ("人",)}
ENTITY = "scam.understanding-extra/v1"

PROMPT = (
    "看这张监控画面，严格按三行回答，每行只写一行文字：\n"
    "描述：一句话说明画面里发生了什么；\n"
    "对象：画面里有哪些对象（人、车辆、动物、设备、货物或其他），"
    "各自数量与状态（站着/坐着/行驶/静止…），看不清就写看不清；\n"
    "关系：对象之间的位置或交互关系，没有就写无。\n"
    "只写画面里看得见的内容，不要编造身份、时间或地点。"
)

_PATTERNS = {name: re.compile(r"^\s*" + name + r"\s*[:：]\s*(.*)$")
             for name in SECTIONS}
# 兼容别名：旧记录写的是「人：」，新解析器仍要能读。
for _name, _aliases in LEGACY_ALIASES.items():
    for _alias in _aliases:
        _PATTERNS.setdefault(_alias, re.compile(
            r"^\s*" + _alias + r"\s*[:：]\s*(.*)$"))

#: 姿态词表：只做**保守**归类，识别不到就是 unknown。
_POSTURES = (
    ("躺", ("躺", "卧", "倒地", "趴")),
    ("坐", ("坐",)),
    ("蹲", ("蹲",)),
    ("跪", ("跪",)),
    ("站", ("站", "立")),
)

#: 中文数词：模型几乎总是写“一个人/两个人”，只认阿拉伯数字会全部漏掉。
_CN_NUMBERS = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
               "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _count_people(text):
    """从任意一段里抽取人数；阿拉伯数字与中文数词都认。"""
    match = re.search(r"(\d+)\s*(?:人|个)", text)
    if match:
        return int(match.group(1))
    match = re.search(r"([一两二三四五六七八九十])\s*(?:个人|人)", text)
    if match:
        return _CN_NUMBERS.get(match.group(1))
    return None


def parse(text):
    """解析三段输出。返回 (extra, problems)。problems 非空表示不合格。"""
    extra = {"schema": ENTITY, "description": "", "objects_text": "",
             "people_count": None,
             "postures": [], "posture": None, "relations": "",
             "raw": str(text or "")}
    sections = {name: "" for name in SECTIONS}
    # 兼容别名：旧记录/旧提示词写「人：」，一并收进「对象」。
    alias_target = {alias: canonical
                    for canonical, aliases in LEGACY_ALIASES.items()
                    for alias in aliases}
    for line in str(text or "").splitlines():
        for name, pattern in _PATTERNS.items():
            match = pattern.match(line)
            if match:
                canonical = alias_target.get(name, name)
                if not sections.get(canonical):
                    sections[canonical] = match.group(1).strip()
    extra["description"] = sections["描述"]
    extra["relations"] = sections["关系"]
    objects_text = sections["对象"]
    extra["objects_text"] = objects_text
    problems = []
    if not sections["描述"]:
        problems.append("missing:描述")
    if not objects_text:
        problems.append("missing:对象")
    # 人数可能只出现在描述里（模型不总是严格分行），三处都看。
    combined = " ".join(value for value in sections.values() if value)
    # 人数仍从文本里抽（很多场景确实关心人数），但**不再要求**画面里有人：
    # 抽不到就是 None，不是 0。
    extra["people_count"] = (_count_people(objects_text)
                             or _count_people(combined))
    # 姿态同理：实测模型常把"站着/躺卧"写进关系行，只在对象行找会大量漏掉。
    # 但记录来源，便于事后知道这个判断是从哪一段来的。
    # 语义约定：姿态**以对象行为准**。实测模型会在描述里写"跪在"、在
    # 对象行写"躺着"，两者冲突时以专门字段为准，避免同一段材料得出两个结论。
    postures = [label for label, words in _POSTURES
                if any(word in objects_text for word in words)]
    posture_source = "对象" if postures else None
    if not postures:
        postures = [label for label, words in _POSTURES
                    if any(word in combined for word in words)]
        if postures:
            posture_source = "其它段"
    extra["postures"] = postures
    extra["posture_source"] = posture_source
    # 只有明确单人时才下单一姿态结论；多人混合不下结论。
    if len(postures) == 1 and extra["people_count"] == 1:
        extra["posture"] = postures[0]
    return extra, problems


def extract_people(text):
    """从任意一段文字里抽人数与姿态（供策略层复用同一套判定）。"""
    text = str(text or "")
    count = _count_people(text)
    postures = [label for label, words in _POSTURES
                if any(word in text for word in words)]
    return count, postures


def build_prompt(base_prompt=None):
    """组合提示词：结构化三段优先；base_prompt 为空时只用三段版。"""
    if not base_prompt:
        return PROMPT
    return base_prompt.rstrip() + "\n" + PROMPT


def describe(extra):
    """人读摘要，用于日志与报告。"""
    if not extra:
        return ""
    parts = []
    if extra.get("people_count") is not None:
        parts.append("%d 人" % extra["people_count"])
    if extra.get("postures"):
        parts.append("姿态：" + "、".join(extra["postures"]))
    if extra.get("relations") and extra["relations"] not in ("无", "没有", ""):
        parts.append("关系：" + extra["relations"])
    return "；".join(parts)
