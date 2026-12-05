"""人工复核桥接：导出可填表、回读计分、覆盖率不得凭空假设。"""

from __future__ import annotations

import io
import json

import pytest

from scam.review_labels import (COLUMNS, VERDICTS, export_template, load_labels,
                                score)


PENDING = [
    {"description_id": "d1", "event_id": "e1", "text": "画面中有一名人员",
     "observed_classes": ["person"], "verdict": None},
    {"description_id": "d2", "event_id": "e1", "text": "有一张桌子",
     "observed_classes": ["person"], "verdict": None},
]


# -- 导出 -------------------------------------------------------------
def test_export_template_has_fill_columns():
    buffer = io.StringIO()
    export_template(PENDING, handle=buffer)
    header = buffer.getvalue().splitlines()[0]
    for column in COLUMNS:
        assert column in header


def test_export_template_keeps_existing_verdict():
    item = dict(PENDING[0], verdict="correct", note="已看")
    buffer = io.StringIO()
    export_template([item], handle=buffer)
    assert "correct" in buffer.getvalue()
    assert "已看" in buffer.getvalue()


def test_export_template_handles_empty_list():
    buffer = io.StringIO()
    export_template([], handle=buffer)
    assert buffer.getvalue().strip().splitlines()[0] == ",".join(COLUMNS)


# -- 回读 -------------------------------------------------------------
def _csv_text(rows):
    import csv
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(COLUMNS))
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue()


def test_load_labels_rejects_unknown_verdict():
    """乱写的判断值必须拒绝：否则"看起来判过了"却无从解释。"""
    text = _csv_text([{"description_id": "d1", "verdict": "maybe"}])
    items, problems = load_labels(text)
    assert items == []
    assert any("unknown_verdict" in p for p in problems)


def test_load_labels_requires_columns():
    items, problems = load_labels("foo,bar\n1,2\n")
    assert items == []
    assert any("missing_columns" in p for p in problems)


def test_load_labels_normalises_case():
    text = _csv_text([{"description_id": "d1", "verdict": "Correct"}])
    items, problems = load_labels(text)
    assert problems == []
    assert items[0]["verdict"] == "correct"


# -- 计分 -------------------------------------------------------------
def test_score_counts_unjudged_separately():
    """未判不等于正确：必须单独计数，且整体不算完成。"""
    items = [{"description_id": "d1", "verdict": "correct"},
             {"description_id": "d2", "verdict": None}]
    report = score(items)
    assert report["total"] == 2
    assert report["judged"] == 1
    assert report["unjudged"] == 1
    assert report["accuracy"] == 1.0        # 只在已判条目上算
    assert report["human_review"] == "partial"


def test_score_all_judged_is_done():
    items = [{"description_id": "d1", "verdict": "correct"},
             {"description_id": "d2", "verdict": "hallucination"}]
    report = score(items)
    assert report["human_review"] == "done"
    assert report["accuracy"] == 0.5
    assert report["hallucination_rate"] == 0.5


def test_score_nothing_judged_gives_no_rate():
    """一条都没判时不给比率，而不是给 0——0 会被读成"零错误"。"""
    report = score([{"description_id": "d1", "verdict": None}])
    assert report["accuracy"] is None
    assert report["hallucination_rate"] is None
    assert report["human_review"] == "partial"


def test_score_unknown_verdict_excluded_from_decidable():
    items = [{"description_id": "d1", "verdict": "unknown"},
             {"description_id": "d2", "verdict": "correct"}]
    report = score(items)
    assert report["unknown"] == 1
    assert report["decidable"] == 1
    assert report["accuracy"] == 1.0


def test_verdict_vocabulary_is_fixed():
    assert set(VERDICTS) == {"correct", "incorrect", "hallucination", "unknown"}


# -- 覆盖率：不得凭空假设 ---------------------------------------------
def test_check_description_skips_unsupported_classes():
    """只检人的检测器检不出桌子；提到桌子不是幻觉。"""
    from scam.review_matrix_check import check_description
    issues = check_description(
        "画面里有一张桌子和一名人员",
        observed_classes=["person"], detection_available=True,
        detector_classes=["person"])
    assert "unobserved_object:桌子" not in issues


def test_check_description_flags_within_coverage():
    from scam.review_matrix_check import check_description
    issues = check_description(
        "画面里有两个人",
        observed_classes=[], detection_available=True,
        detector_classes=["person"])
    assert "unobserved_object:人" in issues


def test_review_matrix_marks_unknown_coverage():
    """拿不到检测器类别时必须承认"检查被削弱"，不能默认全知。"""
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "review_matrix_script",
        str(Path(__file__).resolve().parents[1] / "scripts" / "review_matrix.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._detector_classes(None, None) == frozenset()
    assert module._detector_classes("person,car", None) == frozenset(
        {"person", "car"})

# -- 场景预期核对 -----------------------------------------------------
def test_static_expectation_ignores_first_frame_keyframe():
    """静止场景的预期不是"零事件"：启动首帧关键帧会建立 1 个事件，
    那是正常行为。真正要保证的是没有由变化触发的新事件。
    """
    import scripts.p5_scenarios as scn
    assert scn.expectation_ok("static", 1, 0) is True
    assert scn.expectation_ok("static", 1, 3) is False
    assert scn.expectation_ok("static", 5, 0) is True


def test_static_expectation_unknown_when_unmeasurable():
    """查不出变化计数时不下结论，而不是默认通过。"""
    import scripts.p5_scenarios as scn
    assert scn.expectation_ok("static", 1, None) is None
    assert scn.expectation_ok("static", 1, -1) is None


def test_moving_scenarios_expect_at_least_one_event():
    import scripts.p5_scenarios as scn
    for name in ("slow_move", "door", "multi_person", "occlusion"):
        assert scn.expectation_ok(name, 1, 0) is True
        assert scn.expectation_ok(name, 0, 0) is False


def test_static_expectation_text_matches_behaviour():
    """预期文案不能还说"零事件"，否则读报告的人会以为行为错了。"""
    import scripts.p5_scenarios as scn
    text = scn.EXPECTATIONS["static"]
    assert "首帧" in text
    assert "零事件" not in text


def test_all_ten_scenarios_have_expectations():
    import scripts.p5_scenarios as scn
    assert len(scn.EXPECTATIONS) == 10

# -- tokenizer 正则修正 -------------------------------------------------
def test_load_tokenizer_passes_regex_fix():
    """transformers 5.x 明确警告：该 tokenizer 正则配置不正确会导致错误分词。
    本地理解链用的正是这个模型，分词错了直接影响理解质量。
    """
    from scam.models import _load_tokenizer

    class FakeTokenizer:
        calls = []

        @classmethod
        def from_pretrained(cls, path, **kwargs):
            cls.calls.append(kwargs)
            return object()

    _load_tokenizer(FakeTokenizer, "some-model")
    assert FakeTokenizer.calls[-1].get("fix_mistral_regex") is True


def test_load_tokenizer_falls_back_on_older_versions():
    """旧版本不认识这个关键字参数：必须退回原调用，不能起不来。"""
    from scam.models import _load_tokenizer

    class OldTokenizer:
        calls = []

        @classmethod
        def from_pretrained(cls, path, **kwargs):
            cls.calls.append(kwargs)
            if "fix_mistral_regex" in kwargs:
                raise TypeError("unexpected keyword argument")
            return object()

    result = _load_tokenizer(OldTokenizer, "some-model")
    assert result is not None
    assert len(OldTokenizer.calls) == 2
    assert "fix_mistral_regex" not in OldTokenizer.calls[-1]

# -- 机检提示（写 note，不写 verdict） ------------------------------
def test_export_writes_machine_hints_into_note_only():
    """机检结论只进 note，verdict 必须留空——判断仍然由人给出。"""
    issues = [{"description_id": "d2", "issues": ["unobserved_object:门"]}]
    buffer = io.StringIO()
    export_template(PENDING, handle=buffer, auto_issues=issues)
    import csv
    rows = list(csv.DictReader(io.StringIO(buffer.getvalue())))
    assert rows[0]["verdict"] == ""
    assert rows[0]["note"] == ""
    assert rows[1]["verdict"] == ""
    assert "[机检]" in rows[1]["note"]
    assert "unobserved_object:门" in rows[1]["note"]


def test_export_keeps_existing_note_with_hint():
    item = dict(PENDING[1], note="人工备注")
    issues = [{"description_id": "d2", "issues": ["fabricated_time"]}]
    buffer = io.StringIO()
    export_template([item], handle=buffer, auto_issues=issues)
    assert "人工备注" in buffer.getvalue()
    assert "[机检] fabricated_time" in buffer.getvalue()
