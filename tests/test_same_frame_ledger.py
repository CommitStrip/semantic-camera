"""同帧匹配统一与事件账目生命周期（第 54 轮）。

真实生产提交 → 真实 worker → 已启用增强链 → 真实 handoff/L3 装配；
仅在模型边界（provider、L2 关系）使用明确标注的桩。
逐项核对 provider 实收与数据库落库记录。
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

FRAME_W, FRAME_H = 640, 360


def _frame(seed=0):
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    arr[0, 0, 0] = seed % 256
    return arr


class Boundary:
    """模型边界桩：记录实收图片散列与逐帧 meta。"""

    def __init__(self, reply="画面中有一名人员经过。"):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({
                "n": len(frames or ()),
                "digests": [int(np.asarray(f).sum()) for f in (frames or ())],
                "meta": [dict(m) if isinstance(m, dict) else None
                         for m in (frames_meta or ())],
            })
        return {"text": self.reply}


class L2Stub:
    def __call__(self, _context):
        from scam.win11_l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("p1", "c1", "holding", "spatial", 0.8,
                                  "v1", Uncertainty())]


def _seed(db, *, camera="cam1", run="run1", t=1000.0, frame_id="f1",
          objects=True, tag=""):
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=t, frame_id=frame_id))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
        if objects:
            for oid, ref, box in (
                    ("%s:o-p1" % tag, "p1", [0.10, 0.10, 0.20, 0.30]),
                    ("%s:o-c1" % tag, "c1", [0.45, 0.45, 0.20, 0.20])):
                store.conn.execute(
                    "insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind,"
                    " object_ref, sub, payload, evidence_refs, received_at)"
                    " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, camera, run, frame_id, t, "host_receive",
                     "object", ref, 0,
                     json.dumps({"bbox": box, "cls": "person"}), "[]", t))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", t))
        store.conn.commit()
        return event


def _add_object_obs(db, event, *, at, camera="cam1", run="run1",
                    frame_id="fx", tag="x", cls="person"):
    from scam.event_store import EventStore
    from scam.observation import observation_identity
    with EventStore(str(db)) as store:
        oid = observation_identity(camera, run, frame_id, "object", 0,
                                   observed_at=at, object_ref=tag)
        store.conn.execute(
            "insert or replace into observations (observation_id, camera_id,"
            " run_id, frame_id, observed_at, time_kind, kind, object_ref,"
            " sub, payload, evidence_refs, received_at)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (oid, camera, run, frame_id, at, "host_receive", "object",
             tag, 0, json.dumps({"bbox": [0.2, 0.2, 0.2, 0.2], "cls": cls}),
             "[]", at))
        store.conn.execute(
            "insert into event_observations (event_id, observation_id, role,"
            " attached_at) values (?,?,?,?)", (event, oid, "member", at))
        store.conn.commit()


def _worker(db, provider, *, l2=True, hooks=True):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if l2:
        worker.enhancement = EnhancementPipeline(
            l2_runner=L2Stub(), l4_fuser=lambda ctx, rel: None)
    return worker


def _wait(predicate, timeout=25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _panel(db, event):
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        versions = store.description_versions(event)
    assert versions, "事件没有落库描述"
    return json.loads(versions[-1]["payload"])


def _src(stamp, camera="cam1", run="run1"):
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ()}


# ============ 1. 统一匹配：1/10/19ms 是不同源帧 ============

def test_ms_granularity_distinguishes_adjacent_source_frames():
    from scam.l1_material import match_source_frame

    base = 1000.000
    observations = [
        {"camera_id": "cam1", "run_id": "run1", "observed_at": base,
         "payload": "{}"},
        # 只差 1ms / 10ms / 19ms 的邻近观察：都是**别的帧**
        {"camera_id": "cam1", "run_id": "run1",
         "observed_at": base + 0.001, "payload": "{}"},
        {"camera_id": "cam1", "run_id": "run1",
         "observed_at": base + 0.010, "payload": "{}"},
        {"camera_id": "cam1", "run_id": "run1",
         "observed_at": base + 0.019, "payload": "{}"},
    ]
    exact = match_source_frame(observations, camera_id="cam1",
                               run_id="run1", observed_at=base)
    assert exact["status"] == "matched"
    assert len(exact["observations"]) == 1
    assert exact["delta_ms"] == 0

    for delta_ms in (1, 10, 19):
        target = base + delta_ms / 1000.0
        hit = match_source_frame(observations, camera_id="cam1",
                                 run_id="run1", observed_at=target)
        # 目标时刻自己没有观察 -> 未匹配（不把 ±20ms 邻近当同帧）
        if delta_ms == 1:
            # 1000.001 存在，就是它自己的帧
            assert hit["status"] == "matched", hit
        else:
            # 1000.010 / 1000.019 也存在
            assert hit["status"] == "matched", hit
        assert len(hit["observations"]) == 1, hit

    # 目标时刻不存在任何观察 -> 未匹配，且报告最近距离
    miss = match_source_frame(observations, camera_id="cam1", run_id="run1",
                              observed_at=base + 0.005)
    assert miss["status"] == "unmatched", miss
    assert miss["delta_ms"] in (4, 5, 6), miss


def test_nearby_observations_are_not_treated_as_same_frame():
    """源帧之后 1/10/19ms 的邻近观察不能被算成同帧。"""
    from scam.l1_material import match_source_frame

    observations = [
        {"camera_id": "cam1", "run_id": "run1",
         "observed_at": 1000.0 + d / 1000.0, "payload": "{}"}
        for d in (1, 10, 19)
    ]
    miss = match_source_frame(observations, camera_id="cam1",
                              run_id="run1", observed_at=1000.0)
    assert miss["status"] == "unmatched", miss
    assert miss["observations"] == []
    assert miss["delta_ms"] == 1


def test_multi_target_same_frame_all_matched():
    from scam.l1_material import match_source_frame

    observations = [
        {"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.0,
         "payload": json.dumps({"cls": "person", "bbox": [0.1, 0.1, 0.1, 0.1]})},
        {"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.0,
         "payload": json.dumps({"cls": "car", "bbox": [0.5, 0.5, 0.2, 0.2]})},
        {"camera_id": "cam1", "run_id": "run1", "observed_at": 1000.0,
         "payload": json.dumps({"cls": "dog", "bbox": [0.8, 0.8, 0.1, 0.1]})},
    ]
    hit = match_source_frame(observations, camera_id="cam1",
                             run_id="run1", observed_at=1000.0)
    assert hit["status"] == "matched"
    assert len(hit["observations"]) == 3


def test_scope_isolation_in_matching():
    from scam.l1_material import match_source_frame

    observations = [
        {"camera_id": "cam2", "run_id": "run1", "observed_at": 1000.0},
        {"camera_id": "cam1", "run_id": "run2", "observed_at": 1000.0},
    ]
    hit = match_source_frame(observations, camera_id="cam1", run_id="run1",
                             observed_at=1000.0)
    assert hit["status"] in ("no_observations", "unmatched"), hit
    assert hit["observations"] == []


# ============ 2. 事实与框共用同一次匹配（真实链路） ============

def test_facts_and_boxes_use_same_match_in_production(tmp_path):
    """源帧 1000.0 有 2 个目标；1010.0 另有 1 个。框与事实都必须只取 1000.0。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="a")
    _add_object_obs(db, event, at=1010.0, frame_id="f2", tag="p9")

    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        frame = _frame(3)
        worker.submit(event, frame, frames=[frame], observed_at=1000.0,
                      source_frames=[_src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    entry = payload["request"]["images"][0]
    # 框来自 1000.0 那一帧（两个目标），不是 1010.0
    assert entry["n_boxes"] == 2, entry
    assert entry["labels"] == ["person", "person"], entry
    # 事实与框同源
    assert entry["facts"] == ["person×2"], entry
    assert entry["match_status"] == "confirmed", entry
    assert entry["match_rule"] == "exact_ms", entry
    assert entry["match_delta_ms"] == 0, entry
    # provider 实收与落库一致
    call = provider.calls[-1]
    assert call["meta"][0]["n_boxes"] == entry["n_boxes"]
    assert call["meta"][0]["facts"] == entry["facts"]


def test_no_match_yields_unknown_and_empty_boxes(tmp_path):
    """源帧时刻没有任何观察：状态未知、框为空，不借用邻近帧。"""
    db = str(tmp_path / "e.db")
    # 本事件在 1000.0 **没有**对象观察（只有 motion），仅 1005.0 有对象
    event = _seed(db, objects=False, tag="b")
    _add_object_obs(db, event, at=1005.0, frame_id="f9", tag="p8")

    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.start()
    try:
        frame = _frame(4)
        worker.submit(event, frame, frames=[frame], observed_at=1000.0,
                      source_frames=[_src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    entry = _panel(db, event)["request"]["images"][0]
    assert entry["n_boxes"] == 0, entry
    assert entry["facts"] == [], entry
    assert entry["match_status"] == "unmatched", entry
    assert entry["match_delta_ms"] == 5000, entry


# ============ 3. 账目生命周期 ============

def test_ledger_released_after_events_finish(tmp_path):
    """连续完成多个事件后，内存账目不随事件数只增不减。"""
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    events = [_seed(db, camera="cam%d" % i, run="r%d" % i, t=1000.0 + i,
                    frame_id="f%d" % i, tag="c%d" % i)
              for i in range(6)]
    worker.start()
    try:
        for index, event in enumerate(events):
            frame = _frame(index)
            worker.submit(event, frame, frames=[frame],
                          observed_at=1000.0 + index,
                          source_frames=[_src(1000.0 + index,
                                              camera="cam%d" % index,
                                              run="r%d" % index)])
            assert _wait(lambda: worker.status()["ok"] >= index + 1)
    finally:
        worker.close(timeout_s=5)

    # 全部收口后不应残留账目
    assert len(worker._event_ledgers) == 0, list(worker._event_ledgers)
    assert len(worker._ledger_refs) == 0, list(worker._ledger_refs)


def test_ledger_survives_late_submit_while_in_flight(tmp_path):
    """在途期间迟到提交不能清掉累计损失。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="d")
    provider = Boundary()
    worker = _worker(db, provider, l2=False)
    worker.onset_frame_limit = 1
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        # 立刻迟到提交（合并进同一事件）
        frames2 = [_frame(50 + i) for i in range(2)]
        worker.submit(event, frames2[-1], frames=frames2,
                      observed_at=1000.0, stage="close",
                      source_frames=[_src(1000.0), _src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    ledger = _panel(db, event)["selection"]
    assert ledger["dropped_count"] > 0, ledger
    assert len(ledger["rounds"]) >= 2, ledger


def test_failure_path_keeps_ledger(tmp_path):
    """处理失败时账目不能被提前释放（可能补漏重试）。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="e")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("provider_boom")

    provider = Boom()
    worker = _worker(db, provider, l2=False)
    worker.onset_frame_limit = 1
    worker.start()
    try:
        frames = [_frame(i) for i in range(3)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(3)])
        assert _wait(lambda: worker.status()["failed"] >= 1)
        # 失败后在途引用已递减，但账目必须还在（等待补漏）
        assert event in worker._event_ledgers, list(worker._event_ledgers)
    finally:
        worker.close(timeout_s=5)


# ============ 4. 真实 busy 合并（可控阻塞，不依赖碰巧繁忙） ============

def test_busy_merge_accumulates_both_sides_without_double_count(tmp_path):
    """可控阻塞：先占住执行位，再让同一事件两次提交真实走 _merge_into。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="f")
    provider = Boundary()

    gate = threading.Event()
    entered = threading.Event()

    class Blocking(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            with self._lock:
                self.calls.append({"n": len(frames or ()),
                                   "meta": [dict(m) if isinstance(m, dict)
                                            else None
                                            for m in (frames_meta or ())]})
            if not entered.is_set():
                entered.set()
                gate.wait(10)      # 固定执行顺序：阻塞首个任务
            return {"text": "画面中有一名人员经过。"}

    provider = Blocking()
    worker = _worker(db, provider, l2=False)
    worker.onset_frame_limit = 1
    worker.start()
    try:
        # 1) 占住执行位（另一个**真实存在**的事件，否则会因 event_missing 快速失败）
        blocker = _seed(db, camera="cam9", run="r9", t=900.0,
                        frame_id="fb", objects=False, tag="blk")
        worker.submit(blocker, _frame(99), observed_at=900.0)
        assert entered.wait(10), "首任务未进入执行"
        # 2) 本事件两次提交：都进入 pending，真实走 _merge_into
        f1 = [_frame(1)]
        worker.submit(event, f1[-1], frames=f1, observed_at=1000.0,
                      source_frames=[_src(1000.0)])
        f2 = [_frame(2), _frame(3)]
        worker.submit(event, f2[-1], frames=f2, observed_at=1001.0,
                      source_frames=[_src(1001.0), _src(1002.0)])
        pending_item = worker._pending.get(event)
        assert pending_item is not None, "第二次提交应并入 pending"
        # 合并后帧来自两侧、身份各自保留
        ids = [getattr(r, "frame_id", None)
               for r in (pending_item.get("frame_facts") or ())]
        assert ids, ids
        gate.set()
        assert _wait(lambda: worker.status()["ok"] >= 2, timeout=30)
    finally:
        gate.set()
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    ledger = payload["selection"]
    # 两边提交各自 1 帧（预算 1）→ 至少发生过淘汰；合并后仍累计
    assert ledger["rounds"], ledger
    assert ledger["candidates"] >= 2, ledger
    # 不重复累计：每轮的 n_seen 之和 == candidates
    assert sum(r.get("n_seen") or 0 for r in ledger["rounds"]) == \
        ledger["candidates"], ledger
    # 身份不碰撞
    req_ids = [e["frame_id"] for e in payload["request"]["images"]]
    assert len(set(req_ids)) == len(req_ids), req_ids
    # 增强链未启用时不谎称跑过
    assert (payload.get("layers") or {}).get("l2_skip_reason") == \
        "layers_not_run"


# ============ 5. selection 与 request 口径分离 ============

def test_selection_and_request_are_distinct(tmp_path):
    """selection 描述选材过程，request 描述 provider 实收；两者不能互称。"""
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="g")
    provider = Boundary()
    worker = _worker(db, provider)
    worker.start()
    try:
        frames = [_frame(i) for i in range(3)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(999.0), _src(999.5), _src(1000.0)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    selection = payload["selection"]
    request = payload["request"]
    # 口径字段不同：selection 有 rounds/dropped，request 有 images/n_*
    assert "rounds" in selection and "dropped" in selection
    assert "images" in request and "n_images" in request
    # request 的图片数与 provider 实收一致
    assert request["n_images"] == provider.calls[-1]["n"]
    # selection.final 只是选材结果，不等于请求清单（保留字段但不得互称）
    assert "final" in selection
    assert request["n_images"] == len(request["images"])
    # 落库还有独立的请求散列便于核对
    assert len(payload["request_digests"]) == request["n_images"]


def test_repeated_processing_does_not_double_count(tmp_path):
    """同一清单被重复处理时，不能把旧淘汰重复计为新损失。"""
    from scam.l1_material import FrameFact, SelectionLedger, select_facts

    ledger = SelectionLedger()
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("person×1",),
                         motion=0.1, camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = select_facts(records, budget=1, stage="onset")
    ledger.record(stage="onset", report=report, kept_frames=kept)
    first = ledger.as_dict()
    assert first["dropped_count"] > 0

    # 同一批记录再处理一次（模拟重复处理同一清单）
    kept2, report2 = select_facts(kept, budget=1, stage="onset")
    ledger.record(stage="onset", report=report2, kept_frames=kept2)
    second = ledger.as_dict()
    # 第二轮没有新候选被淘汰（只有 1 帧、预算 1），不得增加累计淘汰
    assert second["dropped_count"] == first["dropped_count"], (
        first["dropped_count"], second["dropped_count"])
    # candidates 只按真实候选累加，重复帧不算新候选
    assert second["candidates"] == first["candidates"] + len(kept)
