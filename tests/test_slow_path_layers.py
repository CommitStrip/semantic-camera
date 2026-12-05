"""慢系统顺序与降级：L1→L2→L3→L4、L2 跳过留痕、单次 L3、L4 真推送。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_pipeline import EnhancementPipeline, L4Result
from scam.slow_path import (L1Budget, L1Handoff, build_l1_handoff,
                           render_l2_for_prompt, summarize_l2)
from scam.understanding_worker import UnderstandingWorker


# ---- L1：交接对象拒绝空入口 ------------------------------------------------

def test_l1_returns_none_without_frames():
    """快系统没看到东西 → 不进慢系统（不造空事件去跑模型）。"""
    assert build_l1_handoff(event_id="e1", camera_id="cam1", run_id="run1",
                            config_version="cfg1", frames=()) is None
    assert build_l1_handoff(event_id="e1", camera_id="cam1", run_id="run1",
                            config_version="cfg1", frames=[None]) is None


def test_l1_requires_identity():
    frames = [np.zeros((4, 4, 3), np.uint8)]
    assert build_l1_handoff(event_id="", camera_id="cam1", run_id="run1",
                            config_version="cfg1", frames=frames) is None
    assert build_l1_handoff(event_id="e1", camera_id="", run_id="run1",
                            config_version="cfg1", frames=frames) is None


def test_l1_carries_budget_and_missing_frames_explicitly():
    handoff = build_l1_handoff(
        event_id="e1", camera_id="cam1", run_id="run1", config_version="cfg1",
        frames=[np.zeros((4, 4, 3), np.uint8)],
        missing_frames=("pre_frame",),
        budget=L1Budget(max_frames=2, max_crops=1))
    assert handoff.ready() is True
    assert handoff.missing_frames == ("pre_frame",)
    payload = handoff.as_dict()
    assert payload["budget"]["max_frames"] == 2
    assert payload["budget"]["max_crops"] == 1


def test_l1_drops_none_frames_but_keeps_order():
    a = np.zeros((4, 4, 3), np.uint8)
    b = np.ones((4, 4, 3), np.uint8)
    handoff = build_l1_handoff(event_id="e1", camera_id="cam1",
                               run_id="run1", config_version="cfg1",
                               frames=[a, None, b])
    assert len(handoff.frames) == 2
    assert handoff.frames[0] is a and handoff.frames[1] is b


# ---- L2 摘要：对象与关系分开 ----------------------------------------------

def test_l2_summary_separates_objects_from_relations():
    summary = summarize_l2(
        [{"subject": "person#0", "relation": "hold", "obj": "cup#0",
          "score_raw": 0.42, "graph": "spatial"}],
        labels=("person", "person"))
    assert list(summary.objects) == [{"label": "person", "count": 2}]
    assert summary.relations[0].relation == "hold"
    assert summary.status == "ok"


def test_l2_summary_distinguishes_empty_from_skipped():
    """跑成功但没有关系 ≠ 没跑。两者在记录里不能混。"""
    empty = summarize_l2([], labels=("person",))
    assert empty.status == "empty" and empty.used is True
    skipped = summarize_l2([], labels=("person",), status="skipped_failed")
    assert skipped.status == "skipped_failed" and skipped.used is False


def test_l2_summary_rejects_incomplete_candidates_without_guessing():
    summary = summarize_l2([{"subject": "p"}, ("p", "hold")],
                           labels=("person",))
    assert summary.relations == ()


def test_rendered_l2_prompt_is_compact_structured_section():
    """关系以紧凑三元组进 L3（2026-11-14）：不再有重复对象散文。"""
    summary = summarize_l2(
        [{"subject": "person#0", "relation": "hold", "obj": "cup#0",
          "score_raw": 0.42, "graph": "spatial"}],
        labels=("person", "cup"))
    text = render_l2_for_prompt(summary)
    # 对象计数段已删：它与提示词里注入的检测事实重复。
    assert "已检测到的对象" not in text
    # 三元组紧凑段 + 未校准声明保留（L2 是减负材料，不是结论）。
    assert '["person#0","hold","cup#0"]' in text
    assert "未校准" in text and "可否定" in text
    # 跑成功但没有关系：不渲染任何段（对象事实由调用方注入）。
    assert render_l2_for_prompt(summarize_l2([], labels=("person",))) == ""
    # 没跑成的时候同样不渲染材料（避免把"没有关系"喂给模型）。
    assert render_l2_for_prompt(
        summarize_l2([], labels=("person",), status="skipped_failed")) == ""


# ---- 流水线：顺序与单次调用 ------------------------------------------------

def _handoff(**extra):
    base = {"event_id": "e1", "camera_id": "cam1", "run_id": "run1",
            "config_version": "cfg1",
            "frames": [np.zeros((8, 8, 3), np.uint8)],
            "labels": ("person",)}
    base.update(extra)
    return L1Handoff(**base)


def test_order_is_l1_l2_l3_l4():
    order = []
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: order.append("l2") or [("p", "hold", "cup")],
        l3_runner=lambda h, s, c: order.append("l3") or "描述",
        l4_fuser=lambda c, r: order.append("l4") or "融合")
    _result, attempts = pipeline.run({"l1": _handoff()})
    assert order == ["l2", "l3", "l4"]
    assert [a.step for a in attempts] == ["l1", "l2", "l3", "l4"]


def test_crops_go_into_the_same_single_l3_call():
    """旧实现是"全景先调一次 → 裁图再补一次"；现在必须是同一次。"""
    seen = {}

    def crop_hook(context, relations):
        context.setdefault("model_crops", []).append(
            {"image": np.zeros((4, 4, 3), np.uint8), "evidence_id": "crop:1"})

    def l3(handoff, summary, crops):
        seen["panorama"] = len(handoff.frames)
        seen["crops"] = len(crops)
        return "描述"

    pipeline = EnhancementPipeline(
        l2_runner=lambda c: [("p", "hold", "cup")], l3_runner=l3,
        l4_fuser=lambda c, r: "融合")
    pipeline.crop_hook = crop_hook
    _result, attempts = pipeline.run({"l1": _handoff()})
    assert seen == {"panorama": 1, "crops": 1}
    assert [a.step for a in attempts].count("l3") == 1


def test_l4_result_carries_layers_and_refs():
    pipeline = EnhancementPipeline(
        l2_runner=lambda c: [("p", "hold", "cup")],
        l3_runner=lambda h, s, c: "描述",
        l4_fuser=lambda c, r: "融合")
    result, _attempts = pipeline.run({
        "l1": _handoff(), "evidence_refs": ("ev:1",),
        "recording_refs": ("rec:1",)})
    assert isinstance(result, L4Result)
    assert result.evidence_refs == ("ev:1",)
    assert result.recording_refs == ("rec:1",)
    assert set(result.layers) >= {"l1", "l2", "l3"}


def test_evaluation_only_is_carried_on_the_result():
    pipeline = EnhancementPipeline(l3_runner=lambda h, s, c: "描述",
                                   l4_fuser=lambda c, r: "融合",
                                   evaluation_only=True)
    result, _attempts = pipeline.run({"l1": _handoff()})
    assert result.evaluation_only is True


# ---- worker 端：一次 L3、L2 跳过留痕、L4 推送 ------------------------------

class CountingProvider:
    def __init__(self, text="画面中有一名人员"):
        self.text = text
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append((prompt, len(frames_bgr)))
        return {"text": self.text}


def _seed(db, with_objects=True):
    """建一个事件；with_objects 时同时插入两个对象观察（带归一化框）。

    没有对象观察时 L2 根本没材料可推理，流水线会如实记 skipped_no_boxes——
    那是正确行为，所以需要关系的用例必须先给对象。
    """
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if with_objects:
            for oid, ref, box in (
                    ("o-p1", "p1", [0.10, 0.10, 0.20, 0.30]),
                    ("o-c1", "c1", [0.45, 0.45, 0.20, 0.20])):
                store.conn.execute(
                    "insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind,"
                    " object_ref, sub, payload, evidence_refs, received_at)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, "cam1", "r1", "f1", 1000.0, "host_receive",
                     "object", ref, 0, json.dumps({"bbox": box, "cls": "person"}),
                     "[]", 1000.0))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", 1000.0))
            store.conn.commit()
        return event


def _run(worker, event, frame=None):
    worker.start()
    try:
        # 第 52 轮：提交必须带**真实源帧时刻**。删掉猜框路径后，
        # 没有源帧身份就拿不到框（这是正确行为），测试须提供真实时刻。
        # 从事件自己的 t_start 取，不另造时间。
        stamp = None
        try:
            with EventStore(worker.event_db) as store:
                row = store.get_event(event)
                if row is not None:
                    stamp = row["t_start"]
        except Exception:  # noqa: BLE001
            stamp = None
        worker.submit(event, frame if frame is not None else
                      np.zeros((360, 640, 3), np.uint8),
                      observed_at=stamp)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.01)
        time.sleep(0.2)
    finally:
        worker.close()


def test_worker_calls_model_exactly_once_per_event(tmp_path):
    """带 L2/L4 也只能调一次模型：两次调用是重复买单。"""
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = CountingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda c: [("p", "hold", "cup")],
        l4_fuser=lambda c, r: L4Result(text="人员手持杯子"))
    _run(worker, event)
    assert len(provider.calls) == 1, provider.calls
    prompt, frame_count = provider.calls[0]
    assert frame_count == 1, "全景关键帧 + 无裁图"


def test_l3_frame_budget_really_limits_what_is_sent(tmp_path):
    """L1 的帧预算必须真的生效，不能只写在记录里。"""
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = CountingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.l1_budget = L1Budget(max_frames=2, max_crops=0)
    frames = [np.zeros((360, 640, 3), np.uint8) for _ in range(5)]
    worker.start()
    try:
        worker.submit(event, frames[0], frames=frames)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if worker.status()["ok"] or worker.status()["failed"]:
                break
            time.sleep(0.01)
        time.sleep(0.2)
    finally:
        worker.close()
    assert len(provider.calls) == 1
    _prompt, frame_count = provider.calls[0]
    assert frame_count <= 2, "超出预算的帧不得送模型"


def test_worker_marks_skipped_l2_in_description_payload(tmp_path):
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = CountingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")

    def boom(_context):
        raise RuntimeError("l2_down")

    worker.enhancement = EnhancementPipeline(
        l2_runner=boom, l4_fuser=lambda c, r: L4Result(text="整理后的记录"))
    _run(worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
    payload = json.loads(versions[0]["payload"])
    assert payload["layers"]["l2_skipped"] is True
    assert payload["layers"]["l2_skip_reason"] == "skipped_failed"
    assert payload["layers"]["l3_calls"] == 1


def test_worker_publishes_full_l4_content(tmp_path):
    """L4 的整理结果必须真的推出去，而不是只推事实。"""
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = CountingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.enhancement = EnhancementPipeline(
        l2_runner=lambda c: [],
        l4_fuser=lambda c, r: L4Result(
            text="整理后的完整记录", version_id="v-1", status="partial",
            evidence_refs=("ev:1",), recording_refs=("rec:1",)))
    _run(worker, event)
    with EventStore(db) as store:
        versions = [dict(row) for row in store.description_versions(event)]
        notifications = [dict(row) for row in store.notifications_of(event)]
    final = [v for v in versions if json.loads(v["payload"] or "{}")
             .get("stage") == "final"]
    assert len(final) == 1
    assert final[0]["text"] == "整理后的完整记录"
    assert final[0]["model_ref"] == "local-fusion"
    payload = json.loads(final[0]["payload"])
    assert payload["layer"] == "l4"
    assert payload["evidence_refs"] == ["ev:1"]
    assert payload["recording_refs"] == ["rec:1"]
    pushed = [n for n in notifications if n["kind"] == "semantic_update"]
    assert pushed, "最终记录必须经现有通道推送出去"
    assert "整理后的完整记录" in pushed[0]["text"]
    notify_payload = json.loads(pushed[0]["payload"])
    assert notify_payload["layer"] == "l4"
    assert notify_payload["evidence_refs"] == ["ev:1"]


def test_worker_without_pipeline_still_one_model_call(tmp_path):
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = CountingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    _run(worker, event)
    assert len(provider.calls) == 1
    with EventStore(db) as store:
        versions = store.description_versions(event)
    assert len(versions) == 1
    payload = json.loads(versions[0]["payload"])
    assert payload["layers"]["l2_skipped"] is True
    assert payload["layers"]["l2_skip_reason"] == "layers_not_run"
