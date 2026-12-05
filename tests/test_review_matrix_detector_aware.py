"""机检幻觉：必须按检测器实际能检出的类别判断，否则大量误报。"""

from __future__ import annotations

from scam.review_matrix_check import (
    PERSON_ONLY_ALIASES, check_description)


def test_person_only_detector_does_not_flag_furniture():
    """只检人的模型检不出桌子/窗/门，描述提到它们不是幻觉。

    真实监控帧实测：画面里确实有桌子、窗、门，但检测器只输出 person，
    旧规则把它们全判成幻觉——这是误报。
    """
    issues = check_description(
        "一个人站在有窗户和门的房间里，旁边有一张桌子",
        observed_classes=("person",), detector_classes=PERSON_ONLY_ALIASES)
    assert issues == []


def test_generic_detector_still_flags_unobserved():
    """通用检测器下，未检出的类别仍要判幻觉。"""
    issues = check_description(
        "一个人站在有窗户和门的房间里",
        observed_classes=("person",))
    assert "unobserved_object:门" in issues
    assert "unobserved_object:窗" in issues


def test_person_detected_is_not_hallucination():
    issues = check_description(
        "画面中有一个穿着白色上衣的人",
        observed_classes=("person",), detector_classes=PERSON_ONLY_ALIASES)
    assert issues == []


def test_empty_description_flagged():
    assert check_description("", observed_classes=("person",)) == [
        "empty_description"]


def test_fabricated_time_flagged():
    issues = check_description(
        "2019年凌晨，一个人走过", observed_classes=("person",),
        detector_classes=PERSON_ONLY_ALIASES)
    assert "fabricated_time" in issues


def test_detection_unavailable_never_flags_objects():
    """没有对象检测时无法证伪，不得判幻觉。"""
    issues = check_description(
        "画面里有一只狗和一扇门", observed_classes=(),
        detection_available=False)
    assert issues == []
