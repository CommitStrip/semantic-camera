"""内容哈希证据：一份内容只存一份；两个库任一仍引用时绝不删文件。"""

from __future__ import annotations

import hashlib
import os

import numpy as np
import pytest

from scam.blob_store import blob_relpath, is_blob_path, put_blob, read_verified
from scam.convergence_evidence import save_event_frame
from scam.db import connect, init_schema, open_tracked_object
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.evidence import EvidenceStore
from scam.evidence_gc import event_db_referenced, remove_unreferenced
from scam.observation import Observation


def test_put_blob_dedups_and_names_by_hash(tmp_path):
    content = b"\xff\xd8hello"
    digest, relative, created = put_blob(str(tmp_path), content)
    assert digest == hashlib.sha256(content).hexdigest()
    assert relative == "blobs/%s/%s.jpg" % (digest[:2], digest)
    assert created is True
    again = put_blob(str(tmp_path), content)
    assert again == (digest, relative, False)
    assert read_verified(str(tmp_path / relative), digest) == ("ok", content)
    assert is_blob_path(relative)
    assert is_blob_path("evidence/" + relative)
    assert not is_blob_path("events/cam1/event-1.jpg")


def test_put_blob_rewrites_truncated_file(tmp_path):
    content = b"0123456789"
    digest, relative, _ = put_blob(str(tmp_path), content)
    (tmp_path / relative).write_bytes(b"0123")
    _, _, created = put_blob(str(tmp_path), content)
    assert created is True
    assert (tmp_path / relative).read_bytes() == content


def test_blob_relpath_rejects_non_hash():
    with pytest.raises(ValueError):
        blob_relpath("../../etc")


def _event(store, camera="cam1"):
    decisions = EventProjector(store).observe(Observation.build(
        camera_id=camera, run_id="r1", kind="motion",
        observed_at=1000.0, frame_id="f1"))
    return [d.event_id for d in decisions if d.action == "opened"][-1]


def _legacy(tmp_path):
    conn = connect(str(tmp_path / "scam.db"))
    init_schema(conn)
    open_tracked_object(conn, object_id="o1", camera="cam1", t_start=1.0,
                        cls="person")
    return conn, EvidenceStore(str(tmp_path / "evidence"))


def test_legacy_best_frame_shares_blob_with_event_db(tmp_path):
    frame = np.full((20, 30, 3), 90, np.uint8)
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store)
        _id, error = save_event_frame(str(db), "cam1", event, frame,
                                      observed_at=1000.0, store=store)
        assert error is None
    conn, legacy = _legacy(tmp_path)
    relative = legacy.save_best_frame(
        conn, object_id="o1", camera="cam1", frame_bgr=frame, t_source=2.0,
        conf=0.5, bbox=[0.1, 0.1, 0.2, 0.2])
    assert is_blob_path(relative)
    assert len(list((tmp_path / "evidence").rglob("*.jpg"))) == 1
    assert event_db_referenced(str(tmp_path / "evidence"), relative)
    # 旧库换了更好的帧：旧哈希文件仍被事件库引用，不得删除。
    legacy.save_best_frame(
        conn, object_id="o1", camera="cam1",
        frame_bgr=np.full((20, 30, 3), 10, np.uint8), t_source=3.0,
        conf=0.9, bbox=[0.1, 0.1, 0.2, 0.2])
    assert os.path.isfile(legacy.resolve(relative))
    conn.close()


def test_event_side_gc_keeps_file_referenced_by_legacy_db(tmp_path):
    frame = np.full((20, 30, 3), 55, np.uint8)
    conn, legacy = _legacy(tmp_path)
    relative = legacy.save_best_frame(
        conn, object_id="o1", camera="cam1", frame_bgr=frame, t_source=2.0,
        conf=0.5, bbox=[0.1, 0.1, 0.2, 0.2])
    conn.close()
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store)
        save_event_frame(str(db), "cam1", event, frame, observed_at=1000.0,
                         store=store)
        outcome = store.delete_events([event])
        assert outcome["orphan_evidence"] == ["evidence/" + relative]
        result = remove_unreferenced(store, outcome["orphan_evidence"])
    assert result["deleted"] == []
    assert result["kept"] == ["evidence/" + relative]
    assert os.path.isfile(legacy.resolve(relative))


def test_event_side_gc_deletes_when_nobody_references(tmp_path):
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store)
        save_event_frame(str(db), "cam1", event,
                         np.full((8, 8, 3), 3, np.uint8), observed_at=1.0,
                         store=store)
        outcome = store.delete_events([event])
        result = remove_unreferenced(store, outcome["orphan_evidence"])
    assert len(result["deleted"]) == 1
    assert list((tmp_path / "evidence").rglob("*.jpg")) == []


def test_gc_never_touches_paths_outside_evidence_root(tmp_path):
    outside = tmp_path / "keep.jpg"
    outside.write_bytes(b"x")
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        result = remove_unreferenced(store, ["keep.jpg", "../keep.jpg"])
    assert outside.is_file()
    assert result["deleted"] == []
