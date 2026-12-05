"""review_matrix_check.py —— 描述的可机检项（幻觉/编造时间/空描述）。

从 `scripts/review_matrix.py` 提取，供脚本与测试共用。
只做**可机检**的部分：语义是否正确必须人工判断，这里不伪装准确率。
"""

from __future__ import annotations

import re

#: 中文词 → 对应的检出类别别名（含英文类别名）。
#: 不建映射会误报：真实检出 person、描述写「人员」，直接比字符串会判幻觉。
OBJECT_ALIASES = {
    "人": ("person", "people", "human", "行人"),
    "车": ("car", "vehicle", "truck", "bus"),
    "狗": ("dog",),
    "猫": ("cat",),
    "包": ("bag", "backpack", "handbag"),
    "箱子": ("suitcase", "box"),
    "自行车": ("bicycle", "bike"),
    "摩托": ("motorcycle",),
    "杯子": ("cup", "bottle"),
    "手机": ("cell phone", "phone"),
    "椅子": ("chair",),
    "桌子": ("dining table", "table"),
    "门": ("door",),
    "窗": ("window",),
}

OBJECT_WORDS = tuple(OBJECT_ALIASES)

#: 时间表述：模型常凭空编造年份/时刻。
TIME_PATTERN = re.compile(
    r"(19|20)\d{2}\s*年|\d{1,2}\s*[时点]\s*\d{0,2}\s*分?|凌晨|深夜|傍晚|正午")


#: 只检测人的模型（如 person-detector）能覆盖的类别别名。
#: 这类模型检不出桌子、窗、门——描述里提到它们**不是幻觉**。
PERSON_ONLY_ALIASES = frozenset((
    "person", "people", "human", "行人", "人员", "人物", "男子", "女子",
    "男人", "女人", "小孩", "儿童", "人",
))


def check_description(text, *, observed_classes,
                      detection_available=True, detector_classes=None):
    """单条描述的可机检项；返回问题清单（空表示未发现问题）。

    detection_available=False 表示本次运行没有对象检测：
    此时**无法证明**描述中的对象不存在，不得判为幻觉（缺证据≠有反证）。

    detector_classes：该检测器**能输出**的类别别名集合。给了就只对
    这些类别判幻觉——只检人的模型检不出桌子/窗/门，描述里提到它们
    不是幻觉（曾因此大量误报）。
    """
    issues = []
    if not isinstance(text, str) or not text.strip():
        return ["empty_description"]
    observed_lower = " ".join(str(c).lower() for c in observed_classes)
    covered = (set(detector_classes) if detector_classes is not None
               else None)
    for word, aliases in (OBJECT_ALIASES.items() if detection_available
                          else ()):
        if word not in text:
            continue
        if any(alias.lower() in observed_lower for alias in aliases):
            continue
        if covered is not None:
            # 检测器覆盖不到这个类别 → 无从证伪，不判幻觉。
            if not any(alias.lower() in covered for alias in aliases):
                continue
        issues.append("unobserved_object:" + word)
    if TIME_PATTERN.search(text):
        issues.append("fabricated_time")
    return issues


#: 判定"漏述"的亮度阈值：帧内最大像素值达到该值，说明画面里有明显物体。
UNDERDESCRIBED_MAX_PIXEL = 200

#: 视为"说没有内容"的表述。
_EMPTY_PHRASES = ("没有可观察", "不确定。", "细节不足", "无法判断")


def is_underdescribed(text, frame_bgr):
    """描述声称画面为空、但帧里确有明显物体 → 返回 True。

    这是把"语义是否贴合画面"变成可机检的一条：只覆盖**漏述**，
    不覆盖"说错了是什么"。没有帧时无从判断，返回 False（缺证据≠有反证）。
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not any(phrase in stripped for phrase in _EMPTY_PHRASES):
        return False
    if frame_bgr is None:
        return False
    try:
        maximum = int(frame_bgr.max())
    except (AttributeError, TypeError, ValueError):
        return False
    return maximum >= UNDERDESCRIBED_MAX_PIXEL
