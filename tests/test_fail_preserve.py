"""Failure-preserve: fail path persists, frozen snapshot, event-scoped dedupe."""

from __future__ import annotations

import hashlib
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


def _sha(frame):
    return hashlib.sha256(np.asarray(frame).tobytes()).hexdigest()


class Boundary:
    def __init__(self, reply="ok."):
        self.reply = reply
        self.calls = []
        self._lock = threading.Lock()

    def understand_frames(self, prompt, frames, frames_meta=None):
        with self._lock:
            self.calls.append({"n": len(frames or ()),
                               "sha": [_sha(f) for f in (frames or ())]})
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
                    (oid, camera, run, frame_id, t, "host_receive", "object",
                     ref, 0, json.dumps({"bbox": box, "cls": "person"}),
                     "[]", t))
                store.conn.execute(
                    "insert into event_observations (event_id, observation_id,"
                    " role, attached_at) values (?,?,?,?)",
                    (event, oid, "member", t))
        store.conn.commit()
        return event


def _worker(db, provider, *, l2=False, onset_limit=None):
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    if onset_limit is not None:
        worker.onset_frame_limit = onset_limit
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
    if not versions:
        return None
    return json.loads(versions[-1]["payload"])


def _event_row(db, event):
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event,)).fetchone()
    return json.loads(row["payload"] or "{}") if row else {}


def _src(stamp, camera="cam1", run="run1"):
    return {"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
            "observed_at": stamp, "camera_id": camera, "run_id": run,
            "facts": ()}



# ============ 1. failure must persist first (no close needed) ============

def test_failure_persists_before_close(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="fp")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("first_inference_failed")

    worker = _worker(db, Boom(), onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["failed"] >= 1), worker.status()
        # NOT calling close: ledger must already be in DB.
        # 注意时序：failed 计数在 except 里自增，落库发生在之后 finally 的
        # 释放路径里。紧接计数断言会与落库竞态（全量跑时实测偶发），
        # 因此这里**轮询到落库完成**再断言，但仍然不调用 close()。
        assert _wait(lambda: _event_row(db, event).get("selection_ledger")
                     is not None, timeout=10), "失败路径必须先保全"
        assert not _panel(db, event), "must not fake a description"
    finally:
        worker.close(timeout_s=5)


def test_failed_ledger_recoverable_by_new_worker(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="fr")

    class Boom(Boundary):
        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("boom")

    worker = _worker(db, Boom(), onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["failed"] >= 1)
    finally:
        worker.close(timeout_s=5)

    saved = _event_row(db, event).get("selection_ledger")
    assert saved and saved["dropped_count"] > 0

    worker2 = _worker(db, Boundary())
    try:
        restored = worker2._ledger_for_event(event).as_dict()
    finally:
        worker2.close(timeout_s=5)
    assert restored["dropped_count"] == saved["dropped_count"]
    assert restored["complete"] is False


# ============ 2. persist failure leaves event-scope damage ============

def test_persist_failure_marks_event_scope(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="mk")
    worker = _worker(db, Boundary(), onset_limit=1)
    worker._persist_ledger_frozen = lambda *a, **k: False
    worker._persist_ledger_snapshot = lambda *a, **k: False

    ledger = worker._ledger_for_event(event)
    from scam.l1_material import FrameFact
    from scam.understanding_worker import UnderstandingWorker
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("personx1",),
                         camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=1, stage="onset", keep_report=True)
    worker._ledger_append(event, ledger, stage="onset", report=report,
                          kept_frames=kept)

    for _ in range(worker.MAX_LEDGER_PERSIST_FAILURES):
        worker._release_ledger(event)
    worker.close(timeout_s=5)

    row = _event_row(db, event)
    assert row.get("ledger_damage") is not None, row
    assert row["ledger_damage"]["reason"] == "ledger_persist_dropped"
    assert worker._stats.get("ledger_persist_dropped", 0) >= 1


def test_damage_survives_later_success(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="dm")
    provider = Boundary()
    worker = _worker(db, provider, onset_limit=1)

    worker._mark_ledger_damage(event, None, reason="ledger_persist_dropped")
    assert _event_row(db, event).get("ledger_damage") is not None

    worker.start()
    try:
        frames = [_frame(i) for i in range(2)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0), _src(1000.5)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    assert payload is not None
    selection = payload["selection"]
    assert selection["damage"] is not None, selection
    assert selection["complete"] is False, selection

    worker2 = _worker(db, Boundary())
    try:
        again = worker2._ledger_for_event(event).as_dict()
    finally:
        worker2.close(timeout_s=5)
    assert again["complete"] is False
    assert again["damage"] is not None



# ============ 3. frozen snapshot + append bumps generation ============

def test_real_submit_during_persist_converges_to_db(tmp_path):
    """保存期间走**真实 submit** 追加：最终库必须与内存一致。

    第 59 轮要求：释放返回后库可以暂时是冻结旧快照，但必须再有一次落库
    把新追加写进去（补偿落库），最终库与内存一致；并且断言看的是**库内容**，
    不只是引用计数。
    """
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="rs")
    worker = _worker(db, Boundary(), onset_limit=1)
    worker.start()
    try:
        frames = [_frame(i) for i in range(4)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(1000.0 + i) for i in range(4)])
        assert _wait(lambda: worker.status()["ok"] >= 1)

        ledger = worker._event_ledgers.get(event)
        assert ledger is not None, "首个事件应持有账目"
        before = ledger.as_dict()["dropped_count"]
        assert before > 0, "预算 1 + 4 帧必然淘汰"

        entered = threading.Event()
        release = threading.Event()
        original = worker._persist_ledger_frozen

        def slow_persist(event_id, frozen):
            entered.set()
            release.wait(10)
            return original(event_id, frozen)

        worker._persist_ledger_frozen = slow_persist

        released = []
        thread = threading.Thread(
            target=lambda: released.append(worker._release_ledger(event)))
        thread.start()
        assert entered.wait(10), "释放线程未进入保存"

        # 保存卡住期间：**真实 submit**（同事件 close），走真实追加路径
        more = [_frame(50 + i) for i in range(3)]
        worker.submit(event, more[-1], frames=more, observed_at=1000.0,
                      stage="close",
                      source_frames=[_src(1000.0) for _ in range(3)])
        during = ledger.as_dict()["dropped_count"]
        assert during >= before, (before, during)

        release.set()
        thread.join(timeout=15)
        worker._persist_ledger_frozen = original
        assert _wait(lambda: worker.status()["ok"] >= 2), worker.status()

        # ---- 断言在 close() 之前：库与内存必须一致 ----
        mem = worker._event_ledgers.get(event)
        memory = mem.as_dict() if mem is not None else None
        saved = _panel(db, event)["selection"]
        assert saved["dropped_count"] >= before, (before, saved)
        if memory is not None:
            assert saved["dropped_count"] == memory["dropped_count"], (
                saved["dropped_count"], memory["dropped_count"])
            assert saved["candidates"] == memory["candidates"], (
                saved["candidates"], memory["candidates"])
    finally:
        worker.close(timeout_s=5)

def test_frozen_snapshot_matches_db(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="fz")
    worker = _worker(db, Boundary(), onset_limit=1)

    from scam.l1_material import FrameFact
    from scam.understanding_worker import UnderstandingWorker
    ledger = worker._ledger_for_event(event)
    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("personx1",),
                         camera_id="cam1", run_id="run1")
               for i in range(4)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=1, stage="onset", keep_report=True)
    worker._ledger_append(event, ledger, stage="onset", report=report,
                          kept_frames=kept)
    frozen = ledger.as_dict()
    worker._persist_ledger_frozen(event, frozen)

    saved = _event_row(db, event)["selection_ledger"]
    assert saved["dropped_count"] == frozen["dropped_count"]
    assert saved["candidates"] == frozen["candidates"]
    worker.close(timeout_s=5)



# ============ 4. real L3 reselect drops enter production ledger ============

def test_real_l3_reselect_drops_enter_selection(tmp_path):
    db = str(tmp_path / "e.db")
    event = _seed(db, objects=True, tag="l3r")
    provider = Boundary()
    worker = _worker(db, provider, l2=True)
    worker.start()
    try:
        frames = [_frame(i) for i in range(6)]
        worker.submit(event, frames[-1], frames=frames, observed_at=1000.0,
                      source_frames=[_src(999.0 + i * 0.1)
                                     for i in range(6)])
        assert _wait(lambda: worker.status()["ok"] >= 1)
    finally:
        worker.close(timeout_s=5)

    payload = _panel(db, event)
    assert payload is not None
    layers = payload.get("layers") or {}
    assert layers.get("l2_skip_reason") != "layers_not_run", layers
    selection = payload["selection"]
    assert "rounds" in selection
    # request must remain provider-received (independent SHA)
    request = payload["request"]
    call = provider.calls[-1]
    assert len(call["sha"]) == len(request["images"])
    for index, entry in enumerate(request["images"]):
        assert call["sha"][index] == entry["sha256"], (index, entry)


def test_reselect_dedupe_is_event_scoped():
    from scam.l1_material import FrameFact, SelectionLedger
    from scam.understanding_worker import UnderstandingWorker

    records = [FrameFact(_frame(i),
                         frame_id="frame:cam1:run1:%.3f" % (1000.0 + i),
                         observed_at=1000.0 + i, facts=("personx1",),
                         motion=0.2 * (i + 1),
                         camera_id="cam1", run_id="run1")
               for i in range(6)]
    kept, report = UnderstandingWorker._select_frame_facts(
        records, [], limit=2, stage="close", keep_report=True)
    assert report["dropped"], "must really produce drops"

    class Harness:
        _lock = threading.Lock()
        _pending_lock = threading.Lock()
        _stats = {}
        _event_ledgers = {}
        _ledger_gen = {}
        _l3_event_ledger = None
        _l3_event_id = None
        _ledger_for_event = lambda self, eid: self._ledger
        _record_reselect = UnderstandingWorker._record_reselect
        _ledger_append = UnderstandingWorker._ledger_append

    h1 = Harness()
    h1._ledger = SelectionLedger()
    h1._l3_event_ledger = h1._ledger
    h1._l3_event_id = "ev-A"
    h1._event_ledgers["ev-A"] = h1._ledger
    h1._record_reselect(records, kept, report, stage="close")
    first = h1._ledger.as_dict()
    assert first["dropped_count"] == len(report["dropped"])

    # same event, same report again: no double count
    h1._record_reselect(records, kept, report, stage="close")
    again = h1._ledger.as_dict()
    assert again["dropped_count"] == first["dropped_count"]

    # different event, SAME material and report: must be counted again
    h2 = Harness()
    h2._ledger = SelectionLedger()
    h2._l3_event_ledger = h2._ledger
    h2._l3_event_id = "ev-B"
    h2._event_ledgers["ev-B"] = h2._ledger
    h2._record_reselect(records, kept, report, stage="close")
    second = h2._ledger.as_dict()
    assert second["dropped_count"] == len(report["dropped"])


def test_success_releases_refs_before_close(tmp_path):
    db = str(tmp_path / "e.db")
    provider = Boundary()
    worker = _worker(db, provider)
    events = [_seed(db, camera="cr%d" % i, run="rr%d" % i, t=1000.0 + i,
                    frame_id="fr%d" % i, tag="cr%d" % i) for i in range(3)]
    worker.start()
    try:
        for index, event in enumerate(events):
            frame = _frame(index)
            worker.submit(event, frame, frames=[frame],
                          observed_at=1000.0 + index,
                          source_frames=[_src(1000.0 + index,
                                              camera="cr%d" % index,
                                              run="rr%d" % index)])
            assert _wait(lambda: worker.status()["ok"] >= index + 1)
        # NOT closing: ledger and refs must be released once processing ends.
        # 释放发生在 _understand 返回后的 finally 段，ok 计数先变；
        # 因此这里**轮询**到释放完成，而不是紧接 ok 断言（避免假失败）。
        assert _wait(lambda: not worker._ledger_refs
                     and not worker._event_ledgers, timeout=10), (
            worker._ledger_refs, list(worker._event_ledgers))
    finally:
        worker.close(timeout_s=5)
