"""证据帧测试：真实 JPEG 落盘、哈希、登记与失败降级。"""

from __future__ import annotations

import os

import numpy as np

from scam.convergence_evidence import save_event_frame
from scam.event_store import EventStore


def test_saves_frame_with_hash_and_relative_path(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db):
        pass
    frame = np.zeros((48, 64, 3), dtype=np.uint8)
    frame[:, :32] = 255
    evidence_id, error = save_event_frame(
        str(db), "cam1", "event-1", frame, observed_at=1000.0)
    assert error is None
    assert evidence_id.startswith("frame:")
    with EventStore(db) as store:
        row = store.conn.execute(
            "SELECT * FROM evidence WHERE evidence_id=?",
            (evidence_id,)).fetchone()
    assert row["kind"] == "frame"
    assert row["camera_id"] == "cam1"
    assert not os.path.isabs(row["path"])
    sha = row["sha256"]
    assert row["path"] == "evidence/blobs/%s/%s.jpg" % (sha[:2], sha)
    full = tmp_path / row["path"]
    assert full.is_file()
    import hashlib
    assert hashlib.sha256(full.read_bytes()).hexdigest() == row["sha256"]
    assert row["size_bytes"] == full.stat().st_size


def test_missing_frame_degrades_without_raising(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db):
        pass
    evidence_id, error = save_event_frame(
        str(db), "cam1", "event-1", None, observed_at=1000.0)
    assert evidence_id is None
    assert error == "frame_missing"


def test_unwritable_root_degrades_without_raising(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db):
        pass
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    evidence_id, error = save_event_frame(
        str(db), "cam1", "event-1",
        np.zeros((8, 8, 3), dtype=np.uint8), observed_at=1000.0,
        root=str(blocker / "events"))
    assert evidence_id is None
    assert error is not None


def _event(store, camera="cam1"):
    from scam.event_projector import EventProjector
    from scam.observation import Observation
    decisions = EventProjector(store).observe(Observation.build(
        camera_id=camera, run_id="r1", kind="motion",
        observed_at=1000.0, frame_id="f1"))
    return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_same_content_stored_once_and_linked_to_each_event(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        first = _event(store, "cam1")
        second = _event(store, "cam2")
    frame = np.full((32, 32, 3), 77, dtype=np.uint8)
    id1, err1 = save_event_frame(str(db), "cam1", first, frame,
                                 observed_at=1000.0)
    id2, err2 = save_event_frame(str(db), "cam2", second, frame,
                                 observed_at=1000.0)
    assert err1 is None and err2 is None
    assert id1 == id2, "同一内容只登记一份证据"
    blobs = list((tmp_path / "evidence" / "blobs").rglob("*.jpg"))
    assert len(blobs) == 1
    with EventStore(db) as store:
        assert [r["role"] for r in store.evidence_of(first)] == ["best_frame"]
        assert [r["role"] for r in store.evidence_of(second)] == [
            "best_frame"]
        assert store.frame_evidence_for_event(second)["evidence_id"] == id1


def test_save_reuses_callers_connection(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store)
        evidence_id, error = save_event_frame(
            str(db), "cam1", event, np.zeros((8, 8, 3), np.uint8),
            observed_at=1000.0, store=store)
        assert error is None
        assert store.evidence_of(event)[0]["evidence_id"] == evidence_id


def test_runtime_save_evidence_merges_payload(tmp_path):
    """事件帧登记只补 best_frame_evidence_id，不覆盖 payload 里已有的键。"""
    import json

    from scam.win11_convergence import ConvergenceRuntime
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store)
        store.conn.execute("UPDATE events SET payload=? WHERE event_id=?",
                           (json.dumps({"label": "门口"}), event))
        store.conn.commit()
    runtime = ConvergenceRuntime([{"id": "cam1", "source": "x"}],
                                 event_db=str(db),
                                 adapter_factory=lambda camera: None)
    try:
        # 构造运行时会收口遗留开放事件；登记证据与事件状态无关。
        evidence_id = runtime._save_evidence(
            "cam1", event, np.full((16, 16, 3), 9, np.uint8), 1000.0)
        assert evidence_id
        row = runtime.store.get_event(event)
        payload = json.loads(row["payload"])
        assert payload == {"label": "门口",
                           "best_frame_evidence_id": evidence_id}
        assert [r["evidence_id"] for r in runtime.store.evidence_of(
            event, role="best_frame")] == [evidence_id]
    finally:
        runtime.store.close()
