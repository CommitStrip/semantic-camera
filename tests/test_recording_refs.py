"""录像引用：事件只登记分段与段内区间；保留删除分段时事件随之删除。"""

from __future__ import annotations

import os
import threading
import time
import urllib.error
import urllib.request

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.recorder import RetentionPolicy
from scam.recording_refs import (make_recording_hook, record_event_refs,
                                 resolve_segment_file, segment_timeline,
                                 windows_for_event)


def _seg_name(epoch):
    return time.strftime("seg_%Y%m%d-%H%M%S.mp4", time.localtime(epoch))


def _write_segment(root, camera, epoch, content=b"\x00\x00\x00\x18ftypisom"):
    day = time.strftime("%Y-%m-%d", time.localtime(epoch))
    directory = os.path.join(str(root), camera, day)
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, _seg_name(epoch))
    with open(path, "wb") as handle:
        handle.write(content + b"\x00" * 256)
    return path


def _event(store, camera, t_start, t_end):
    projector = EventProjector(store)
    decisions = projector.observe(Observation.build(
        camera_id=camera, run_id="r1", kind="motion",
        observed_at=t_start, frame_id="f-%s" % t_start))
    event_id = [d.event_id for d in decisions if d.action == "opened"][-1]
    store.close_event(event_id, t_end, "quiesce_timeout")
    return store.get_event(event_id)


BASE = time.mktime((2026, 11, 13, 10, 0, 0, 0, 0, -1))


def test_timeline_ends_at_next_segment_start(tmp_path):
    _write_segment(tmp_path, "cam1", BASE)
    _write_segment(tmp_path, "cam1", BASE + 300)
    timeline = segment_timeline(str(tmp_path / "cam1"), 600)
    assert [(start, end) for _p, start, end in timeline] == [
        (BASE, BASE + 300), (BASE + 300, BASE + 900)]


def test_event_spanning_two_segments_gets_two_refs(tmp_path):
    first = _write_segment(tmp_path, "cam1", BASE)
    second = _write_segment(tmp_path, "cam1", BASE + 300)
    with EventStore(tmp_path / "e.db") as store:
        event = _event(store, "cam1", BASE + 290, BASE + 310)
        added = record_event_refs(store, event, str(tmp_path / "cam1"),
                                  segment_seconds=600)
        refs = [dict(r) for r in store.recording_refs_of(event["event_id"])]
        # 重复登记幂等
        assert record_event_refs(store, event, str(tmp_path / "cam1"),
                                 segment_seconds=600) == []
    assert len(added) == 2
    assert [r["segment_path"] for r in refs] == [first, second]
    assert refs[0]["offset_start_s"] == pytest.approx(288.0)
    assert refs[0]["offset_end_s"] == pytest.approx(300.0)
    assert refs[1]["offset_start_s"] == pytest.approx(0.0)
    assert refs[1]["offset_end_s"] == pytest.approx(12.0)


def test_no_segment_no_ref(tmp_path):
    with EventStore(tmp_path / "e.db") as store:
        event = _event(store, "cam1", BASE, BASE + 5)
        hook = make_recording_hook(storage_root=str(tmp_path))
        result = hook({"store": store, "event": dict(event),
                       "camera_id": "cam1"})
    assert result["error"] == "segments_missing"


def test_windows_clamped_to_segment():
    timeline = [("a", 100.0, 200.0)]
    assert windows_for_event(timeline, 99.0, 150.0) == [
        ("a", 100.0, 0.0, 52.0)]
    assert windows_for_event(timeline, 300.0, 310.0) == []


def test_resolve_rejects_non_segment_paths(tmp_path):
    other = tmp_path / "2026-11-13" / "notes.mp4"
    other.parent.mkdir()
    other.write_bytes(b"x")
    assert resolve_segment_file(str(other)) == (None, "not_a_segment")
    seg = _write_segment(tmp_path, "cam1", BASE)
    assert resolve_segment_file(seg) == (os.path.abspath(seg), None)
    os.remove(seg)
    assert resolve_segment_file(seg) == (None, "missing")


def test_retention_reports_removed_paths(tmp_path):
    old = _write_segment(tmp_path, "cam1", BASE)
    os.utime(old, (time.time() - 30 * 86400, time.time() - 30 * 86400))
    policy = RetentionPolicy(str(tmp_path / "cam1"), retention_days=7,
                             min_age_s=0)
    assert policy.enforce() == 1
    assert policy.removed_paths == [os.path.abspath(old)]


class _Recorder:
    def __init__(self, root, camera_id, retention_days=7):
        self.camera_id = camera_id
        self.storage_root = os.path.join(root, camera_id)
        self.retention_days = retention_days
        self.cap_gb = None
        self.current_segment = None
        self.maintained = []

    def maintain(self, now=None):
        self.maintained.append(now)
        return False

    def start(self):
        pass

    def stop(self):
        pass


def test_maintenance_cascades_segment_deletion_to_events(tmp_path):
    from scam.win11_convergence import ConvergenceRuntime
    now = time.time()
    old_epoch = now - 30 * 86400
    segment = _write_segment(tmp_path / "rec", "cam1", old_epoch)
    os.utime(segment, (old_epoch, old_epoch))
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        old_event = _event(store, "cam1", old_epoch + 10, old_epoch + 20)
        record_event_refs(store, old_event, str(tmp_path / "rec" / "cam1"))
        recent = _event(store, "cam1", now - 60, now - 50)
    recorder = _Recorder(str(tmp_path / "rec"), "cam1")
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}], event_db=str(db),
        adapter_factory=lambda camera: None, recorders=[recorder])
    try:
        summary = runtime.run_maintenance(now=now)
        assert summary['paused'] == 'confirmation_required'
        assert runtime.confirm_cleanup(runtime.health_snapshot()['maintenance']['confirmation_token'])
        summary = runtime.run_maintenance(now=now)
        assert recorder.maintained == [now], "每轮都要跨日轮换检查"
        assert summary["segments_removed"] == 1
        assert summary["events_removed"] == 1
        assert not os.path.exists(segment)
        assert runtime.store.get_event(old_event["event_id"]) is None
        assert runtime.store.get_event(recent["event_id"]) is not None
    finally:
        runtime.store.close()


def test_maintenance_prunes_events_past_retention(tmp_path):
    from scam.win11_convergence import ConvergenceRuntime
    now = time.time()
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        old = _event(store, "cam1", now - 10 * 86400, now - 10 * 86400 + 5)
        other_camera = _event(store, "cam2", now - 10 * 86400,
                              now - 10 * 86400 + 5)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}], event_db=str(db),
        adapter_factory=lambda camera: None,
        recorders=[_Recorder(str(tmp_path / "rec"), "cam1",
                             retention_days=7)])
    try:
        result = runtime.run_maintenance(now=now)
        assert result['paused'] == 'confirmation_required'
        assert runtime.confirm_cleanup(runtime.health_snapshot()['maintenance']['confirmation_token'])
        runtime.run_maintenance(now=now)
        assert runtime.store.get_event(old["event_id"]) is None
        # 未录像的相机不按录像保留期清理。
        assert runtime.store.get_event(other_camera["event_id"]) is not None
    finally:
        runtime.store.close()


def test_maintenance_prunes_unrecorded_camera_by_event_retention(tmp_path):
    """没开录像的相机按事件保留天数清理已闭合事件；开放事件不动。"""
    from scam.win11_convergence import ConvergenceRuntime
    now = time.time()
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        old = _event(store, "cam2", now - 10 * 86400, now - 10 * 86400 + 5)
        recent = _event(store, "cam2", now - 86400, now - 86400 + 5)
        kept_elsewhere = _event(store, "cam3", now - 10 * 86400,
                                now - 10 * 86400 + 5)
    runtime = ConvergenceRuntime(
        [{"id": "cam2", "source": "synthetic"},
         {"id": "cam3", "source": "synthetic"}], event_db=str(db),
        adapter_factory=lambda camera: None,
        event_retention={"cam2": 7, "cam3": 0})
    try:
        summary = runtime.run_maintenance(now=now)
        assert summary['paused'] == 'confirmation_required'
        assert runtime.confirm_cleanup(runtime.health_snapshot()['maintenance']['confirmation_token'])
        summary = runtime.run_maintenance(now=now)
        assert summary["events_removed"] == 1
        assert runtime.store.get_event(old["event_id"]) is None
        assert runtime.store.get_event(recent["event_id"]) is not None
        # 0 = 不按天数清理
        assert runtime.store.get_event(kept_elsewhere["event_id"]) is not None
    finally:
        runtime.store.close()


def test_recorded_camera_ignores_event_retention(tmp_path):
    """开了录像的相机只按录像保留口径清理，事件保留天数不再重复生效。"""
    from scam.win11_convergence import ConvergenceRuntime
    now = time.time()
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store, "cam1", now - 3 * 86400, now - 3 * 86400 + 5)
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}], event_db=str(db),
        adapter_factory=lambda camera: None,
        recorders=[_Recorder(str(tmp_path / "rec"), "cam1",
                             retention_days=7)],
        event_retention={"cam1": 1})
    try:
        assert runtime.event_retention == {}
        runtime.run_maintenance(now=now)
        assert runtime.store.get_event(event["event_id"]) is not None
    finally:
        runtime.store.close()


def test_event_retention_resolution_order():
    from scam.win11_convergence import (DEFAULT_EVENT_RETENTION_DAYS,
                                        _event_retention)
    cameras = [{"id": "a", "event_retention_days": 3}, {"id": "b"}]
    assert _event_retention({}, cameras) == {
        "a": 3.0, "b": float(DEFAULT_EVENT_RETENTION_DAYS)}
    assert _event_retention({"recording": {"retention_days": 14}},
                            cameras)["b"] == 14.0
    assert _event_retention({"events": {"retention_days": 0},
                             "recording": {"retention_days": 14}},
                            cameras)["b"] == 14.0


@pytest.mark.parametrize("venue, message", [
    ({"events": {"retention_days": -1}}, "events.retention_days"),
    ({"events": {"retention_days": True}}, "events.retention_days"),
    ({"events": "30"}, "events 必须为对象"),
    ({"cameras_extra": {"event_retention_days": "7"}},
     "event_retention_days"),
])
def test_event_retention_config_validated(venue, message):
    from scam.config import validate_venue
    camera = {"id": "cam1", "source": "rtsp://example/stream"}
    camera.update(venue.pop("cameras_extra", {}))
    errors = validate_venue(dict(venue, cameras=[camera]))
    assert any(message in error for error in errors), errors


def test_event_retention_config_accepts_valid_values():
    from scam.config import validate_venue
    errors = validate_venue({
        "events": {"retention_days": 30},
        "cameras": [{"id": "cam1", "source": "rtsp://example/stream",
                     "event_retention_days": 0}]})
    assert not [e for e in errors if "retention" in e], errors


def _serve(tmp_path, db):
    from scam.server import WorkbenchServer, WorkbenchState
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://127.0.0.1:%d" % (server.server_address[1],)


def test_endpoint_serves_segment_with_range(tmp_path):
    content = b"\x00\x00\x00\x18ftypisom" + bytes(range(256)) * 4
    segment = _write_segment(tmp_path / "rec", "cam1", BASE, content)
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store, "cam1", BASE + 1, BASE + 3)
        ref_id = record_event_refs(store, event,
                                   str(tmp_path / "rec" / "cam1"))[0]
    from scam.server import WorkbenchState
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    detail = state.convergence_event_detail(event["event_id"])
    assert detail["recordings"][0]["url"].endswith("#t=0.0,5.0")
    server, base = _serve(tmp_path, db)
    try:
        with urllib.request.urlopen(
                base + "/api/convergence/recording/" + ref_id,
                timeout=5) as response:
            assert response.status == 200
            assert response.headers["Content-Type"] == "video/mp4"
            assert response.headers["Accept-Ranges"] == "bytes"
            assert response.read() == open(segment, "rb").read()
        request = urllib.request.Request(
            base + "/api/convergence/recording/" + ref_id,
            headers={"Range": "bytes=4-11"})
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 206
            assert response.headers["Content-Range"].startswith("bytes 4-11/")
            assert response.read() == content[4:12]
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(base + "/api/convergence/recording/nope",
                                   timeout=5)
        assert excinfo.value.code == 404
        os.remove(segment)
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                base + "/api/convergence/recording/" + ref_id, timeout=5)
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    with EventStore(db) as store:
        assert store.get_recording_ref(ref_id)["state"] == "missing"


def test_events_list_exposes_recording_ref(tmp_path):
    _write_segment(tmp_path / "rec", "cam1", BASE)
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        event = _event(store, "cam1", BASE + 1, BASE + 3)
        ref_id = record_event_refs(store, event,
                                   str(tmp_path / "rec" / "cam1"))[0]
    from scam.server import WorkbenchState
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    rows = state.convergence_events()["events"]
    assert rows[0]["recording_ref_id"] == ref_id
