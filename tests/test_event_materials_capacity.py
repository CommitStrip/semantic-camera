"""Tests for EventMaterialPool capacity eviction position protection,
retrieval references, and separated capacity vs coverage-loss accounting.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from scam.event_materials import (
    CAPACITY_EVICTION_REASONS,
    EVICT_REASON_EVENT_FRAME_CAP,
    EVICT_REASON_POOL_TOTAL_CAP,
    EVICT_REASON_TASK_BUDGET,
    IMAGE_REFUSAL_REASONS,
    LOSS_KIND_CAPACITY_EVICTION,
    LOSS_KIND_COVERAGE_LOSS,
    REFUSE_FRAME_BYTES_OVER_TOTAL,
    REFUSE_POOL_FULL,
    ROLE_LATEST,
    ROLE_MIDDLE,
    ROLE_START,
    ROLE_TURNING,
    EventMaterialPool,
    SequenceFrame,
    _merge_and_bound,
    observe_window_materials,
)


CAM = "cam1"
RUN = "run1"
CFG = 1
OBJ = "cam1:run1:track:1"
EVT = "cam1:run1:event:1"


class _FakeClock:
    def __init__(self, start=1000.0, step=100.0):
        self._now = float(start)
        self._step = float(step)

    def __call__(self):
        cur = self._now
        self._now += self._step
        return cur


class _UniqueBindingSource:
    """Minimal read-only binding source returning a deterministic unique event."""

    def __init__(self, *, event_by_object=None):
        self._event_by_object = dict(event_by_object or {OBJ: EVT})

    def resolve_material_binding(self, *, camera_id, run_id, config_version,
                                 object_ids=(), frames=(),
                                 frame_time_kind=None):
        ids = tuple(object_ids or ())
        if not ids:
            return {"status": "not_aggregatable",
                    "reason": "object_ids_missing",
                    "binding": None, "frames": ()}
        object_id = ids[0]
        event_id = self._event_by_object.get(object_id, EVT)
        rows = [{"frame_id": row.get("frame_id"), "t_ms": 1000.0,
                 "time_kind": frame_time_kind or "media_relative",
                 "refs": (object_id,)}
                for row in frames]
        return {
            "status": "unique",
            "reason": None,
            "binding": {
                "camera_id": camera_id,
                "run_id": run_id,
                "config_version": config_version,
                "object_id": object_id,
                "track_id": object_id.rsplit(":", 1)[-1],
                "event_id": event_id,
                "event_occurrence": 1,
                "event_t_start": 0.0,
                "event_t_last": 1e9,
                "time_kind": frame_time_kind or "media_relative",
                "t_ms": 1000.0,
            },
            "frames": tuple(rows),
        }


def _img(height=10, width=10, fill=1):
    return np.full((height, width, 3), fill, dtype=np.uint8)


def _frame_row(fid, t_ms, *, reason=None, img=None, media_offset_s=None,
               url=None, ref_id=None, segment_path=None, source_path=None,
               observed_at=None, retrieval_ref=None):
    row = {
        "frame_id": fid,
        "frame_bgr": _img() if img is None else img,
        "t_capture_ms": float(t_ms),
        "timestamp_kind": "media_relative",
        "material_reason": reason,
    }
    if media_offset_s is not None:
        row["media_offset_s"] = media_offset_s
    if url is not None:
        row["url"] = url
    if ref_id is not None:
        row["ref_id"] = ref_id
    if segment_path is not None:
        row["segment_path"] = segment_path
    if source_path is not None:
        row["source_path"] = source_path
    if observed_at is not None:
        row["observed_at"] = observed_at
    if retrieval_ref is not None:
        row["retrieval_ref"] = retrieval_ref
    return row


def _observe_one(pool, row, *, window_id, material_id, object_id=OBJ,
                 material_reason=None):
    return pool.observe(
        camera_id=CAM,
        run_id=RUN,
        config_version=CFG,
        window_key=(CAM, RUN, CFG, window_id),
        window_id=window_id,
        material_id=material_id,
        frames=[row],
        object_ids=(object_id,),
        frame_time_kind="media_relative",
        material_reason=material_reason,
    )


def test_capacity_eviction_protects_start_and_latest_over_three_frame_budget():
    """Exceeding a 3-frame pool budget evicts middle frames while keeping
    positional start (index 0) and latest (last index) even when neither has
    material_reason='change_start'."""
    one_frame_pixels = 10 * 10
    one_frame_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_frame_pixels * 3,
        max_total_bytes=one_frame_bytes * 3,
        mono_ms=_FakeClock(),
    )

    # Sequence of 5 frames (exceeds 3-frame budget); start and latest both have
    # non-change_start material_reason so frame.role() stays ROLE_MIDDLE.
    seq = [
        _frame_row("f0", 100, reason="patrol", media_offset_s=1.0,
                   ref_id="rec:seg0"),
        _frame_row("f1", 200, reason="latest", media_offset_s=2.0,
                   ref_id="rec:seg1"),
        _frame_row("f2", 300, reason="patrol", media_offset_s=3.0,
                   ref_id="rec:seg2"),
        _frame_row("f3", 400, reason="latest", media_offset_s=4.0,
                   ref_id="rec:seg3"),
        _frame_row("f4", 500, reason="latest", media_offset_s=5.0,
                   ref_id="rec:seg4"),
    ]
    for idx, row in enumerate(seq):
        rec = _observe_one(pool, row, window_id=idx + 1,
                           material_id=f"mat-{idx}")
        assert rec["status"] == "aggregated_allowed"
        assert rec["refused"] == 0

    retained = pool.retained_frames(EVT, OBJ, identity=(CAM, RUN, CFG))
    retained_ids = [r["frame_id"] for r in retained]
    assert len(retained_ids) == 3
    assert retained_ids[0] == "f0", "positional start frame must be protected"
    assert retained_ids[-1] == "f4", "positional latest frame must be protected"
    assert retained[0]["role"] == ROLE_START
    assert retained[-1]["role"] == ROLE_LATEST

    # Verify raw SequenceFrame.role() semantics were NOT altered.
    entry = pool._entry_for(EVT, OBJ, identity=(CAM, RUN, CFG))
    assert entry.frames[0].role() == ROLE_MIDDLE
    assert entry.frames[-1].role() == ROLE_MIDDLE

    snap = pool.snapshot()
    evictions = snap["recent_evictions"]
    evicted_ids = [ev["frame_id"] for ev in evictions]
    assert evicted_ids == ["f1", "f2"], "only middle frames may be evicted"
    assert "f0" not in evicted_ids and "f4" not in evicted_ids
    assert all(ev["positional_role"] == ROLE_MIDDLE for ev in evictions)
    assert all(ev["reason"] == EVICT_REASON_POOL_TOTAL_CAP for ev in evictions)
    assert snap["counts"]["frames_evicted"] == 2
    assert snap["counts"]["coverage_losses"] == 0
    assert snap["recent_coverage_losses"] == []


def test_capacity_eviction_preserves_turning_middle_and_evicts_unverified_middle():
    """Within middle frames, change_start (ROLE_TURNING) is preserved and the
    oldest unverified middle_sample frame is evicted first."""
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 4,
        max_total_bytes=one_bytes * 4,
        mono_ms=_FakeClock(),
    )
    seq = [
        _frame_row("f0", 100, reason=None, media_offset_s=1.0),
        _frame_row("f1", 200, reason="change_start", media_offset_s=2.0),
        _frame_row("f2", 300, reason="patrol", media_offset_s=3.0),
        _frame_row("f3", 400, reason="latest", media_offset_s=4.0),
        _frame_row("f4", 500, reason="latest", media_offset_s=5.0),
    ]
    for idx, row in enumerate(seq):
        _observe_one(pool, row, window_id=idx + 1, material_id=f"m{idx}")

    retained_ids = [r["frame_id"] for r in pool.retained_frames(EVT, OBJ)]
    assert retained_ids == ["f0", "f1", "f3", "f4"]
    evictions = pool.snapshot()["recent_evictions"]
    assert [e["frame_id"] for e in evictions] == ["f2"]


def test_capacity_eviction_cross_event_does_not_evict_other_event_start_or_latest():
    """An older event with only [start, latest] must not lose its start/latest
    frame when another event has evictable middle frames."""
    obj1, evt1 = "cam1:run1:track:1", "cam1:run1:event:1"
    obj2, evt2 = "cam1:run1:track:2", "cam1:run1:event:2"
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(
            event_by_object={obj1: evt1, obj2: evt2}),
        max_frames_per_event=6,
        max_total_pixels=one_px * 5,
        max_total_bytes=one_bytes * 5,
        mono_ms=_FakeClock(),
    )
    # Event 1 (older): only start + latest (2 frames)
    _observe_one(pool, _frame_row("e1_0", 100, reason="patrol"),
                 window_id=1, material_id="m1", object_id=obj1)
    _observe_one(pool, _frame_row("e1_1", 200, reason="latest"),
                 window_id=2, material_id="m2", object_id=obj1)
    # Event 2 (newer): start + middle + latest (3 frames) -> pool full (5/5)
    _observe_one(pool, _frame_row("e2_0", 300, reason="patrol"),
                 window_id=3, material_id="m3", object_id=obj2)
    _observe_one(pool, _frame_row("e2_1", 400, reason="patrol"),
                 window_id=4, material_id="m4", object_id=obj2)
    _observe_one(pool, _frame_row("e2_2", 500, reason="latest"),
                 window_id=5, material_id="m5", object_id=obj2)
    # Event 2 adds a 4th frame -> must evict e2_1 (middle), NOT e1_0 (older start)
    rec = _observe_one(pool, _frame_row("e2_3", 600, reason="latest"),
                       window_id=6, material_id="m6", object_id=obj2)
    assert rec["refused"] == 0
    assert [r["frame_id"] for r in pool.retained_frames(evt1, obj1)] == [
        "e1_0", "e1_1"]
    assert [r["frame_id"] for r in pool.retained_frames(evt2, obj2)] == [
        "e2_0", "e2_2", "e2_3"]
    assert [e["frame_id"] for e in pool.snapshot()["recent_evictions"]] == [
        "e2_1"]


def test_only_start_and_latest_in_pool_does_not_raise_and_accounts_truthfully():
    """When only start + latest remain in the pool and capacity is exceeded:
    - Pool total cap refuses incoming frame cleanly (no exception), preserves
      [start, latest], and truthfully records coverage_loss (not middle eviction).
    - _enforce_totals_locked with only [start, latest] exits cleanly without error.
    - Per-event cap == 1 handles 2-frame sequence per existing semantics without
      error and records eviction truthfully with retrieval_ref."""
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 2,
        max_total_bytes=one_bytes * 2,
        mono_ms=_FakeClock(),
    )
    _observe_one(pool, _frame_row("start_f", 100, media_offset_s=1.0,
                                  ref_id="rec:0"),
                 window_id=1, material_id="m0")
    _observe_one(pool, _frame_row("latest_f", 200, media_offset_s=2.0,
                                  ref_id="rec:1"),
                 window_id=2, material_id="m1")

    # Pool now holds only start + latest (2/2 frames). Incoming 3rd frame hits cap.
    rec = _observe_one(
        pool,
        _frame_row("incoming_f", 300, media_offset_s=3.0, ref_id="rec:2",
                   url="file:///rec/seg.mp4"),
        window_id=3,
        material_id="m2",
    )
    assert rec["refused"] == 1
    assert rec["refused_reasons"] == {REFUSE_POOL_FULL: 1}
    assert rec["retained_ids"] == ["start_f", "latest_f"]
    assert rec["evicted"] == 0
    assert rec["evictions"] == []
    assert len(rec["coverage_losses"]) == 1
    loss = rec["coverage_losses"][0]
    assert loss["loss_kind"] == LOSS_KIND_COVERAGE_LOSS
    assert loss["reason"] == REFUSE_POOL_FULL
    assert loss["frame_id"] == "incoming_f"
    assert loss["retrieval_ref"]["media_offset_s"] == 3.0
    assert loss["retrieval_ref"]["ref_id"] == "rec:2"

    # Direct internal check: no middle victim and _enforce_totals_locked is safe.
    with pool._lock:
        assert pool._capacity_victim_locked() == (None, None)
        pool.max_total_bytes = one_bytes
        pool._enforce_totals_locked(now=9999.0)
    assert [r["frame_id"] for r in pool.retained_frames(EVT, OBJ)] == [
        "start_f", "latest_f"]

    # Per-event frame cap == 1 (only 2 frames in entry during trim): no error,
    # truthful accounting with retrieval_ref.
    pool_cap1 = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=1,
        max_total_pixels=one_px * 4,
        max_total_bytes=one_bytes * 4,
        mono_ms=_FakeClock(),
    )
    _observe_one(pool_cap1, _frame_row("s0", 100, media_offset_s=0.5,
                                       ref_id="rec:s0"),
                 window_id=1, material_id="ms0")
    rec1 = _observe_one(pool_cap1, _frame_row("s1", 200, media_offset_s=1.5,
                                              ref_id="rec:s1"),
                        window_id=2, material_id="ms1")
    assert rec1["retained_ids"] == ["s1"]
    assert rec1["evicted"] == 1
    assert len(rec1["evictions"]) == 1
    ev0 = rec1["evictions"][0]
    assert ev0["loss_kind"] == LOSS_KIND_CAPACITY_EVICTION
    assert ev0["reason"] == EVICT_REASON_EVENT_FRAME_CAP
    assert ev0["frame_id"] == "s0"
    assert ev0["retrieval_ref"]["media_offset_s"] == 0.5
    assert ev0["retrieval_ref"]["ref_id"] == "rec:s0"


def test_capacity_eviction_records_full_retrieval_ref_and_deep_copies():
    """Capacity eviction entries preserve every positioning field from the
    evicted frame (media_offset_s, url, ref_id, segment_path, source_path,
    observed_at, t_capture_ms, timestamp_kind, custom retrieval_ref) and do not
    reduce to a bare evicted flag."""
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 3,
        max_total_bytes=one_bytes * 3,
        mono_ms=_FakeClock(),
    )
    frames = [
        _frame_row("f0", 1000.0, media_offset_s=1.0, ref_id="rec:000",
                   url="file:///videos/a.mp4#t=1.0"),
        _frame_row(
            "f1",
            2400.0,
            media_offset_s=2.4,
            url="file:///videos/a.mp4#t=2.4",
            ref_id="rec:abc123",
            segment_path="/storage/cam1/2026-12-03/seg_100000.mp4",
            source_path="/mnt/media/sample.mp4",
            observed_at=1700000002.4,
            retrieval_ref={"clip_token": "tok-42"},
        ),
        _frame_row("f2", 3000.0, media_offset_s=3.0, ref_id="rec:002"),
        _frame_row("f3", 4000.0, media_offset_s=4.0, ref_id="rec:003"),
    ]
    for idx, row in enumerate(frames):
        _observe_one(pool, row, window_id=idx + 1, material_id=f"mat-{idx}")

    snap = pool.snapshot()
    assert len(snap["recent_evictions"]) == 1
    ev = snap["recent_evictions"][0]
    assert ev["frame_id"] == "f1"
    assert ev["loss_kind"] == LOSS_KIND_CAPACITY_EVICTION
    assert ev["reason"] == EVICT_REASON_POOL_TOTAL_CAP
    assert ev["t_capture_ms"] == 2400.0
    assert ev["timestamp_kind"] == "media_relative"
    assert ev["media_offset_s"] == 2.4
    assert ev["url"] == "file:///videos/a.mp4#t=2.4"
    assert ev["ref_id"] == "rec:abc123"
    ref = ev["retrieval_ref"]
    assert isinstance(ref, dict)
    assert ref["camera_id"] == CAM
    assert ref["run_id"] == RUN
    assert ref["config_version"] == CFG
    assert ref["frame_id"] == "f1"
    assert ref["event_id"] == EVT
    assert ref["object_id"] == OBJ
    assert ref["material_id"] == "mat-1"
    assert ref["t_capture_ms"] == 2400.0
    assert ref["timestamp_kind"] == "media_relative"
    assert ref["media_offset_s"] == 2.4
    assert ref["url"] == "file:///videos/a.mp4#t=2.4"
    assert ref["ref_id"] == "rec:abc123"
    assert ref["segment_path"] == "/storage/cam1/2026-12-03/seg_100000.mp4"
    assert ref["source_path"] == "/mnt/media/sample.mp4"
    assert ref["observed_at"] == 1700000002.4
    assert ref["clip_token"] == "tok-42"

    # Mutating snapshot must not corrupt pool internal accounting.
    ref["media_offset_s"] = 999.0
    assert pool.snapshot()["recent_evictions"][0]["retrieval_ref"][
        "media_offset_s"] == 2.4

    # Close report history also preserves retrieval_ref cleanly.
    pool.close_begin(reason="test_done")
    pool.release_pixels(dependencies_done=True)
    report = pool.close_report()
    assert report["history"]["recent_evictions"][0]["retrieval_ref"][
        "ref_id"] == "rec:abc123"


def test_capacity_eviction_and_coverage_loss_distinct_and_enter_l3_l4_ledger():
    """Capacity evictions and real coverage losses use distinct loss_kind and
    reason fields, stay separated in snapshot & FramePlan.as_ledger(), and
    propagate into L2Runtime's material_selection ledger toward L3/L4."""
    from scam.l2_contract import L2RelationStage
    from scam.l2_runtime import L2Runtime
    from scam.materials import MaterialsStore

    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 3,
        max_total_bytes=one_bytes * 3,
        max_frames_per_task=3,
        mono_ms=_FakeClock(),
    )
    # 1) Fill 3 frames and add a 4th -> triggers capacity eviction of f1
    for idx, offset in enumerate((1.0, 2.0, 3.0, 4.0)):
        _observe_one(
            pool,
            _frame_row(f"f{idx}", (idx + 1) * 1000.0, media_offset_s=offset,
                       ref_id=f"rec:{idx}", url=f"file:///clip.mp4#t={offset}"),
            window_id=idx + 1,
            material_id=f"m{idx}",
        )
    # 2) Trigger a real coverage loss (oversized frame exceeding pool total cap)
    oversized = _img(height=25, width=25)  # 25*25*3 = 1875 > 900 bytes
    rec_loss = _observe_one(
        pool,
        _frame_row("f_big", 4500.0, img=oversized, media_offset_s=4.5,
                   ref_id="rec:big", url="file:///clip.mp4#t=4.5"),
        window_id=5,
        material_id="m_big",
    )
    assert rec_loss["refused"] == 1
    assert rec_loss["refused_reasons"] == {REFUSE_FRAME_BYTES_OVER_TOTAL: 1}

    # 3) Plan frames with a new primary frame (4 unique frames -> limit=3 drops
    #    1 additional middle frame with EVICT_REASON_TASK_BUDGET).
    plan = pool.plan_frames(
        window_key=(CAM, RUN, CFG, 4),
        window_id=4,
        material_id="m_plan",
        primary=[
            _frame_row("f5", 5000.0, reason="latest", media_offset_s=5.0,
                       ref_id="rec:5", url="file:///clip.mp4#t=5.0"),
        ],
        limit=3,
        primary_reason="latest",
    )
    assert plan.aggregated is True
    ledger = plan.as_ledger()
    assert ledger["sent_frame_ids"][0] == "f0"
    assert ledger["sent_frame_ids"][-1] == "f5"
    assert ledger["sent_roles"][0] == ROLE_START
    assert ledger["sent_roles"][-1] == ROLE_LATEST

    cap_evictions = ledger["capacity_evictions"]
    cov_losses = ledger["coverage_losses"]
    assert ledger["capacity_evicted_count"] == len(cap_evictions)
    assert ledger["coverage_loss_count"] == len(cov_losses)
    assert len(cap_evictions) == 2  # f1 (pool_total_cap) + f2 or f3 (task_frame_budget)
    assert len(cov_losses) == 1     # f_big (frame_bytes_over_pool_cap)

    ev_reasons = {row["reason"] for row in cap_evictions}
    loss_reasons = {row["reason"] for row in cov_losses}
    assert ev_reasons == {EVICT_REASON_POOL_TOTAL_CAP, EVICT_REASON_TASK_BUDGET}
    assert loss_reasons == {REFUSE_FRAME_BYTES_OVER_TOTAL}
    assert ev_reasons.isdisjoint(loss_reasons)
    assert CAPACITY_EVICTION_REASONS.isdisjoint(IMAGE_REFUSAL_REASONS)

    for row in cap_evictions:
        assert row["loss_kind"] == LOSS_KIND_CAPACITY_EVICTION
        assert row["retrieval_ref"]["media_offset_s"] is not None
        assert row["retrieval_ref"]["ref_id"] is not None
        assert row["retrieval_ref"]["url"] is not None
        assert row["retrieval_ref"]["t_capture_ms"] is not None

    assert cov_losses[0]["loss_kind"] == LOSS_KIND_COVERAGE_LOSS
    assert cov_losses[0]["frame_id"] == "f_big"
    assert cov_losses[0]["retrieval_ref"]["media_offset_s"] == 4.5
    assert cov_losses[0]["retrieval_ref"]["ref_id"] == "rec:big"

    # 4) Verify handoff through L2Runtime's existing material_selection ledger.
    runtime = L2Runtime(
        [CAM], MaterialsStore(), L2RelationStage(model=None, budget=None),
        event_materials=pool,
    )
    runtime._record_material_selection(CAM, (CAM, RUN, CFG, 4), plan,
                                       {"status": "bound"})
    recorded = runtime.last_material_selection((CAM, RUN, CFG, 4))
    assert recorded["plan"]["capacity_evictions"] == cap_evictions
    assert recorded["plan"]["coverage_losses"] == cov_losses
    rt_snap = runtime.snapshot()
    assert rt_snap["event_materials"]["recent_evictions"][0][
        "loss_kind"] == LOSS_KIND_CAPACITY_EVICTION
    assert rt_snap["event_materials"]["recent_coverage_losses"][0][
        "loss_kind"] == LOSS_KIND_COVERAGE_LOSS


def test_observe_window_materials_forwards_retrieval_refs_on_eviction():
    """observe_window_materials forwards optional media_offset_s / ref_id / url /
    source_path attributes from package frames into capacity eviction entries."""
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 3,
        max_total_bytes=one_bytes * 3,
        mono_ms=_FakeClock(),
    )
    for idx in range(4):
        frame = SimpleNamespace(
            frame_id=f"wf{idx}",
            frame_bgr=_img(),
            t_capture_ms=(idx + 1) * 1000.0,
            timestamp_kind="media_relative",
            media_offset_s=float(idx) + 0.25,
            ref_id=f"rec:w{idx}",
            url=f"file:///recordings/w{idx}.mp4",
        )
        pkg = SimpleNamespace(
            camera_id=CAM,
            run_id=RUN,
            config_version=CFG,
            material_id=f"wmat-{idx}",
            prev=None,
            cur=frame,
            nxt=None,
            detections=({"trackId": 1},),
            material_reason="latest",
            change_boxes=(),
            l1_terminal_reason=None,
            source_path="/recordings/source.mp4",
        )
        observe_window_materials(
            pool, pkg=pkg, window_key=(CAM, RUN, CFG, idx + 1), camera=CAM)

    evictions = pool.snapshot()["recent_evictions"]
    assert len(evictions) == 1
    assert evictions[0]["frame_id"] == "wf1"
    ref = evictions[0]["retrieval_ref"]
    assert ref["media_offset_s"] == 1.25
    assert ref["ref_id"] == "rec:w1"
    assert ref["url"] == "file:///recordings/w1.mp4"
    assert ref["source_path"] == "/recordings/source.mp4"


def test_frame_role_semantics_and_merge_and_bound_contract_preserved():
    """SequenceFrame.role() semantics and _merge_and_bound 3-tuple return
    contract remain unchanged."""
    base_kw = dict(
        camera_id=CAM, run_id=RUN, config_version=CFG, window_id=1,
        window_key=(CAM, RUN, CFG, 1), material_id="m", frame_id="f",
        t_capture_ms=100.0, timestamp_kind="media_relative", frame_bgr=_img(),
        width=10, height=10, source_width=10, source_height=10,
        downscaled=False, change_boxes=(), change_area=0.0,
        origin="window_material", event_id=EVT, object_id=OBJ,
    )
    assert SequenceFrame(material_reason="change_start", bound=True,
                         **base_kw).role() == ROLE_TURNING
    assert SequenceFrame(material_reason="change_start", bound=False,
                         **base_kw).role() == ROLE_MIDDLE
    assert SequenceFrame(material_reason="latest", bound=True,
                         **base_kw).role() == ROLE_MIDDLE
    assert SequenceFrame(material_reason="patrol", bound=True,
                         **base_kw).role() == ROLE_MIDDLE
    assert SequenceFrame(material_reason=None, bound=True,
                         **base_kw).role() == ROLE_MIDDLE

    carried = [
        SequenceFrame(
            camera_id=CAM, run_id=RUN, config_version=CFG, window_id=i,
            window_key=(CAM, RUN, CFG, i), material_id=f"m{i}",
            frame_id=f"c{i}", t_capture_ms=float(i * 100),
            timestamp_kind="media_relative", frame_bgr=_img(),
            width=10, height=10, source_width=10, source_height=10,
            downscaled=False, material_reason="patrol", change_boxes=(),
            change_area=0.0, origin="window_material", event_id=EVT,
            object_id=OBJ, bound=True,
        )
        for i in range(1, 5)
    ]
    merged, deduped, dropped = _merge_and_bound(
        [], carried, window_key=(CAM, RUN, CFG, 4), limit=3)
    assert len(merged) == 3
    assert deduped == 0
    assert dropped == 1
    assert [f.frame_id for f in merged][0] == "c1"
    assert [f.frame_id for f in merged][-1] == "c4"


def test_capacity_eviction_protects_sorted_sequence_ends_and_prefers_unbound_middle():
    """Position protection follows the sorted event sequence (not arrival order)
    and evicts unbound middle frames before older bound middle_sample frames."""
    one_px = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 3,
        max_total_bytes=one_bytes * 3,
        mono_ms=_FakeClock(),
    )
    # Arrive out of timestamp order: t=200, then t=100 (becomes start), then t=300
    _observe_one(pool, _frame_row("mid_first", 200.0, media_offset_s=2.0),
                 window_id=1, material_id="m1")
    _observe_one(pool, _frame_row("true_start", 100.0, media_offset_s=1.0),
                 window_id=2, material_id="m2")
    _observe_one(pool, _frame_row("cur_latest", 300.0, media_offset_s=3.0),
                 window_id=3, material_id="m3")
    # 4th frame triggers eviction: mid_first (index 1, oldest observed) is evicted,
    # while true_start (index 0 despite arriving 2nd) and new_latest remain.
    _observe_one(pool, _frame_row("new_latest", 400.0, media_offset_s=4.0),
                 window_id=4, material_id="m4")
    assert [r["frame_id"] for r in pool.retained_frames(EVT, OBJ)] == [
        "true_start", "cur_latest", "new_latest"]
    assert [e["frame_id"] for e in pool.snapshot()["recent_evictions"]] == [
        "mid_first"]

    # Unbound middle frame must be chosen before an older bound middle frame,
    # while index 0 and index -1 are never chosen even if unbound.
    pool2 = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_px * 6,
        max_total_bytes=one_bytes * 6,
        mono_ms=_FakeClock(),
    )
    for idx in range(4):
        _observe_one(pool2, _frame_row(f"u{idx}", (idx + 1) * 100.0),
                     window_id=idx + 1, material_id=f"mu{idx}")
    with pool2._lock:
        entry = pool2._entry_for(EVT, OBJ)
        entry.frames[0].bound = False   # start (protected by position)
        entry.frames[2].bound = False   # newer middle (unbound -> tier 0)
        entry.frames[3].bound = False   # latest (protected by position)
        victim_entry, victim_idx = pool2._capacity_victim_locked()
    assert victim_entry is entry
    assert victim_idx == 2, "unbound middle must be chosen before older bound middle"

