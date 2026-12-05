"""Real worker, pipeline and cache; deterministic model and L2 fixtures."""
import json

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.experience import build_entry
from scam.observation import Observation
from scam.p3_pipeline import EnhancementPipeline, L4Result
from scam.p4_habituation import (HabituationCache, layer_pattern_key,
                                 motion_grid_signature, pattern_key,
                                 scene_baseline_hash)
from scam.understanding_worker import UnderstandingWorker
from test_slow_path_layers import CountingProvider, _run, _seed
import numpy as np


@pytest.mark.parametrize("with_objects,mutation", [
    (True, "none"), (False, "none"), (True, "frame"),
    (True, "model"), (True, "prompt"), (True, "l2")])
def test_confirmed_material_reuse_and_invalid_material_miss(tmp_path, with_objects,
                                                              mutation):
    db = tmp_path / "e.db"
    first = _seed(db, with_objects=with_objects)
    cache = HabituationCache(event_db=db)
    frame = np.zeros((360, 640, 3), np.uint8)
    l2_calls = []
    l4_calls = []
    l2_material = []

    def worker(provider, *, model_ref="m", prompt=None):
        instance = UnderstandingWorker(str(db), provider, model_ref=model_ref,
                                       **({"prompt": prompt} if prompt else {}))
        instance.habituation = cache
        instance.enhancement = EnhancementPipeline(
            l2_runner=lambda ctx: l2_calls.append(1) or list(l2_material),
            l4_fuser=lambda ctx, rel: l4_calls.append(ctx["l3_text"]) or
                L4Result(text="final: " + ctx["l3_text"]))
        return instance

    original_provider = CountingProvider("original")
    _run(worker(original_provider), first, frame)
    with EventStore(db) as store:
        source = dict(store.description_versions(first)[0])
    source_payload = json.loads(source["payload"])
    fingerprint = source_payload["l3_material_fingerprint"]
    assert fingerprint
    facts = ()
    base = pattern_key(camera_id="cam1", baseline_hash=scene_baseline_hash(frame),
                       grid_signature=motion_grid_signature([]), classes=facts,
                       model_ref="m")
    entry = build_entry(text="human confirmed", object_facts=facts, model_ref="m")
    entry.update(source_event_id=first, camera_id="cam1")
    assert cache.put(layer_pattern_key(base, fingerprint), entry["text"],
                     confirmed=True, extra=entry)
    cache = HabituationCache(event_db=db)  # persisted record, not a memory-only hit
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r2", kind="motion",
            observed_at=2000.0, frame_id="f2"))
        second = [d.event_id for d in decisions if d.action == "opened"][-1]
        if with_objects:
            for oid, ref, box in (("o-p2", "p2", [.1,.1,.2,.3]),
                                  ("o-c2", "c2", [.45,.45,.2,.2])):
                store.conn.execute("insert into observations (observation_id, camera_id,"
                    " run_id, frame_id, observed_at, time_kind, kind, object_ref,"
                    " sub, payload, evidence_refs, received_at) values"
                    " (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid,"cam1","r2","f2",2000.,"host_receive","object",ref,0,
                     json.dumps({"bbox":box,"cls":"person"}),"[]",2000.))
                store.conn.execute("insert into event_observations"
                    " (event_id, observation_id, role, attached_at) values (?,?,?,?)",
                    (second,oid,"member",2000.))
            store.conn.commit()
    provider = CountingProvider("new output")
    next_frame = frame.copy()
    if mutation == "frame":
        next_frame[0, 0, 0] = 1
    if mutation == "l2":
        l2_material.append(("p", "hold", "c"))
    _run(worker(provider, model_ref="m2" if mutation == "model" else "m",
                prompt="changed prompt" if mutation == "prompt" else None),
         second, next_frame)
    with EventStore(db) as store:
        versions = [dict(v) for v in store.description_versions(second)]
    assert len(provider.calls) == (0 if mutation == "none" else 1)
    assert len(l4_calls) == 2
    assert len(l2_calls) == (2 if with_objects else 0)
    payload = json.loads(versions[0]["payload"])
    assert versions[0]["source"] == ("pattern" if mutation == "none" else "vlm")
    assert payload["layers"]["l3_calls"] == (0 if mutation == "none" else 1)
    assert payload["layers"]["l2"]["status"] == (
        "ok" if mutation == "l2" else "empty" if with_objects else "skipped_no_boxes")
    if mutation == "none":
        assert payload["l3_reuse"]["source_event_id"] == first
    else:
        assert payload["l3_reuse"] is None
    assert versions[-1]["source"] == ("pattern" if mutation == "none" else "vlm")
