"""L2 裁图进 L3：裁图只在内存里、与全景同一次调用送模型，结果进 L4。"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_store import EventStore
from scam.p3_crop_stage import crop_stage
from scam.p3_crops import record_crop_evidence
from scam.p3_fusion_runner import make_l4_fuser
from scam.p3_pipeline import EnhancementPipeline, L4Result
from scam.slow_path import L1Budget, L1Handoff
from scam.understanding_worker import UnderstandingWorker
from scam.win11_l2_contract import L2Budget

from test_p3_crop_worker import L2, _crop_rows, _seed
from test_p4_enhance_wiring import _event, _Record, _sharp_crop


class RecordingProvider:
    """记下每次调用的提示词与图像尺寸。"""

    def __init__(self):
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append((prompt, [frame.shape for frame in frames_bgr]))
        return {"text": "一个人站在桌边"}


def test_every_crop_goes_to_model_in_memory(tmp_path):
    """清晰裁图不增强也要送模型；内存里只多一项引用，不多存文件。"""
    db = tmp_path / "e.db"
    event = _event(db)
    model_inputs = []
    with EventStore(db) as store:
        recorded, failed = record_crop_evidence(
            store, "cam1", event, [_Record("c0")], [_sharp_crop()],
            observed_at=1000.0, model_inputs=model_inputs)
    assert failed == [] and len(recorded) == 1
    assert len(model_inputs) == 1
    assert model_inputs[0]["enhanced"] is False
    assert model_inputs[0]["evidence_id"] == recorded[0]
    assert model_inputs[0]["image"].shape == (200, 200, 3)
    assert len(list((tmp_path / "evidence").rglob("*.jpg"))) == 1


def test_pipeline_runs_l2_crop_then_single_l3_then_l4():
    seen = {}

    def crop_hook(context, relations):
        context["model_crops"].append(
            {"crop_id": "c1", "evidence_id": "crop:1",
             "image": np.zeros((8, 8, 3), np.uint8)})

    def l3(handoff, summary, crops):
        seen["panorama"] = len(handoff.frames)
        seen["crops"] = len(crops)
        return "  局部细节  "

    pipeline = EnhancementPipeline(l2_runner=L2(), l3_runner=l3,
                                   l4_fuser=lambda c, r: "融合")
    pipeline.crop_hook = crop_hook
    handoff = L1Handoff(event_id="e1", camera_id="cam1", run_id="run1",
                        config_version="cfg1",
                        frames=[np.zeros((8, 8, 3), np.uint8)],
                        labels=("person", "cup"))
    result, attempts = pipeline.run({"l1": handoff})
    assert result.text == "融合"
    assert [a.step for a in attempts] == ["l1", "l2", "crop", "l3", "l4"]
    assert all(a.ok for a in attempts)
    # 全景与裁图在**同一次** L3 里给：这是"每事件只调一次"的落点。
    assert seen == {"panorama": 1, "crops": 1}


def test_no_crops_means_no_extra_model_call():
    calls = []

    def l3(handoff, summary, crops):
        calls.append(len(crops))
        return "描述"

    pipeline = EnhancementPipeline(l2_runner=L2(), l3_runner=l3,
                                   l4_fuser=lambda c, r: None)
    pipeline.crop_hook = lambda context, relations: {"recorded": 0}
    handoff = L1Handoff(event_id="e1", camera_id="cam1", run_id="run1",
                        config_version="cfg1",
                        frames=[np.zeros((8, 8, 3), np.uint8)],
                        labels=("person", "cup"))
    pipeline.run({"l1": handoff})
    assert calls == [0], "没有裁图就只有一次全景调用"


def test_crop_failure_is_recorded_and_l3_still_runs():
    def boom_crop(_context, _relations):
        raise ValueError("crop_failed:no_object_boxes")

    def l3(handoff, summary, crops):
        return "全景描述"

    pipeline = EnhancementPipeline(l2_runner=L2(), l3_runner=l3,
                                   l4_fuser=lambda c, r: L4Result(text="融合"))
    pipeline.crop_hook = boom_crop
    handoff = L1Handoff(event_id="e1", camera_id="cam1", run_id="run1",
                        config_version="cfg1",
                        frames=[np.zeros((8, 8, 3), np.uint8)],
                        labels=("person", "cup"))
    result, attempts = pipeline.run({"l1": handoff})
    failed = [a for a in attempts if a.step == "crop"]
    assert failed and failed[0].ok is False
    assert "no_object_boxes" in failed[0].detail
    assert result is not None, "拆图失败不能让整条链没有结论"


def test_crops_are_limited_by_l1_budget():
    """裁图数受 L1 预算约束：裁得越多越贵，预算必须真的生效。"""
    seen = {}

    def crop_hook(context, relations):
        for index in range(5):
            context.setdefault("model_crops", []).append(
                {"image": np.zeros((4, 4, 3), np.uint8),
                 "evidence_id": "crop:%d" % index})

    def l3(handoff, summary, crops):
        seen["crops"] = len(crops)
        return "描述"

    pipeline = EnhancementPipeline(l2_runner=L2(), l3_runner=l3,
                                   l4_fuser=lambda c, r: "融合")
    pipeline.crop_hook = crop_hook
    handoff = L1Handoff(event_id="e1", camera_id="cam1", run_id="run1",
                        config_version="cfg1",
                        frames=[np.zeros((8, 8, 3), np.uint8)],
                        labels=("person", "cup"),
                        budget=L1Budget(max_crops=2))
    pipeline.run({"l1": handoff})
    assert seen["crops"] == 2


def test_l4_receives_l3_branch():
    captured = {}

    class Stage:
        def fuse(self, fusion_input):
            captured["kinds"] = [str(getattr(b.branch, "value", b.branch))
                                 for b in fusion_input.l3_branches]
            return None

    fuser = make_l4_fuser(Stage(), config_version="cfg1")
    fuser({"event": {"event_id": "e1", "camera_id": "cam1", "run_id": "run1"},
           "observations": [{"object_ref": "cam1:run1:o1",
                             "time_kind": "host_receive"}],
           "l3_text": "一个人站在桌边"}, ())
    assert captured["kinds"] == ["panorama"]


def _hook(context, relations):
    """与运行时拆图钩子一致：裁图放进 context["model_crops"]。"""
    identity = {"camera_id": "cam1", "run_id": "run1",
                "config_version": "convergence-v1",
                "frame_id": "evt:" + context["event_id"],
                "t_capture_ms": 1000000.0,
                "timestamp_kind": "host_receive"}
    return crop_stage(
        store=context["store"], event_id=context["event_id"],
        camera_id="cam1", frame_bgr=context["frames"][-1],
        identity=identity, candidates=relations,
        observations=context["observations"],
        budget=L2Budget(max_crops_total=3),
        model_inputs=context.setdefault("model_crops", []))


def test_worker_sends_crops_in_the_same_single_call(tmp_path):
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="local:InternVL3_5-1B")
    worker.enhancement = EnhancementPipeline(l2_runner=L2(),
                                             l4_fuser=lambda c, r: None)
    worker.crop_hook = _hook
    worker.l1_budget = L1Budget(max_crops=2, crop_max_side=64)
    worker.start()
    try:
        # 第 52 轮：提交必须带源帧身份，否则框取不到、裁图无证据。
        worker.submit(
            event, np.full((360, 640, 3), 90, np.uint8),
            observed_at=1000.0,
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0,
                            "camera_id": "cam1",
                            "run_id": "run1",
                            "facts": ()}])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if worker.status()["ok"] >= 1:
                break
            time.sleep(0.05)
    finally:
        worker.close()
    # 全景 + 裁图同一次调用：不再是"v1 一次 + 看裁图一次"。
    assert len(provider.calls) == 1, provider.calls
    prompt, shapes = provider.calls[0]
    assert len(shapes) == 1, shapes
    crops = {row["evidence_id"] for row in _crop_rows(db)}
    assert crops, "L2 关系必须真的裁出证据"
    with EventStore(db) as store:
        versions = store.description_versions(event)
    assert len(versions) == 1
    # 只存登记过的证据：缩小/增强给模型的图都不落盘
    with EventStore(db) as store:
        paths = {row["path"] for row in store.conn.execute(
            "SELECT path FROM evidence")}
    on_disk = {"evidence/" + p.relative_to(tmp_path / "evidence").as_posix()
               for p in (tmp_path / "evidence").rglob("*.jpg")}
    assert on_disk == paths


def test_crop_replaces_last_panorama_frame(tmp_path):
    """有裁图时裁图顶替末位全景帧（2026-11-14）：帧预算不增长。"""
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="local:InternVL3_5-1B")
    worker.enhancement = EnhancementPipeline(l2_runner=L2(),
                                             l4_fuser=lambda c, r: None)
    worker.crop_hook = _hook
    worker.l1_budget = L1Budget(max_frames=3, max_crops=2, crop_max_side=64)
    worker.start()
    try:
        # 三帧全景（变化前 → 当前）+ L2 裁一张关系图。
        # 第 52 轮：多帧提交必须带每帧源帧身份与真实采样时刻，
        # 否则框取不到、裁图无证据（旧猜框路径已按要求删除）。
        worker.submit(event, np.full((360, 640, 3), 90, np.uint8),
                      frames=[np.full((360, 640, 3), v, np.uint8)
                              for v in (10, 50, 90)],
                      observed_at=1000.0,
                      source_frames=[
                          {"source_id": "frame:cam1:run1:%.3f" % ts,
                           "observed_at": ts, "camera_id": "cam1",
                           "run_id": "run1", "facts": ()}
                          for ts in (999.0, 999.5, 1000.0)])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if worker.status()["ok"] >= 1:
                break
            time.sleep(0.05)
    finally:
        worker.close()
    assert len(provider.calls) == 1, provider.calls
    _prompt, shapes = provider.calls[0]
    # 无 L2 时送 3 张全景；有裁图时裁图替换末位 → 仍是 3 张（token 中性）。
    assert len(shapes) == 3, shapes
    # 首帧保留变化前全景，末位换成裁图（长边 ≤ crop_max_side）。
    assert max(shapes[0][:2]) == 640
    assert max(shapes[-1][:2]) <= 64, shapes[-1]


def test_description_payload_records_call_cost(tmp_path):
    """描述 payload 记录本轮调用成本：图数、token 估算与分层耗时。"""
    db = tmp_path / "e.db"
    event = _seed(db)
    provider = RecordingProvider()
    worker = UnderstandingWorker(str(db), provider, model_ref="local:InternVL3_5-1B")
    worker.enhancement = EnhancementPipeline(l2_runner=L2(),
                                             l4_fuser=lambda c, r: None)
    worker.crop_hook = _hook
    worker.l1_budget = L1Budget(max_frames=3, max_crops=2, crop_max_side=64)
    worker.start()
    try:
        # 第 52 轮：提交必须带源帧身份，否则框取不到、裁图无证据。
        worker.submit(
            event, np.full((360, 640, 3), 90, np.uint8),
            observed_at=1000.0,
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0,
                            "camera_id": "cam1",
                            "run_id": "run1",
                            "facts": ()}])
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if worker.status()["ok"] >= 1:
                break
            time.sleep(0.05)
    finally:
        worker.close()
    with EventStore(db) as store:
        versions = store.description_versions(event)
    assert versions, "没有描述可核对成本"
    payload = json.loads(versions[0]["payload"])
    layers = payload["layers"]
    cost = layers["l3"]
    assert cost["images"] == len(provider.calls[0][1])
    assert cost["text_tokens_est"] >= 0
    # 本地模型口径：图 token 按协议常数 256/图估算，并注明口径。
    assert cost["image_tokens_est"] == 256 * cost["images"]
    assert "token_basis" in cost
    timings = layers["timings_ms"]
    assert {"l2", "l3"} <= set(timings), timings
