"""Independent review of two p60 contracts (read-only, no product edits).

Model boundary stub: the provider below is a stub *only* at the model
boundary.  It receives the frames the worker really passes to a provider and
computes sha256(frame.tobytes()) itself, so the persisted request manifest can
be compared against what was actually delivered without trusting any metadata
written by the code under test.  The L2 relation source is likewise a
fixed-candidate stub (not real inference).  Everything else exercised here is
production code: real submit -> real worker thread -> real enhancement chain ->
real L3 assembly -> real SQLite rows.

Line A: a real L3 tail reselection (upstream material wider than the L3 send
budget) must land in the production ledger as its own stage="l3_reselect"
round whose drops are non-empty, and must not be confused with the onset
round drops.

Line B: a snapshot handoff stuck inside persistence must still end with the
database equal to memory after a real submit appended during the stall; and a
failed persist at close() must leave an event-scoped ledger_damage whose
reason is ledger_persist_failed_on_stop.
"""

import hashlib
import json
import threading
import time

import numpy as np

FRAME_W = 800
FRAME_H = 450

#: Upstream material offered to the worker.  Wider than the default L3 send
#: budget so that a tail reselection has to really drop frames.
N_FRAMES = 8

#: Default L3 send budget (max_frames) and therefore the expected image count.
SEND_BUDGET = 3


def _mkframe(seed):
    """Distinct pixels per seed so content hashes differ frame to frame."""
    frame = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    frame[:, :] = (seed * 37 + 11) % 251
    frame[0, 0, 0] = seed % 256
    frame[7, 13, 1] = (seed * 5) % 256
    return frame


def _digest(frame):
    array = np.ascontiguousarray(frame)
    return hashlib.sha256(array.tobytes()).hexdigest()


class ModelBoundaryStub:
    """Stub only at the model boundary; hashes the frames it really got.

    Individual boundary calls can be held open with block_at(), so a test can
    place a deterministic stall at a chosen point of the real pipeline.
    """

    def __init__(self, block_on_first=False):
        self.calls = []
        self._lock = threading.Lock()
        self._blocks = {}
        if block_on_first:
            self.block_at(0)

    def block_at(self, ordinal):
        """Hold the ordinal-th boundary call until its gate is released."""
        entered = threading.Event()
        gate = threading.Event()
        self._blocks[int(ordinal)] = (entered, gate)
        return entered, gate

    def wait_entered(self, ordinal=0, timeout=20.0):
        block = self._blocks.get(int(ordinal))
        assert block is not None, "ordinal %r was never blocked" % (ordinal,)
        return block[0].wait(timeout)

    def release(self, ordinal=None):
        if ordinal is None:
            for _entered, gate in list(self._blocks.values()):
                gate.set()
            return
        self._blocks[int(ordinal)][1].set()

    def understand_frames(self, prompt, frames, frames_meta=None):
        received = list(frames or ())
        with self._lock:
            ordinal = len(self.calls)
            # The reply text carries the call ordinal, so a persisted
            # description can be joined back to the exact boundary call that
            # produced it (that join is done here, independently of the code
            # under test).
            self.calls.append({
                "n": len(received),
                "sha": [_digest(frame) for frame in received],
                "text": "第%d次观察：画面中有一名人员。" % (ordinal + 1),
            })
            record = self.calls[-1]
        block = self._blocks.get(ordinal)
        if block is not None:
            entered, gate = block
            entered.set()
            gate.wait(20.0)
        return {"text": record["text"]}

    def call_for_text(self, text):
        for record in list(self.calls):
            if record["text"] == text:
                return record
        return None


class L2RelationStub:
    """Fixed L2 relation candidates (not real inference)."""

    def __call__(self, _context):
        from scam.l2_contract import RelationCandidate, Uncertainty
        return [RelationCandidate("person-a", "box-b", "holding", "spatial",
                                  0.8, "v1", Uncertainty())]


def _open_motion_event(db, *, camera, run, observed_at, frame_id, tag):
    """Open a real event through the projector, then attach object rows.

    Object observations must share observed_at with one submitted source frame;
    otherwise L2 can only report skipped_no_boxes and the "real enhancement
    chain" precondition of Line A would not hold.
    """
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=observed_at, frame_id=frame_id))
        opened = [item.event_id for item in decisions
                  if item.action == "opened"]
        assert opened, "projector produced no opened event"
        event_id = opened[-1]
        members = (("person-a", [0.12, 0.10, 0.18, 0.28]),
                   ("box-b", [0.48, 0.42, 0.22, 0.24]))
        for slot, (object_ref, bbox) in enumerate(members):
            observation_id = "%s:obj:%d" % (tag, slot)
            store.conn.execute(
                "insert into observations (observation_id, camera_id, run_id,"
                " frame_id, observed_at, time_kind, kind, object_ref, sub,"
                " payload, evidence_refs, received_at)"
                " values (?,?,?,?,?,?,?,?,?,?,?,?)",
                (observation_id, camera, run, frame_id, observed_at,
                 "host_receive", "object", object_ref, 0,
                 json.dumps({"bbox": bbox, "cls": "person"}), "[]",
                 observed_at))
            store.conn.execute(
                "insert into event_observations (event_id, observation_id,"
                " role, attached_at) values (?,?,?,?)",
                (event_id, observation_id, "member", observed_at))
        store.conn.commit()
    return event_id


def _build_worker(db, provider):
    """Production worker with a real, enabled enhancement chain."""
    from scam.p3_pipeline import EnhancementPipeline
    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(str(db), provider, model_ref="synthetic")
    worker.block_when_full = True
    worker.enhancement = EnhancementPipeline(
        l2_runner=L2RelationStub(), l4_fuser=lambda _ctx, _rel: None)
    return worker


def _stamps(base, count):
    """Strictly increasing stamps ending exactly at base."""
    return [base - (count - 1 - index) * 0.1 for index in range(count)]


def _sources(camera, run, stamps):
    return [{"source_id": "frame:%s:%s:%.3f" % (camera, run, stamp),
             "observed_at": stamp,
             "camera_id": camera,
             "run_id": run,
             "facts": ()} for stamp in stamps]


def _await(predicate, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _latest_description(db, event_id):
    """Newest persisted description: (payload dict, text column)."""
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        versions = store.description_versions(event_id)
    assert versions, "event %s has no persisted description" % (event_id,)
    latest = versions[-1]
    payload = json.loads(latest["payload"] or "{}")
    return payload, latest["text"]


def _event_payload(db, event_id):
    """The events row payload (home of event-scoped damage markers)."""
    from scam.event_store import EventStore

    with EventStore(str(db)) as store:
        row = store.conn.execute(
            "select payload from events where event_id=?",
            (event_id,)).fetchone()
    assert row is not None, "event %s missing" % (event_id,)
    return json.loads(row["payload"] or "{}")


def _reselect_rounds(selection):
    """1-based round numbers of l3_reselect rounds in a persisted selection."""
    return [index + 1
            for index, entry in enumerate(selection.get("rounds") or ())
            if (entry or {}).get("stage") == "l3_reselect"]


def _other_rounds(selection):
    return [index + 1
            for index, entry in enumerate(selection.get("rounds") or ())
            if (entry or {}).get("stage") != "l3_reselect"]


def _drops_in_rounds(selection, round_numbers):
    wanted = set(round_numbers)
    return [item for item in (selection.get("dropped") or ())
            if item.get("round") in wanted]


def _assert_request_matches_boundary(provider, payload):
    """Compare the persisted request manifest with the stub own hashes."""
    _payload, text = payload
    request = _payload["request"]
    call = provider.call_for_text(text)
    assert call is not None, ("persisted text matches no boundary call", text)
    assert call["n"] == request["n_images"], (call["n"], request)
    assert len(call["sha"]) == len(request["images"]), (call, request)
    for index, entry in enumerate(request["images"]):
        assert call["sha"][index] == entry["sha256"], (
            "digest mismatch at image %d" % index, entry)

# ---------------------------------------------------------------------------
# Line A, case 1: a real tail reselection enters the production ledger
# ---------------------------------------------------------------------------

def test_real_l3_reselect_round_lands_in_ledger(tmp_path):
    """Upstream material wider than the L3 budget must really record a round.

    Asserts on the persisted payload only: an l3_reselect round exists, that
    very round dropped something, and the onset round drops stay attributed to
    the onset round (separable by round number, never merged into the tail).
    """
    db = tmp_path / "review_a1.db"
    base = 1000.0
    stamps = _stamps(base, N_FRAMES)
    event_id = _open_motion_event(
        db, camera="camA1", run="runA1", observed_at=base,
        frame_id="frameA1", tag="A1")

    frames = [_mkframe(seed) for seed in range(N_FRAMES)]
    provider = ModelBoundaryStub()
    worker = _build_worker(db, provider)
    worker.start()
    try:
        accepted = worker.submit(
            event_id, frames[-1], frames=frames, observed_at=base,
            source_frames=_sources("camA1", "runA1", stamps))
        assert accepted is True, "submit rejected: %r" % (worker.status(),)
        assert _await(lambda: worker.status()["ok"] >= 1), worker.status()
    finally:
        worker.close(timeout_s=5)

    payload, text = _latest_description(db, event_id)
    layers = payload.get("layers") or {}

    # The enhancement chain must really have run, not the layers_not_run skip.
    assert layers.get("l2_skip_reason") != "layers_not_run", (
        "enhancement chain did not run", layers)
    assert (layers.get("l2") or {}).get("status") == "ok", layers.get("l2")

    selection = payload["selection"]
    stages = [(entry or {}).get("stage") for entry in selection["rounds"]]
    assert "l3_reselect" in stages, (
        "no tail reselection round persisted", stages)

    tail_rounds = _reselect_rounds(selection)
    assert tail_rounds, stages
    tail_drops = _drops_in_rounds(selection, tail_rounds)
    assert tail_drops, ("reselect round recorded no drops", stages,
                        selection.get("dropped"))
    for item in tail_drops:
        assert item.get("reason"), item
        assert str(item.get("frame_id") or "").startswith("frame:"), item

    # The onset round really did evict duplicates, and those stay in their own
    # round: the tail eviction is not the onset eviction.
    onset_rounds = _other_rounds(selection)
    assert onset_rounds, stages
    onset_drops = _drops_in_rounds(selection, onset_rounds)
    assert onset_drops, ("no onset-round drops to contrast against", stages)
    for item in onset_drops:
        assert item["round"] not in tail_rounds, (
            "an onset eviction was counted as the tail reselection", item)
    onset_frame_ids = {item.get("frame_id") for item in onset_drops}
    tail_frame_ids = {item.get("frame_id") for item in tail_drops}
    assert tail_frame_ids, tail_drops
    assert not (tail_frame_ids & onset_frame_ids), (
        "tail and onset evictions are the same frames", tail_frame_ids,
        onset_frame_ids)

    # Upstream material was genuinely wider than what the model received.
    handoff_frames = int((layers.get("l1") or {}).get("frames") or 0)
    request = payload["request"]
    assert request["n_images"] == SEND_BUDGET, request
    assert handoff_frames > request["n_images"], (
        "upstream material was not wider than the send budget",
        handoff_frames, request["n_images"])

    # The request manifest equals what the boundary really received.
    _assert_request_matches_boundary(provider, (payload, text))


# ---------------------------------------------------------------------------
# Line A, case 2: dedupe is per event; another event records its own round
# ---------------------------------------------------------------------------

def test_reselect_is_event_scoped_for_same_material(tmp_path):
    """Same event plus same report does not grow; another event records its own.

    Both events are fed identical pixels *and* identical source identities, so
    the event component of the dedupe key is the only thing that can keep the
    second event from being treated as a duplicate report.
    """
    db = tmp_path / "review_a2.db"
    base = 1000.0
    stamps = _stamps(base, N_FRAMES)
    frames = [_mkframe(seed) for seed in range(N_FRAMES)]
    shared = _sources("shared", "batch", stamps)
    shared_ids = {entry["source_id"] for entry in shared}

    event_a = _open_motion_event(
        db, camera="camA2", run="runA2", observed_at=base,
        frame_id="frameA2", tag="A2")
    event_b = _open_motion_event(
        db, camera="camB2", run="runB2", observed_at=base,
        frame_id="frameB2", tag="B2")

    provider = ModelBoundaryStub()
    worker = _build_worker(db, provider)
    worker.start()
    try:
        worker.submit(event_a, frames[-1], frames=frames, observed_at=base,
                      source_frames=shared)
        assert _await(lambda: worker.status()["ok"] >= 1), worker.status()
        first_selection = _latest_description(db, event_a)[0]["selection"]
        first_rounds = _reselect_rounds(first_selection)
        assert first_rounds, ("no tail round on the first pass",
                              first_selection["rounds"])
        first_drops = _drops_in_rounds(first_selection, first_rounds)
        assert first_drops, first_selection["dropped"]

        # (a) same event, identical report again: the tail round must not grow.
        worker.submit(event_a, frames[-1], frames=frames, observed_at=base,
                      source_frames=shared)
        assert _await(lambda: worker.status()["ok"] >= 2), worker.status()
        repeat_selection = _latest_description(db, event_a)[0]["selection"]
        repeat_rounds = _reselect_rounds(repeat_selection)
        assert len(repeat_rounds) == len(first_rounds), (
            "a duplicate report added a tail round",
            first_selection["rounds"], repeat_selection["rounds"])
        repeat_drops = _drops_in_rounds(repeat_selection, repeat_rounds)
        assert len(repeat_drops) == len(first_drops), (
            len(first_drops), len(repeat_drops))
        assert sorted(item["frame_id"] for item in repeat_drops) == \
            sorted(item["frame_id"] for item in first_drops)

        # (b) another event, same material: must record its own tail round.
        worker.submit(event_b, frames[-1], frames=frames, observed_at=base,
                      source_frames=shared)
        assert _await(lambda: worker.status()["ok"] >= 3), worker.status()
        payload_b, text_b = _latest_description(db, event_b)
        payload_a, text_a = _latest_description(db, event_a)
    finally:
        worker.close(timeout_s=5)

    selection_b = payload_b["selection"]
    rounds_b = _reselect_rounds(selection_b)
    assert len(rounds_b) == 1, selection_b["rounds"]
    drops_b = _drops_in_rounds(selection_b, rounds_b)
    assert drops_b, selection_b["dropped"]
    assert all(item["frame_id"] in shared_ids for item in drops_b), drops_b

    # Event B processing must not have touched event A.
    selection_a = payload_a["selection"]
    rounds_a = _reselect_rounds(selection_a)
    assert len(rounds_a) == len(first_rounds), (
        "event B leaked tail rounds into event A", rounds_a, first_rounds)
    assert {item["frame_id"] for item in selection_a["dropped"]} == \
        {item["frame_id"] for item in first_selection["dropped"]}, (
            "event B altered event A drops", selection_a["dropped"])

    for payload in ((payload_a, text_a), (payload_b, text_b)):
        assert payload[0]["request"]["n_images"] == SEND_BUDGET, payload[0]
        _assert_request_matches_boundary(provider, payload)


# ---------------------------------------------------------------------------
# Line B, case 1: stuck persist plus a real submit -> DB converges to memory
# ---------------------------------------------------------------------------

def test_stuck_persist_with_real_submit_converges_before_close(tmp_path):
    """A snapshot stuck in persistence must not swallow an append made meanwhile.

    The stall is installed on the real release path (``_persist_ledger_frozen``
    as called by ``_release_ledger``), which is where the frozen snapshot is
    written outside the lock.  While that save is held, two real submits
    arrive: the first becomes the follow-up call and the second merges into it,
    so new rounds land in the same in-memory ledger.

    A second boundary call is kept open so the follow-up cannot persist by
    itself; the only thing that can carry the appended rounds into the database
    is the release path superseding its own stale snapshot.  Once the follow-up
    is allowed to finish, database and memory must be equal -- and every
    assertion happens before ``worker.close()``.
    """
    db = tmp_path / "review_b1.db"
    base = 1000.0
    stamps = _stamps(base, N_FRAMES)
    event_id = _open_motion_event(
        db, camera="camB1", run="runB1", observed_at=base,
        frame_id="frameB1", tag="B1")

    frames = [_mkframe(seed) for seed in range(N_FRAMES)]
    provider = ModelBoundaryStub()
    first_entered, first_gate = provider.block_at(0)
    _second_entered, second_gate = provider.block_at(1)

    worker = _build_worker(db, provider)
    original_persist = worker._persist_ledger_frozen
    worker.start()
    try:
        worker.submit(event_id, frames[-1], frames=frames, observed_at=base,
                      source_frames=_sources("camB1", "runB1", stamps))
        assert first_entered.wait(20.0), "the first boundary call never ran"

        ledger = worker._event_ledgers.get(event_id)
        assert ledger is not None, "no in-memory ledger to hand off"
        stalled = ledger.as_dict()
        assert stalled["dropped_count"] > 0, stalled
        rounds_before = len(stalled["rounds"])

        entered = threading.Event()
        gate = threading.Event()
        save_calls = []

        def slow_persist(event, frozen):
            save_calls.append(event)
            # Hold only the first save (the release handoff snapshot).
            if not entered.is_set():
                entered.set()
                gate.wait(20.0)
            return original_persist(event, frozen)

        worker._persist_ledger_frozen = slow_persist

        # Let the model answer once; the worker then reaches the release save,
        # which slow_persist holds open.
        first_gate.set()
        assert entered.wait(20.0), "the release path never entered persistence"

        # Real submits while the save is held: append, then merge-into-pending.
        more_one = [_mkframe(200 + index) for index in range(3)]
        more_two = [_mkframe(300 + index) for index in range(3)]
        worker.submit(event_id, more_one[-1], frames=more_one,
                      observed_at=base + 1.0,
                      source_frames=_sources(
                          "camB1", "runB1",
                          _stamps(base + 1.0, len(more_one))))
        worker.submit(event_id, more_two[-1], frames=more_two,
                      observed_at=base + 2.0,
                      source_frames=_sources(
                          "camB1", "runB1",
                          _stamps(base + 2.0, len(more_two))))
        assert worker._stats.get("merged", 0) >= 1, (
            "the second submit did not merge into the pending call",
            worker._stats)

        appended = ledger.as_dict()
        assert appended["dropped_count"] > stalled["dropped_count"], (
            "no round was appended during the stall",
            stalled["dropped_count"], appended["dropped_count"])
        assert len(appended["rounds"]) > rounds_before, (
            rounds_before, len(appended["rounds"]))
        appended_drops = appended["dropped_count"]

        # Release the held save.  The follow-up call is still blocked at the
        # second boundary call, so nothing else can write the ledger.
        gate.set()
        deadline = time.monotonic() + 15.0
        persisted = stalled
        while time.monotonic() < deadline:
            persisted = _latest_description(db, event_id)[0]["selection"]
            if persisted["dropped_count"] >= appended_drops:
                break
            time.sleep(0.02)

        # --- assertions before close() ---
        # The appended rounds really reached the database (the stuck snapshot
        # was superseded), not just the in-memory ledger.
        assert persisted["dropped_count"] > stalled["dropped_count"], (
            "the stuck snapshot was never superseded in the database",
            stalled["dropped_count"], persisted["dropped_count"])
        assert persisted["dropped_count"] >= appended_drops, (
            "rounds appended during the stall never reached the database",
            appended_drops, persisted["dropped_count"])
        assert len(save_calls) >= 2, (
            "no compensating save happened after the held one", save_calls)

        # Now let the follow-up call finish and verify full convergence.
        second_gate.set()
        assert _await(lambda: worker.status()["ok"] >= 2), worker.status()

        memory = worker._event_ledgers.get(event_id)
        assert memory is not None, (
            "the ledger vanished from memory during the handoff")
        in_memory = memory.as_dict()
        persisted = _latest_description(db, event_id)[0]["selection"]
        assert persisted["dropped_count"] == in_memory["dropped_count"], (
            "database dropped_count disagrees with memory",
            persisted["dropped_count"], in_memory["dropped_count"])
        assert persisted["candidates"] == in_memory["candidates"], (
            "database candidates disagrees with memory",
            persisted["candidates"], in_memory["candidates"])
        assert len(persisted["rounds"]) == len(in_memory["rounds"]), (
            len(persisted["rounds"]), len(in_memory["rounds"]))
    finally:
        provider.release()
        gate.set()
        worker._persist_ledger_frozen = original_persist
        worker.close(timeout_s=10)


# ---------------------------------------------------------------------------
# Line B, case 2: a failed persist at close leaves event-scoped damage
# ---------------------------------------------------------------------------

def test_close_persist_failure_marks_event_scope(tmp_path):
    """A failed persist on shutdown must be recorded on the event itself.

    The ledger is real production state; only the store call is made to fail.
    The failure must appear as events.payload.ledger_damage, not only as a
    worker counter that vanishes with the process.
    """
    db = tmp_path / "review_b2.db"
    base = 2000.0

    class FailingModel:
        """Stub at the model boundary: always fails, so no description is made."""

        def understand_frames(self, prompt, frames, frames_meta=None):
            raise RuntimeError("model_unavailable_in_review")

    event_id = _open_motion_event(
        db, camera="camB2", run="runB2", observed_at=base,
        frame_id="frameB2", tag="B2")

    from scam.understanding_worker import UnderstandingWorker

    worker = UnderstandingWorker(str(db), FailingModel(),
                                 model_ref="synthetic", onset_frame_limit=1)
    worker.block_when_full = True
    worker.start()
    try:
        frames = [_mkframe(400 + index) for index in range(5)]
        worker.submit(event_id, frames[-1], frames=frames, observed_at=base,
                      source_frames=_sources(
                          "camB2", "runB2", _stamps(base, len(frames))))
        assert _await(lambda: worker.status()["failed"] >= 1), worker.status()
        # A failed attempt keeps the accumulated ledger in memory, so close()
        # really has something to persist (and fail at).
        assert event_id in worker._event_ledgers, list(worker._event_ledgers)
    finally:
        worker._persist_ledger_snapshot = lambda *args, **kwargs: False
        worker.close(timeout_s=5)

    event_payload = _event_payload(db, event_id)
    damage = event_payload.get("ledger_damage")
    assert damage is not None, (
        "no event-scoped damage marker after a failed stop persist",
        sorted(event_payload.keys()))
    assert damage.get("reason") == "ledger_persist_failed_on_stop", damage
    assert damage.get("dropped_count", 0) > 0, damage
    # No description was produced, so the marker is the only trace left.
    from scam.event_store import EventStore
    with EventStore(str(db)) as store:
        assert not store.description_versions(event_id), (
            "a description was fabricated just to store the ledger")
    # The failure was counted too, not silently swallowed.
    assert worker._stats.get("ledger_persist_dropped", 0) >= 1, worker._stats
