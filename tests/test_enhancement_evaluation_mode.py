"""增强评估模式：解开 P5 的证据死锁，但不解除生产门禁。"""

from __future__ import annotations

import json

import numpy as np

from scam.p3_pipeline import EnhancementPipeline


def test_pipeline_defaults_to_production_mode():
    pipeline = EnhancementPipeline()
    assert pipeline.evaluation_only is False


def test_pipeline_can_be_marked_evaluation_only():
    pipeline = EnhancementPipeline(evaluation_only=True)
    assert pipeline.evaluation_only is True


# -- 装配：证据门禁与评估模式 -----------------------------------------
def _venue(**enhancement):
    # policy_defaults 标记：区分新配置与旧配置（第 19 轮默认装配依赖它）
    return {
        "version": "0.3",
        "policy_defaults": "generic",
        "cameras": [{"id": "c", "enabled": True, "source": "x",
                     "source_kind": "file", "detector": {"engine": "none"},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local", "model_path": "m"},
        "l2": {"enabled": True, "backend": "relsgg"},
        "enhancement": enhancement,
    }


def test_no_enhancement_when_disabled():
    """显式关闭仍生效；未写 enabled 时新配置默认装配（第 19 轮）。"""
    from scam.win11_convergence import _build_enhancement
    assert _build_enhancement(_venue(enabled=False)) is None
    assert _build_enhancement(_venue()) is not None


def test_production_mode_requires_evidence():
    """生产模式缺证据：装配成功但 L4 标记 publish_gated。

    第 19 轮契约变更：门禁从“阻断装配”改为“阻断正式发布”，
    以破除“要证据才能开增强、要开增强才有证据”的循环依赖。
    安全约束不变：未通过裁决的 L4 不进入正式告警。
    """
    from scam.win11_convergence import _build_enhancement
    pipeline = _build_enhancement(_venue(enabled=True))
    assert pipeline is not None
    assert pipeline.publish_gated is True


def test_evaluation_mode_builds_without_evidence():
    """评估模式：无证据也能构建，用于产出对照证据本身。"""
    from scam.win11_convergence import _build_enhancement
    pipeline = _build_enhancement(_venue(enabled=True, evaluation_mode=True))
    assert pipeline is not None
    assert pipeline.evaluation_only is True


# -- 落库标记 ---------------------------------------------------------
class _Provider:
    def understand_frames(self, prompt, frames, meta=None):
        return {"text": "画面中有一名人员"}


def _event(db):
    """建事件；带上对象观察，L2 才有材料可推理（否则会如实记 skipped）。"""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        for oid, ref, box in (("o-p1", "p1", [0.10, 0.10, 0.20, 0.30]),
                              ("o-c1", "c1", [0.45, 0.45, 0.20, 0.20])):
            store.conn.execute(
                "insert into observations (observation_id, camera_id, run_id,"
                " frame_id, observed_at, time_kind, kind, object_ref, sub,"
                " payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, "cam1", "r1", "f1", 1000.0, "host_receive", "object",
                 ref, 0, json.dumps({"bbox": box, "cls": "person"}), "[]",
                 1000.0))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event, oid, "member", 1000.0))
        store.conn.commit()
        return event


def _run(db, worker, event):
    import time
    worker.start()
    try:
        worker.submit(event, np.zeros((360, 640, 3), np.uint8))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.01)
        time.sleep(0.2)          # 给增强步骤留出执行窗口
    finally:
        worker.close()


def test_final_record_carries_evaluation_marker(tmp_path):
    """评估模式产出的最终记录必须带标记，避免被当成生产结论。"""
    from scam.event_store import EventStore
    from scam.understanding_worker import UnderstandingWorker
    from scam.p3_pipeline import L4Result

    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), _Provider(), model_ref="m")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda context: [("p", "hold", "cup")],
        l4_fuser=lambda context, relations: L4Result(text="人员手持杯子（整理）"),
        evaluation_only=True)
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    fused = versions[-1]
    payload = json.loads(fused["payload"])
    assert payload["evaluation_only"] is True
    assert payload["stage"] == "final"
    assert fused["model_ref"] == "local-fusion"


def test_production_final_record_not_marked(tmp_path):
    from scam.event_store import EventStore
    from scam.understanding_worker import UnderstandingWorker
    from scam.p3_pipeline import L4Result

    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), _Provider(), model_ref="m")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda context: [("p", "hold", "cup")],
        l4_fuser=lambda context, relations: L4Result(text="人员手持杯子（整理）"))
    _run(db, worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    payload = json.loads(versions[-1]["payload"])
    assert payload["evaluation_only"] is False


def test_abc_script_uses_evaluation_mode_without_evidence():
    """P5 的 A/B/C 在没有 --evidence 时必须走评估模式，否则 B/C 根本没增强。"""
    import inspect

    import scripts.p5_abc_stages as stages
    source = inspect.getsource(stages.run_stage)
    assert "evaluation_mode" in source
    assert "evaluation_only" in source

# -- P5 对照方法学 ---------------------------------------------------
def test_abc_script_has_l1_only_control_stage():
    """必须有"仅 L1"控制组：否则无法把检测带来的事件量变化
    与 L2/L4 自身开销分开（实测 A 组 2 事件、B 组 6~8 事件）。
    """
    import inspect

    import scripts.p5_abc_stages as stages
    source = inspect.getsource(stages.main)
    assert "A2_l1_only" in source
    # 控制组只开 L1，不开 L2/L4。
    assert "dict(l1=True, l2=False, l4=False)" in source

# -- P5 重复测量与离散度 ---------------------------------------------
def test_spread_reports_per_run_values():
    """只报一次的数字不能作结论：必须给出各次取值与中位数。"""
    import scripts.p5_abc_stages as stages
    runs = [
        {"latency": {"v1_visible": {"n": 4, "p50": 9.0}}},
        {"latency": {"v1_visible": {"n": 4, "p50": 45.0}}},
        {"latency": {"v1_visible": {"n": 4, "p50": 11.0}}},
    ]
    spread = stages._spread(runs)["v1_visible"]
    assert spread["runs"] == 3
    assert spread["p50_per_run"] == [9.0, 45.0, 11.0]
    assert spread["median"] == 11.0        # 中位数不被离群值带偏
    assert spread["min"] == 9.0
    assert spread["max"] == 45.0


def test_spread_handles_missing_metrics():
    import scripts.p5_abc_stages as stages
    spread = stages._spread([{"latency": None}, {}])
    assert spread["v1_visible"] is None


def test_latency_returns_none_for_missing_db():
    import scripts.p5_abc_stages as stages
    assert stages._latency(None) is None
    assert stages._latency("does-not-exist.db") is None


def test_abc_script_exposes_repeat_option():
    import inspect

    import scripts.p5_abc_stages as stages
    source = inspect.getsource(stages.main)
    assert "--repeat" in source
    assert "latency_spread" in source


# -- 帧预算与合并语义 -------------------------------------------------
def test_merge_frames_keeps_newest_when_single_frame():
    """只留一帧时必须留最新那张：留"变化前"会描述过时画面。"""
    from scam.understanding_worker import UnderstandingWorker as W
    pre, cur = object(), object()
    assert W._merge_frames([pre, cur], [], limit=1) == [cur]


def test_merge_frames_keeps_first_and_last_when_two():
    from scam.understanding_worker import UnderstandingWorker as W
    a, b, c = object(), object(), object()
    assert W._merge_frames([a, b, c], [], limit=2) == [a, c]


def test_merge_frames_returns_all_when_within_budget():
    from scam.understanding_worker import UnderstandingWorker as W
    a, b = object(), object()
    assert W._merge_frames([a], [b], limit=3) == [a, b]


# -- 延迟预算配置校验 -------------------------------------------------
def test_l3_rejects_bad_onset_frames():
    from scam.config import validate_l3_config
    errors = validate_l3_config({"enabled": False, "onset_frames": 5})
    assert any("onset_frames" in e for e in errors)
    errors = validate_l3_config({"enabled": False, "onset_frames": "2"})
    assert any("onset_frames" in e for e in errors)


def test_l3_accepts_valid_latency_budget():
    from scam.config import validate_l3_config
    assert validate_l3_config({"enabled": False, "onset_frames": 1}) == []


def test_prompt_has_no_length_cap():
    """描述不得设字数上限：衣着、携带物、动作正是比对找人的信息。

    提速要从调用次数与调度上省，不能从信息上省。
    """
    from scam.understanding_worker import DEFAULT_PROMPT
    assert "不超过" not in DEFAULT_PROMPT
    assert "字" not in DEFAULT_PROMPT
