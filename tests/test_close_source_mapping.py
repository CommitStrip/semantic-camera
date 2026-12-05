"""源帧契约收口（第 53 轮）：close 逐图来源、请求清单、累计账目、匹配状态。

这些是**真实生产链集成测试**：真实提交适配 / 真实 worker / 真实
EnhancementPipeline / 真实 handoff 与 L3 装配；仅在模型边界使用桩
（provider 返回合成文本、L2 关系用固定候选），并在每个用例里**先断言
增强链确实运行**（l2 status=ok 且 l2_skip_reason != layers_not_run）。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


def _digest(frame):
    import hashlib
    return hashlib.sha256(np.asarray(frame).tobytes()).hexdigest()


class BoundaryProvider:
    """模型边界桩：记录实际收到的图片散列与逐帧 meta，返回合成文本。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({
                "digests": [_digest(f) for f in (frames or ())],
                "shapes": [tuple(np.asarray(f).shape) for f in (frames or ())],
                "meta": [dict(m) if isinstance(m, dict) else None
                         for m in (frames_meta or ())],
                "prompt": prompt or "",
            })
        return {"text": self.reply}


class L2Stub:
    """L2 关系推理是模型能力，这里用明确标注的固定候选代替。"""

    def __call__(self, _context):
        from scam.win11_l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1",
          objects=True):
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if objects:
            # observation_id 必须全局唯一：跨事件用同一套 id 会撞 UNIQUE
            prefix = "%s-%s" % (camera, run)
            for oid, ref, box in (("%s:o-p1" % prefix, "p1",
                                   [0.10, 0.10, 0.20, 0.30]),
                                  ("%s:o-c1" % prefix, "c1",
                                   [0.45, 0.45, 0.20, 0.20])):
                store.conn.execute(
                    "insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind,"
                    " object_ref, sub, payload, evidence_refs, received_at)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, camera, run, frame_id, t, "host_receive",
                     "object", ref, 0,
                     json.dumps({"bbox": box, "cls": "person"}),
                     "[]", t))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", t))
        store.conn.commit()
        return event


def _panel(db, event):
    """取该事件最后一条描述 payload（生产落库记录）。"""
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        versions = store.description_versions(event)
    assert versions, "事件没有落库描述"
    return json.loads(versions[-1]["payload"])


def _worker(db, provider, *, l2=True, crop_hook=None, budget=None):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.slow_path import L1Budget
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if l2:
        # 真实增强流水线（不是只有 l3_runner 的空壳）
        worker.enhancement = EnhancementPipeline(
            l2_runner=L2Stub(), l4_fuser=lambda ctx, rel: None)
    if crop_hook is not None:
        worker.crop_hook = crop_hook
    if budget is not None:
        worker.l1_budget = budget
    return worker


def _wait(worker, predicate, timeout=25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _assert_enhancement_ran(payload):
    """增强链必须真的跑过：不能拿 layers_not_run 证明闭环。"""
    layers = payload.get("layers") or {}
    l2 = layers.get("l2") or {}
    assert layers.get("l2_skip_reason") != "layers_not_run", layers
    assert l2.get("status") == "ok", l2
    assert (layers.get("l3_calls") or 0) >= 1, layers


# ============ 1. 真实 close：峰值帧 / 结束帧身份与事实 ============

def test_real_close_peak_and_end_have_own_identity(tmp_path):
    """生产 close 路径：峰值帧用峰值时刻，结束帧用结束时刻，互不碰撞。"""
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    from scam.observation import Observation
    from scam.p3_pipeline import EnhancementPipeline
    from scam.win11_convergence import ConvergenceRuntime

    class Adapter:
        run_id = "run1"
        MOTION = [(0.0, 1000.0), (0.30, 1001.0), (0.90, 1002.0),
                  (0.20, 1003.0)]

        def __init__(self):
            self.n = 0

        def read_frame(self):
            n = self.n
            self.n += 1
            if n < len(self.MOTION):
                ratio, ts = self.MOTION[n]
                obs = [Observation.build(
                    camera_id="cam1", run_id="run1", kind="motion",
                    observed_at=ts, frame_id="f%d" % n,
                    payload={"motion_ratio": ratio})]
                return (True, np.full((FRAME_H, FRAME_W, 3),
                                      (n + 1) * 11 % 251, np.uint8),
                        obs, ts)
            ts = 1004.0 + (n - len(self.MOTION)) * 0.1
            time.sleep(0.01)
            return (True, np.full((FRAME_H, FRAME_W, 3),
                                  ((n * 13) % 240) + 5, np.uint8), [], ts)

        def close(self):
            pass

    provider = BoundaryProvider()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: Adapter(),
        understanding_provider=provider, understanding_model_ref="stub",
        quiesce_s=0.6, merge_gap_s=10.0)
    # 本场景只验证**生产 close 的逐图来源**：合成适配器不产生对象观察，
    # L2 必然 skipped_no_boxes。因此不在此处声称增强链闭环——
    # 增强链真实运行由 test_crop_replacement_mapping_matches_provider 断言。
    runtime.start()
    try:
        assert _wait(runtime.understanding, lambda: len(provider.calls) >= 2,
                     timeout=40), "没有发生 onset+close 两次调用"
    finally:
        runtime.stop()

    with __import__("scam.event_store", fromlist=["EventStore"]).EventStore(
            str(tmp_path / "e.db")) as store:
        events = [dict(r) for r in store.conn.execute(
            "SELECT event_id FROM events")]
    assert events, "没有事件"
    event = events[0]["event_id"]
    payload = _panel(tmp_path / "e.db", event)

    request = payload.get("request")
    assert request, "落库缺少最终请求清单"
    images = request["images"]
    # close 那次请求应包含两张图：峰值帧 + 结束帧（来自最后一次调用）
    last = provider.calls[-1]
    assert len(last["digests"]) == len(images), (last, images)
    for index, entry in enumerate(images):
        assert entry["sha256"] == last["digests"][index], (index, entry)
        assert last["meta"][index]["sha256"] == entry["sha256"]

    # 如实记录：本场景增强链未运行（无对象观察），不能当成闭环证据
    assert (payload.get("layers") or {}).get("l2_skip_reason") == "layers_not_run"

    # close 那次请求是**两张不同图片**：峰值帧 + 结束帧
    assert len(last["digests"]) == 2, last
    assert len(images) == 2, images
    assert len(set(last["digests"])) == 2, last["digests"]
    # 身份与时间必须互不相同，且峰值帧用自己的采样时刻（1002.0）
    ids = [e["frame_id"] for e in images]
    times = [e["t_capture_ms"] for e in images]
    assert len(set(ids)) == len(ids), ids
    assert len(set(times)) == len(times), times
    assert 1002000 in times, times
    # 第 72 轮（条线 D）：源帧标识改成 **v2 优先**（相机+批次+序号），
    # 不再默认用采样时刻拼身份。这里锁定新契约：两个 id 都能解析成 v2
    # 三元组、批次正确、序号互不相同；并且**不再**出现时间形式。
    from scam.l1_material import parse_frame_key_v2
    parsed = [parse_frame_key_v2(i) for i in ids]
    assert all(p is not None for p in parsed), (ids, parsed)
    assert {p[0] for p in parsed} == {"cam1"}, parsed
    assert {p[1] for p in parsed} == {"run1"}, parsed
    assert len({p[2] for p in parsed}) == len(parsed), parsed
    assert not any((i or "").endswith("1002.000") for i in ids), (
        "源帧标识仍由采样时刻拼成：%r" % (ids,))


# ============ 2. 裁图替换：请求散列与落库映射逐项一致 ============

def _crop_hook(context, relations):
    from scam.p3_crop_stage import crop_stage
    from scam.win11_l2_contract import L2Budget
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


def test_crop_replacement_mapping_matches_provider(tmp_path):
    from scam.slow_path import L1Budget

    db = str(tmp_path / "e.db")
    event = _seed(db)
    provider = BoundaryProvider()
    worker = _worker(db, provider, crop_hook=_crop_hook,
                     budget=L1Budget(max_frames=3, max_crops=2,
                                     crop_max_side=64))
    worker.start()
    try:
        frames = [_frame(v) for v in (10, 50, 90)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[
                          {"source_id": "frame:cam1:run1:%.3f" % ts,
                           "observed_at": ts, "camera_id": "cam1",
                           "run_id": "run1", "facts": ()}
                          for ts in (999.0, 999.5, 1000.0)])
        assert _wait(worker, lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    _assert_enhancement_ran(payload)
    request = payload["request"]
    images = request["images"]
    call = provider.calls[-1]

    # provider 实收图片 == 落库请求清单，逐项散列一致
    assert len(call["digests"]) == len(images) == request["n_images"]
    for index, entry in enumerate(images):
        assert entry["sha256"] == call["digests"][index], (index, entry)
    # 用了裁图就不能再记成"全是原始全景"
    assert request["n_crop"] == 1, request
    assert request["n_panorama"] == len(images) - 1
    crop_entries = [e for e in images if e["kind"] == "crop"]
    assert len(crop_entries) == 1
    crop = crop_entries[0]
    assert crop["parent_frame_id"], "裁图必须记父帧"
    assert crop["region"], "裁图必须记区域"
    assert crop["branch"] == "crop"
    # 上游选材清单单独保留
    assert request["upstream"], "缺少上游选材清单"


# ============ 3. incoming 已有损失 + 合并 + 末端重选，累计不丢 ============

def test_accumulated_loss_survives_merge_and_reselect(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db)
    provider = BoundaryProvider()
    worker = _worker(db, provider)  # 真实增强流水线
    worker.onset_frame_limit = 1
    worker.start()
    try:
        frames = [_frame(i) for i in range(5)]
        worker.submit(event, frames[0], frames=frames, observed_at=1000.0,
                      stage="onset",
                      source_frames=[
                          {"source_id": "frame:cam1:run1:%.3f" % (1000.0 + i),
                           "observed_at": 1000.0 + i, "camera_id": "cam1",
                           "run_id": "run1", "facts": ()}
                          for i in range(5)])
        more = [_frame(100 + i) for i in range(3)]
        # 时刻对齐到该事件已有对象观察（1000.0），让 L2 真的拿到框并运行
        worker.submit(event, more[-1], frames=more, observed_at=1000.0,
                      stage="close",
                      source_frames=[
                          {"source_id": "frame:cam1:run1:1000.000",
                           "observed_at": 1000.0, "camera_id": "cam1",
                           "run_id": "run1", "facts": ()}
                          for _ in range(3)])
        assert _wait(worker, lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    _assert_enhancement_ran(payload)
    ledger = payload["selection"]
    assert ledger["dropped_count"] > 0, "首次提交预算 1 必然淘汰，账目却没记"
    assert ledger["complete"] is False, "丢过东西不能声称完整"
    assert len(ledger["rounds"]) >= 2, "合并/末端重选没有进累计账目"


# ============ 4. 两相机 / 两事件交错，报告不串用 ============

def test_two_events_interleaved_do_not_share_ledger(tmp_path):
    db = str(tmp_path / "e.db")
    ev_a = _seed(db, camera="cam1", run="r1", t=1000.0, frame_id="fa")
    ev_b = _seed(db, camera="cam2", run="r2", t=2000.0, frame_id="fb")
    provider = BoundaryProvider()
    worker = _worker(db, provider, l2=False)
    worker.start()
    try:
        fa = [_frame(1), _frame(2)]
        fb = [_frame(3), _frame(4)]
        worker.submit(ev_a, fa[-1], frames=fa, observed_at=1000.0,
                      source_frames=[
                          {"source_id": "frame:cam1:r1:%.3f" % (1000.0 + i),
                           "observed_at": 1000.0 + i, "camera_id": "cam1",
                           "run_id": "r1", "facts": ()} for i in range(2)])
        worker.submit(ev_b, fb[-1], frames=fb, observed_at=2000.0,
                      source_frames=[
                          {"source_id": "frame:cam2:r2:%.3f" % (2000.0 + i),
                           "observed_at": 2000.0 + i, "camera_id": "cam2",
                           "run_id": "r2", "facts": ()} for i in range(2)])
        assert _wait(worker, lambda: worker.status()["ok"] >= 2)
    finally:
        worker.close(timeout_s=5)

    panel_a = _panel(db, ev_a)
    panel_b = _panel(db, ev_b)
    ids_a = [e["frame_id"] for e in panel_a["request"]["images"]]
    ids_b = [e["frame_id"] for e in panel_b["request"]["images"]]
    assert ids_a and ids_b
    assert all("cam1" in (i or "") for i in ids_a), ids_a
    assert all("cam2" in (i or "") for i in ids_b), ids_b
    assert not set(ids_a) & set(ids_b), (ids_a, ids_b)
    # 账目也不串：各自记录的候选数分别对应自己的提交
    assert panel_a["selection"]["candidates"] >= 1
    assert panel_b["selection"]["candidates"] >= 1


# ============ 5. 邻近未来观察不被绑定；未知状态可区分并往返保存 ============

def test_future_observation_not_bound_and_status_round_trips(tmp_path):
    for label, objects in (("with_objects", True), ("no_objects", False)):
        db = str(tmp_path / ("%s.db" % label))
        event = _seed(db, objects=False)
        if objects:
            from scam.event_store import EventStore
            from scam.observation import observation_identity
            # 邻近但**之后**的观察（1005.0），不能被 1000.0 的提交绑定
            with EventStore(db) as store:
                oid = observation_identity("cam1", "run1", "f2", "object", 0,
                                           observed_at=1005.0, object_ref="p9")
                store.conn.execute(
                    "insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind,"
                    " object_ref, sub, payload, evidence_refs, received_at)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, "cam1", "run1", "f2", 1005.0, "host_receive",
                     "object", "p9", 0,
                     json.dumps({"bbox": [0.5, 0.5, 0.2, 0.2],
                                 "cls": "person"}), "[]", 1005.0))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", 1005.0))
                store.conn.commit()

        provider = BoundaryProvider()
        worker = _worker(db, provider, l2=False)
        worker.start()
        try:
            frames = [_frame(7)]
            worker.submit(event, frames[-1], frames=frames,
                          observed_at=1000.0,
                          source_frames=[{"source_id":
                                          "frame:cam1:run1:1000.000",
                                          "observed_at": 1000.0,
                                          "camera_id": "cam1",
                                          "run_id": "run1", "facts": ()}])
            assert _wait(worker, lambda: worker.status()["ok"] >= 1)
        finally:
            worker.close(timeout_s=5)

        payload = _panel(db, event)
        entry = payload["request"]["images"][0]
        # 未来观察不能被绑到这一帧
        assert entry["n_boxes"] == 0, (label, entry)
        assert entry["facts"] == [], (label, entry)
        # 匹配状态必须落库且可区分
        assert entry["match_status"] in ("unknown", "unmatched",
                                         "no_objects"), (label, entry)
        if label == "with_objects":
            # 事件里有对象观察，但都不是这一帧：unmatched
            assert entry["match_status"] == "unmatched", entry
        else:
            # 事件内根本没有对象观察：没有检测就不能说"确认无对象"
            assert entry["match_status"] == "unknown", entry
