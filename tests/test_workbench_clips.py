"""工作台播放旧版片段：已关联的旧切片照旧可看（新版不再生成切片）。"""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path):
    """建一个含事件与片段证据的库，并真正落一个 mp4 文件。"""
    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        clips_dir = tmp_path / "evidence" / "events" / "cam1" / "clips"
        clips_dir.mkdir(parents=True)
        clip = clips_dir / (event_id + ".mp4")
        payload = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
        clip.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        relative = clip.relative_to(tmp_path).as_posix()
        evidence_id = "clip:%s" % (digest[:32],)
        store.record_evidence(
            evidence_id, "cam1", "clip", relative, digest, len(payload),
            t_start=1000.0, t_end=1001.0)
        # 旧版切片：v11 迁移时按文件名补链（这里直接登记关联）。
        store.link_evidence(event_id, evidence_id, "clip")
    return db, event_id, evidence_id


def _serve(tmp_path, db):
    from scam.server import WorkbenchServer, WorkbenchState
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://%s:%d" % server.server_address[:2]


def _get(url):
    with urllib.request.urlopen(url, timeout=15) as response:
        return response.status, response.headers.get("Content-Type"), \
            response.read()


def test_events_expose_clip_asset_id(tmp_path):
    db, event_id, evidence_id = _seed(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        status, _ctype, body = _get(base + "/api/convergence/events")
        payload = json.loads(body)
        rows = {row["event_id"]: row for row in payload["events"]}
        assert event_id in rows
        assert rows[event_id]["clip_asset_id"] == evidence_id
    finally:
        server.shutdown()
        server.server_close()


def test_recording_endpoint_serves_convergence_clip(tmp_path):
    db, _event_id, evidence_id = _seed(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        import urllib.parse
        status, ctype, body = _get(
            base + "/api/recordings/" + urllib.parse.quote(evidence_id, safe=""))
        assert status == 200
        assert "video" in (ctype or "")
        assert body[4:8] == b"ftyp"          # 真的是 mp4 容器
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_clip_is_not_found(tmp_path):
    db, _event_id, _evidence_id = _seed(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        import urllib.parse
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _get(base + "/api/recordings/"
                 + urllib.parse.quote("clip:does-not-exist", safe=""))
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_event_without_clip_has_no_asset_id(tmp_path):
    """没有片段的普通事件不应伪造片段 id。"""
    db = tmp_path / "plain.db"
    with EventStore(str(db)) as store:
        EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
    server, base = _serve(tmp_path, db)
    try:
        _status, _ctype, body = _get(base + "/api/convergence/events")
        rows = json.loads(body)["events"]
        assert rows
        assert all(row.get("clip_asset_id") is None for row in rows)
    finally:
        server.shutdown()
        server.server_close()
