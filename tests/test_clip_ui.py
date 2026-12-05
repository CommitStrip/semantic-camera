"""旧版切片播放器退场（相关录像改用分段引用）；保留后端证据接口契约。

旧 ``workbench.html`` 的 ``clip_evidence`` 播放器与 ``createElement('video')``
断言已删除；这里只验证详情能列出切片证据、证据端点按内容返回 video/mp4。
"""

from __future__ import annotations

import threading
import urllib.request

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchServer, WorkbenchState


def _seed(tmp_path, with_clip=True):
    db = tmp_path / "e.db"
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event = [d.event_id for d in decisions if d.action == "opened"][-1]
    evidence_id = None
    if with_clip:
        # 旧版切片（新版不再生成）：文件在证据目录，登记并关联到事件。
        clips = tmp_path / "evidence" / "events" / "cam1" / "clips"
        clips.mkdir(parents=True)
        content = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
        (clips / (event + ".mp4")).write_bytes(content)
        import hashlib
        digest = hashlib.sha256(content).hexdigest()
        evidence_id = "clip:" + digest[:32]
        with EventStore(db) as store:
            store.record_evidence(
                evidence_id, "cam1", "clip",
                "evidence/events/cam1/clips/%s.mp4" % (event,), digest,
                len(content), t_start=1000.0, t_end=1008.0)
            store.link_evidence(event, evidence_id, "clip")
    return db, event, evidence_id


def _serve(tmp_path, db):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_detail_lists_clip_evidence(tmp_path):
    db, event, evidence_id = _seed(tmp_path)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event)
    ids = [row["evidence_id"] for row in detail["clip_evidence"]]
    assert evidence_id in ids


def test_no_clip_yields_empty_list(tmp_path):
    db, event, _ = _seed(tmp_path, with_clip=False)
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    assert state.convergence_event_detail(event)["clip_evidence"] == []


def test_evidence_endpoint_serves_mp4_type(tmp_path):
    db, _event, evidence_id = _seed(tmp_path)
    server, thread = _serve(tmp_path, db)
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(
                base + "/api/convergence/evidence/" + evidence_id,
                timeout=5) as response:
            content_type = response.headers.get("Content-Type")
            body = response.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert content_type == "video/mp4", content_type
    assert body[4:8] == b"ftyp"

