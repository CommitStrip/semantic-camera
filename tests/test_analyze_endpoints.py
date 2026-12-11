"""覆盖查询 / 事件跳回原片 / 分析运行并排与显式重跑端点测试。

与 test_ui_contract 同口径：进程内最小 _Handler 直驱 WorkbenchHandler，
不经网络栈。数据库用 tmp_path 下真实 EventStore（真实建表与查询）。
"""

import io
import json
from types import SimpleNamespace

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchHandler, WorkbenchState


class _Handler(WorkbenchHandler):
    """绕过网络栈的最小 Handler 驱动（与既有测试同口径）。"""

    def __init__(self, method, path, obj=None, state=None, headers=None):
        self.command = method
        self.path = path
        payload = json.dumps(obj).encode() if obj is not None else b""
        self.headers = {"Content-Length": str(len(payload))}
        self.headers.update(headers or {})
        self.rfile = io.BytesIO(payload)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
        return SimpleNamespace(state=self._state)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def body_json(self):
        raw = self.wfile.getvalue()
        start = raw.find(b"{")
        return json.loads(raw[start:]) if start >= 0 else {}


def _get(state, path):
    handler = _Handler("GET", path, None, state)
    handler.do_GET()
    return handler.body_json(), handler.status


def _post(state, path, obj):
    handler = _Handler("POST", path, obj, state)
    handler.do_POST()
    return handler.body_json(), handler.status


@pytest.fixture()
def wired(tmp_path):
    """真 EventStore（convergence 库）+ 真WorkbenchState 接线。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    state.convergence_db = db
    return {"state": state, "store": store, "db": db, "tmp": tmp_path}


def _insert_run(store, run_id, camera_id, *, mode="analyze", state="completed",
                payload=None, source_ref="/movies/clip.mp4",
                watermark=None):
    import json as _json
    store.conn.execute(
        "INSERT INTO runs (run_id, camera_id, mode, source_ref, time_kind,"
        " state, started_at, frames, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, camera_id, mode, source_ref, "media_attested", state,
         1764633600.0, 3,
         _json.dumps(payload or {}, ensure_ascii=False)))
    store.conn.commit()


def _insert_event(store, event_id, camera_id, run_id, *, with_ref=False):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, run_id, 1764633600.0, 1764633700.0,
         "closed", "change", 1764633600.0, 1764633700.0))
    if with_ref:
        store.conn.execute(
            "INSERT INTO recording_refs (ref_id, event_id, camera_id,"
            " segment_path, segment_start, offset_start_s, offset_end_s,"
            " t_start, t_end, created_at)"
            " VALUES ('ref-1', ?, ?, '/rec/seg1.mp4', 1764633600.0,"
            " 5.0, 65.0, 1764633605.0, 1764633665.0, 1764633700.0)",
            (event_id, camera_id))
    store.conn.commit()


def test_coverage_at_returns_layers_for_that_second(wired):
    """「某一秒在哪一层」第一版：该秒有 observe_change 层时如实返回。"""
    state = wired["state"]
    state.runtime = type(
        "R", (), {"coverage_at":
                  staticmethod(lambda cam, ts: [
                      {"kind": "observe_change", "start": 12.0,
                       "end": 13.0}])})()
    payload, status = _get(state, "/api/ui/coverage/at"
                                 "?camera_id=cam-1&ts=12.4")
    assert status == 200
    assert payload["camera_id"] == "cam-1"
    assert payload["layers"] == [{"kind": "observe_change",
                                  "start": 12.0, "end": 13.0}]


def test_coverage_at_without_runtime_is_honest_empty(wired):
    state = wired["state"]
    state.runtime = None
    payload, status = _get(state, "/api/ui/coverage/at?camera_id=cam-1&ts=1")
    assert status == 200
    assert payload["layers"] == []
    assert payload["reason"] == "runtime_unavailable"


def test_source_playback_analyze_missing_reports_source_missing(wired):
    """文件分析事件 + 原片已删：如实 source_missing，不给黑播放器假象。"""
    import os
    missing = str(wired["tmp"] / "no-such-video.mp4")
    store = wired["store"]
    _insert_run(store, "analyze:abc123", "file-abc123",
                payload={"video_key": "abc123", "size": 123,
                         "mtime_ns": 1}, source_ref=missing)
    _insert_event(store, "ev-1", "file-abc123", "analyze:abc123")
    payload, status = _get(
        wired["state"],
        "/api/ui/events/ev-1/source_playback")
    assert status == 200
    assert payload["playback_available"] is False
    assert payload["reason_kind"] == "source_missing"
    assert payload["media_offset_s"] is None


def test_source_playback_realtime_recorded_lists_intervals(wired):
    """实时事件带录像段：recorded + 区间列表（跳回对应时段的定位信息）。"""
    store = wired["store"]
    _insert_run(store, "live-run-1", "cam-1", mode="live",
                source_ref=None)
    _insert_event(store, "ev-rt", "cam-1", "live-run-1", with_ref=True)
    payload, status = _get(wired["state"],
                           "/api/ui/events/ev-rt/source_playback")
    assert status == 200
    assert payload["playback_available"] is True
    assert payload["reason_kind"] == "recorded"
    assert payload["recording_intervals"] and (
        payload["recording_intervals"][0]["offset_start_s"] == 5.0)


def test_analyze_runs_lists_runs_for_side_by_side(wired):
    """运行并排：同一 video_key 两个运行都列出（第几次/什么配置可见）。"""
    store = wired["store"]
    _insert_run(store, "analyze:vk1", "file-vk1",
                payload={"video_key": "vk1", "run_index": 1,
                         "config_fingerprint": "default"})
    _insert_run(store, "analyze:vk1:r2", "file-vk1",
                payload={"video_key": "vk1", "run_index": 2,
                         "config_fingerprint": "cfg-changed"})
    payload, status = _get(wired["state"],
                           "/api/ui/analyze/runs?camera_id=file-vk1")
    assert status == 200
    assert len(payload["runs"]) == 2
    indexes = sorted(run["run_index"] for run in payload["runs"])
    assert indexes == [1, 2]
    fingerprints = {run["config_fingerprint"] for run in payload["runs"]}
    assert "default" in fingerprints and "cfg-changed" in fingerprints


def test_reanalyze_without_path_is_rejected(wired):
    payload, status = _post(wired["state"],
                            "/api/ui/analyze/reanalyze", {})
    assert status == 400


def test_reanalyze_missing_source_reports_source_unavailable(wired):
    missing = str(wired["tmp"] / "gone.mp4")
    payload, status = _post(wired["state"],
                            "/api/ui/analyze/reanalyze",
                            {"path": missing, "camera_id": "file-x"})
    assert status == 200
    assert payload["state"] == "source_unavailable"
    assert payload["source_state"] == "missing"
