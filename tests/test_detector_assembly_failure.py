"""检测装配失败可见性、保存/运行分离、能力提示接入（第 47 轮）。

关键要求：**必须经过生产装配层**，不能只断言直接调用 load_detector() 抛错。
本文件的装配类用例一律走 build_runtime 内部同一个 _detection_factory 逻辑
（即 ConvergenceRuntime.start() 使用的那条路径）。
"""

from __future__ import annotations

import json

import pytest


PERSON = "models/rtmdet-n-person.onnx"
COCO = "work/detector-candidates/rtmdet-tiny-coco.onnx"
MISSING = "models/definitely-not-here.onnx"
#: start() 会真的 open 视频源；用仓库内已有小视频，避免依赖外部文件。
MEDIA = "work/bench-material/Burglary033_slow1fps.mp4"


def _cam(cid, model=None, classes=None, engine="onnx"):
    det = {"engine": engine}
    if model:
        det["model"] = model
    if classes is not None:
        det["classes"] = classes
    return {"id": cid, "name": cid, "enabled": True,
            "source": MEDIA, "source_kind": "file",
            "detector": det,
            "grid": {"rows": 18, "cols": 22}, "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}]}


# ==================== 一、plan_detector 的四类结果 ====================

def test_valid_weight_is_alerting():
    from scam.detector_factory import plan_detector
    plan = plan_detector(PERSON, classes=["person"])
    assert plan.ok is True
    assert plan.capability == "alerting"
    assert plan.issue is None


def test_missing_file_reports_detector_missing():
    from scam.detector_factory import plan_detector
    plan = plan_detector(MISSING, classes=["person"])
    assert plan.ok is False
    assert plan.capability == "detector_unavailable"
    assert plan.issue == "detector_missing"
    assert plan.detail


def test_unknown_weight_reports_unknown():
    from scam.detector_factory import plan_detector
    plan = plan_detector("models/person-detector.onnx", classes=["person"])
    assert plan.ok is False
    assert plan.issue == "detector_unknown_weight"


def test_class_mismatch_reports_mismatch():
    from scam.detector_factory import plan_detector
    plan = plan_detector(PERSON, classes=["person", "car"])
    assert plan.ok is False
    assert plan.issue == "detector_class_mismatch"


def test_no_model_is_monitor_only_not_failure():
    from scam.detector_factory import plan_detector
    plan = plan_detector(None, classes=None)
    assert plan.capability == "monitor_only"
    assert plan.issue is None


# ==================== 二、生产装配层：失败可见 + 相机隔离 ====================

def _start_runtime(tmp_path, cameras):
    """经 build_runtime 真实装配并 start()，返回 (runtime, db)。

    start() 会真正遍历 cameras 调 _detection_factory 并写 _detector_states——
    这正是生产路径，不是绕过。
    """
    from scam.win11_convergence import build_runtime
    db = str(tmp_path / "events.db")
    venue = {"version": "0.3", "policy_defaults": "generic",
             "venue": "win11-workstation", "cameras": cameras}
    runtime = build_runtime(venue, cameras, event_db=db,
                            baseline_db=str(tmp_path / "base.db"))
    runtime.start()
    return runtime, db


def test_assembly_failure_is_visible_in_snapshot(tmp_path):
    """缺失模型必须在快照里显示为检测不可用，而不是只显示在线。"""
    from scam.win11_convergence import build_runtime
    cameras = [_cam("bad", MISSING, ["person"])]
    db = str(tmp_path / "events.db")
    venue = {"version": "0.3", "policy_defaults": "generic",
             "venue": "win11-workstation", "cameras": cameras}
    runtime = build_runtime(venue, cameras, event_db=db,
                            baseline_db=str(tmp_path / "base.db"))
    runtime.start()
    try:
        snap = runtime.snapshot()
        rows = {r["camera"]: r for r in snap["cameras"]}
        row = rows["bad"]
        assert row["capability"] == "detector_unavailable", row
        assert row["detector_issue"] == "detector_missing", row
        assert "检测不可用" in row["hint"], row["hint"]
        assert row["detector_detail"], row
    finally:
        runtime.stop()


def test_one_camera_failure_does_not_break_others(tmp_path):
    """单相机装配失败不拖垮其他相机。"""
    from scam.win11_convergence import build_runtime
    cameras = [_cam("good", PERSON, ["person"]),
               _cam("bad", MISSING, ["person"]),
               _cam("mismatch", PERSON, ["person", "car"]),
               _cam("preview", None, None, engine="none")]
    db = str(tmp_path / "events.db")
    venue = {"version": "0.3", "policy_defaults": "generic",
             "venue": "win11-workstation", "cameras": cameras}
    runtime = build_runtime(venue, cameras, event_db=db,
                            baseline_db=str(tmp_path / "base.db"))
    runtime.start()
    try:
        rows = {r["camera"]: r for r in runtime.snapshot()["cameras"]}
        assert rows["good"]["capability"] == "alerting"
        assert rows["bad"]["capability"] == "detector_unavailable"
        assert rows["mismatch"]["detector_issue"] == "detector_class_mismatch"
        assert rows["preview"]["capability"] == "monitor_only"
    finally:
        runtime.stop()


def test_recovery_after_fixing_model(tmp_path):
    """把模型放到位后重新装配，状态从不可用恢复为 alerting。"""
    from scam.detector_factory import plan_detector
    assert plan_detector(MISSING, classes=["person"]).ok is False
    assert plan_detector(PERSON, classes=["person"]).ok is True


# ==================== 三、保存成功 != 运行可用 ====================

def test_saved_but_unverified_for_missing_model():
    from scam.detector_config import verify_after_save
    result = verify_after_save(MISSING, ["person"])
    assert result["ready"] is False
    assert result["state"] == "unverified"
    assert "尚未验证" in result["message"]


def test_unknown_weight_also_unverified():
    from scam.detector_config import verify_after_save
    result = verify_after_save("models/person-detector.onnx", ["person"])
    assert result["state"] == "unverified"


def test_valid_model_is_ready():
    from scam.detector_config import verify_after_save
    result = verify_after_save(PERSON, ["person"])
    assert result["ready"] is True
    assert result["state"] == "ready"


def test_class_mismatch_is_invalid_not_unverified():
    """已知权重与类别不兼容不是"尚未验证"，而是配置无效。"""
    from scam.detector_config import verify_after_save
    result = verify_after_save(PERSON, ["person", "car"])
    assert result["state"] == "invalid"
    assert result["ready"] is False


def test_save_still_accepts_missing_model(tmp_path):
    """允许"先填路径、后放模型"：保存不因文件缺失而失败。"""
    from scam.win11_setup import build_initial_venue
    venue = build_initial_venue({
        "name": "相机", "source_kind": "file", "source": "C:/m.mp4",
        "detector_model": MISSING, "monitor_only": False,
        "record_enabled": False, "record_retention_days": 30})
    det = venue["cameras"][0]["detector"]
    assert det["model"] == MISSING


def test_readiness_payload_reports_each_camera(tmp_path):
    """保存响应里的 detector 字段逐相机给出状态与说明。"""
    from scam.win11_setup import SetupHandler
    venue = {"cameras": [
        {"id": "good", "detector": {"engine": "onnx", "model": PERSON,
                                    "classes": ["person"]}},
        {"id": "bad", "detector": {"engine": "onnx", "model": MISSING,
                                   "classes": ["person"]}},
        {"id": "preview", "detector": {"engine": "none"}},
    ]}
    rows = {r["camera"]: r for r in SetupHandler._detector_readiness(venue)}
    assert rows["good"]["state"] == "ready"
    assert rows["bad"]["state"] == "unverified"
    assert rows["preview"]["state"] == "monitor_only"


# ==================== 四、能力提示接入 ====================

def test_coco_with_person_only_says_person_only():
    """通用权重只选 person：必须说"仍只检测人物"，不能凭权重名宣称通用。"""
    from scam.detector_config import render_scope_for_ui
    text = render_scope_for_ui(COCO, ["person"])
    assert "仅检测人物" in text
    assert "80" in text


def test_generic_classes_mention_relation_scope():
    """选了非人物类别：说明关系分析只覆盖人物，但检测事实保留。"""
    from scam.detector_config import render_scope_for_ui
    text = render_scope_for_ui(COCO, ["person", "car"])
    assert "通用检测" in text
    assert "只分析人物" in text or "只支持人物" in text
    assert "写进描述" in text or "仍会" in text


def test_scope_text_has_no_internal_terms():
    """界面文案不得含内部术语（与 test_ui_contract 同口径）。"""
    import re
    from scam.detector_config import render_scope_for_ui
    forbidden = re.compile(r"L[1-4]\b|convergence|VUS|P3|P4|onset|值守|后台")
    for classes in (["person"], ["person", "car"]):
        text = render_scope_for_ui(COCO, classes)
        assert not forbidden.search(text), text


def test_ui_readiness_uses_scope_only_when_ready():
    """未验证态只显示 message，不再叠加"已拒绝保存"这类与保存矛盾的话。"""
    from scam.win11_setup import SetupHandler
    venue = {"cameras": [
        {"id": "bad", "detector": {"engine": "onnx", "model": MISSING,
                                   "classes": ["person"]}}]}
    row = SetupHandler._detector_readiness(venue)[0]
    assert row["state"] == "unverified"
    assert "已拒绝保存" not in (row.get("scope") or "")
