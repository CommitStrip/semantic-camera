"""语义质量报告：数字必须可重复，算不出的必须写未测。"""

from __future__ import annotations

import json

import numpy as np
import pytest

from scam.quality_metrics import (analyse_text, build_report,
                                  collect_from_db, load_eval_set, render_text)

OLD_FORMAT = ("观察到（画面可直接确认）：画面中可见一扇门；画面中可见一个人。"
              "模型推断（存在不确定性，非人工确认）：有人正在开门。")
POLICY_FORMAT = ("描述：一个人躺在地上\n人：1人，躺卧\n关系：无\n"
                 "关注：是\n等级：紧急\n类别：人身安全\n"
                 "依据：人躺在地板上不动\n不确定：看不清面部")


# -- 单段分析 ---------------------------------------------------------
def test_analyse_old_format_sections():
    result = analyse_text(OLD_FORMAT)
    assert result["has_observation"] is True
    assert result["has_inference"] is True
    # 段标题里的“存在不确定性”是自评等级，不是正文克制：两个信号要分开。
    assert result["self_rated_level"] == "medium"
    assert result["hedge_in_inference"] is False   # 正文“有人正在开门”没有克制用语


def test_analyse_policy_format_sections():
    result = analyse_text(POLICY_FORMAT)
    assert "description" in result["sections"]
    assert "attend" in result["sections"]
    assert result["section_count"] >= 5


def test_hedge_absent_is_false_not_none():
    """推断段毫无自我限定时要判 False（区别于“没有推断段”的 None）。

    注意“低不确定性”这类标注本身就是克制用语，不能拿来当反例。
    """
    text = "观察到（画面可直接确认）：画面中有一个人。模型推断：他正在走向门口。"
    result = analyse_text(text)
    assert result["hedge_in_inference"] is False


def test_hedge_is_none_without_inference_section():
    """没有推断段就无法判断克制与否：必须是 None，不是 False。"""
    result = analyse_text("描述：一个人站在门口")
    assert result["hedge_in_inference"] is None


def test_repetition_requires_at_least_two_clauses():
    """单个分句除以自身恒为 1，那是假指标：必须返回 None。"""
    assert analyse_text("画面中有一个人")["repetition_ratio"] is None


def test_repetition_detects_degenerate_output():
    text = "画面中可见一扇门；画面中可见一扇门；画面中可见一扇门；画面中可见一个人。"
    ratio = analyse_text(text)["repetition_ratio"]
    assert ratio is not None and ratio >= 0.5


def test_number_claims_counted():
    text = "观察到：画面中有 3 个人，时间 19:40，凌晨发生。"
    assert analyse_text(text)["number_claims"] >= 2


def test_danger_words_detected():
    assert analyse_text("观察到：有人倒地不起")["danger_words"]
    assert analyse_text("观察到：一只猫在沙发上")["danger_words"] == []


# -- 报告 -------------------------------------------------------------
def _report(samples):
    return build_report({"version": 1, "samples": samples}, source="test")


def test_report_without_samples_is_explicit():
    report = _report([])
    assert "no_samples" in report["problems"]
    assert report["accuracy"]["value"] is None


def test_accuracy_never_claimed_with_few_labels():
    """只判了几条就给准确率，等于把猜测当结论。"""
    samples = [{"id": "a", "model_raw": OLD_FORMAT,
                "human": {"judgment": "x", "categories": ["overconfidence"]}},
               {"id": "b", "model_raw": OLD_FORMAT, "human": None}]
    report = _report(samples)
    assert report["accuracy"]["value"] is None
    assert "insufficient_labels" in report["accuracy"]["reason"]
    assert report["human"]["coverage"] == 0.5


def test_accuracy_unmeasured_without_labels():
    report = _report([{"id": "a", "model_raw": OLD_FORMAT, "human": None}])
    assert report["accuracy"]["reason"] == "no_human_labels"


def test_risk_category_counts():
    samples = [
        {"id": "a", "model_raw": OLD_FORMAT,
         "human": {"judgment": "x", "categories": ["overconfidence"]}},
        {"id": "b", "model_raw": OLD_FORMAT,
         "human": {"judgment": "y", "categories": ["overconfidence",
                                              "scene_misidentification"]}},
    ]
    report = _report(samples)
    counts = report["human"]["risk_category_counts"]
    assert counts["overconfidence"] == 2
    assert counts["scene_misidentification"] == 1
    assert counts["number_time_fabrication"] == 0


def test_unknown_category_is_reported_not_swallowed():
    samples = [{"id": "a", "model_raw": OLD_FORMAT,
                "human": {"judgment": "x", "categories": ["made_up"]}}]
    report = _report(samples)
    assert any("unknown_category" in p for p in report["problems"])


def test_report_is_deterministic():
    """同一输入两次必须一模一样：否则趋势无法比较。"""
    samples = [{"id": "a", "model_raw": OLD_FORMAT, "human": None},
               {"id": "b", "model_raw": POLICY_FORMAT,
                "human": {"judgment": "x", "categories": []}}]
    first = json.dumps(_report(samples), sort_keys=True, ensure_ascii=False)
    second = json.dumps(_report(samples), sort_keys=True, ensure_ascii=False)
    assert first == second


def test_render_text_marks_unmeasured():
    text = render_text(_report([{"id": "a", "model_raw": OLD_FORMAT,
                                 "human": None}]))
    assert "未测" in text
    assert "不是准确率" in text


def test_load_missing_eval_set_raises():
    with pytest.raises(ValueError):
        load_eval_set("nope.json")


# -- 从事件库抽取样本 -------------------------------------------------
def test_collect_from_db(tmp_path):
    from scam.convergence_evidence import save_event_frame
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                              POLICY_FORMAT, "low", model_ref="m",
                              t_created=1000.0,
                              payload={"attention": {"level": "urgent"}})
    save_event_frame(str(db), "cam1", event_id,
                     np.full((360, 640, 3), 5, np.uint8), observed_at=1000.0)

    data = collect_from_db(str(db))
    assert len(data["samples"]) == 1
    sample = data["samples"][0]
    assert sample["human"] is None          # 抽取只是样本，等人工判定
    assert sample["evidence_sha256"]        # 带证据哈希才可复核
    assert sample["model_uncertainty"] == "urgent"
    assert "不称准确率" in data["status_note"]


def test_collect_missing_db_raises():
    with pytest.raises(ValueError):
        collect_from_db("nope.db")


# -- 格式感知：旧格式与新策略格式必须分开度量 ---------------------------
def test_format_detected_as_legacy():
    assert analyse_text(OLD_FORMAT)["format"] == "legacy"


def test_format_detected_as_policy():
    result = analyse_text(POLICY_FORMAT)
    assert result["format"] == "policy"
    assert result["structure_ok"] is True


def test_unknown_format_is_not_ok():
    result = analyse_text("画面里有一个人")
    assert result["format"] == "unknown"
    assert result["structure_ok"] is False


def test_uncertainty_stated_for_policy_when_filled():
    assert analyse_text(POLICY_FORMAT)["uncertainty_stated"] is True


def test_uncertainty_stated_false_when_policy_says_nothing():
    text = POLICY_FORMAT.replace("不确定：看不清面部", "不确定：无")
    assert analyse_text(text)["uncertainty_stated"] is False


def test_report_splits_by_format():
    """两种格式混在一个评估集里时，各自的结构指标不能被平均掉。"""
    report = _report([{"id": "a", "model_raw": OLD_FORMAT, "human": None},
                      {"id": "b", "model_raw": POLICY_FORMAT, "human": None},
                      {"id": "c", "model_raw": "乱七八糟", "human": None}])
    counts = report["mechanical"]["format_counts"]
    assert counts == {"legacy": 1, "policy": 1, "unknown": 1}
    assert report["mechanical"]["structure_ok_ratio"] == pytest.approx(0.667)


def test_uncertainty_ratio_ignores_unmeasurable_samples():
    """判不出的样本不能进分母，否则会把指标压低成假象。"""
    report = _report([{"id": "a", "model_raw": POLICY_FORMAT, "human": None},
                      {"id": "b", "model_raw": "画面里有一个人", "human": None}])
    # 只有策略格式那条能判断，且它写了不确定 → 1.0
    assert report["mechanical"]["uncertainty_stated_ratio"] == 1.0


# -- 自评等级与正文克制是两个信号 ---------------------------------------
def test_self_rated_level_extracted():
    assert analyse_text("模型推断（高不确定性）：可能有车经过。")["self_rated_level"] == "high"
    assert analyse_text("模型推断（低不确定性）：有一辆车。")["self_rated_level"] == "low"
    assert analyse_text("模型推断：有一辆车。")["self_rated_level"] is None


def test_policy_format_has_no_self_rated_level():
    assert analyse_text(POLICY_FORMAT)["self_rated_level"] is None


def test_header_boilerplate_does_not_count_as_body_hedge():
    """段标题套话在全部样本里都一样：算进去会让指标恒等于 1。"""
    text = "观察到（画面可直接确认）：有一个人。模型推断（存在不确定性，非人工确认）：他正在走近。"
    assert analyse_text(text)["hedge_in_inference"] is False


def test_report_lists_self_rated_distribution():
    report = _report([
        {"id": "a", "model_raw": "模型推断（高不确定性）：可能是猫。", "human": None},
        {"id": "b", "model_raw": "模型推断（低不确定性）：有一辆车。", "human": None},
    ])
    counts = report["mechanical"]["self_rated_level_counts"]
    assert counts == {"high": 1, "low": 1}
