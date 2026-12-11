"""文件源取帧 / 未归属观察桌面可见 / source_playback 事件级偏移测试。

覆盖三项端点面（解法⑤「文件分析定位到 media_offset_s」与解法③
「未归属在桌面可看」）：

1. ``GET /api/ui/analyze/source_frame``：按源片路径 + 偏移取帧（cv2
   只读解码），成功回 JPEG base64；文件缺失/不可读/偏移超出时长如实
   区分 reason_kind；非法 offset 400。
2. ``GET /api/ui/observations/unattached``：未归属观察按时间升序经
   EventStore.list_unattached_observations 列出，字段齐全；未接线
   convergence_db 时如实空列表。
3. ``/api/ui/events/<id>/source_playback`` 富化：analyze 事件回
   event_media_offset_s（该事件观察里最大的非空 media_offset_s）与
   has_event_offset。

与 test_analyze_endpoints 同口径：进程内最小 _Handler 直驱
WorkbenchHandler，不经网络栈；视频用 cv2.VideoWriter 逐帧颜色递变合成，
数据库用 tmp_path 下真实 EventStore，不依赖相机/模型/本机资产。
"""

import base64
import io
import json
from types import SimpleNamespace
from urllib.parse import quote

import numpy as np
import pytest

from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchHandler, WorkbenchState

FPS = 25
WIDTH, HEIGHT = 64, 48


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


@pytest.fixture()
def wired(tmp_path):
    """真 EventStore（convergence 库）+ 真 WorkbenchState 接线。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    state.convergence_db = db
    return {"state": state, "store": store, "db": db, "tmp": tmp_path}


def _write_test_video(path, seconds=2.0):
    """逐帧颜色递变的合成 AVI（MJPG）：帧 i 的像素值随 i 递增，任意两
    帧内容不同——两次不同偏移取帧的 JPEG 字节必然不同。返回总帧数。"""
    import cv2
    total = int(FPS * seconds)
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"),
                             FPS, (WIDTH, HEIGHT))
    assert writer.isOpened(), "VideoWriter 打不开（环境缺解码支持）"
    for i in range(total):
        value = np.uint8((i * 5) % 256)
        frame = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
        frame[:] = (value, np.uint8(255 - int(value)), value)
        writer.write(frame)
    writer.release()
    return total


def _insert_run(store, run_id, camera_id, *, mode="analyze", state="completed",
                payload=None, source_ref="/movies/clip.mp4"):
    store.conn.execute(
        "INSERT INTO runs (run_id, camera_id, mode, source_ref, time_kind,"
        " state, started_at, frames, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, camera_id, mode, source_ref, "media_attested", state,
         1764633600.0, 3,
         json.dumps(payload or {}, ensure_ascii=False)))
    store.conn.commit()


def _insert_event(store, event_id, camera_id, run_id):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, run_id, 1764633600.0, 1764633700.0,
         "closed", "change", 1764633600.0, 1764633700.0))
    store.conn.commit()


def _obs(camera="cam1", run="run1", t=1764633605.0, frame=None,
         obj="person-3", offset=None):
    kwargs = {}
    if offset is not None:
        kwargs["time_kind"] = "media_attested"
        kwargs["media_offset_s"] = offset
    return Observation.build(
        camera_id=camera, run_id=run, kind="object", observed_at=t,
        frame_id=frame or "obj-%s" % t, object_ref=obj, **kwargs)


def _attach(store, event_id, obs, role="member"):
    assert store.record_observation(obs)
    assert store.attach_observation(event_id, obs.observation_id, role)


# ---- GET /api/ui/analyze/source_frame ----

class TestSourceFrameEndpoint:
    def test_two_offsets_return_ok_and_distinct_frames(self, wired):
        """offset=0.5 与 1.5 都取到帧：ok=true、JPEG 字节互不相同。"""
        video = wired["tmp"] / "clip.avi"
        _write_test_video(video)
        ref = quote(str(video), safe="")
        p1, s1 = _get(wired["state"],
                      "/api/ui/analyze/source_frame?source_ref=%s&offset_s=0.5"
                      % ref)
        p2, s2 = _get(wired["state"],
                      "/api/ui/analyze/source_frame?source_ref=%s&offset_s=1.5"
                      % ref)
        assert s1 == 200 and s2 == 200
        assert p1["ok"] is True and p2["ok"] is True
        assert p1["offset_s"] == 0.5 and p2["offset_s"] == 1.5
        assert (p1["width"], p1["height"]) == (WIDTH, HEIGHT)
        raw1 = base64.b64decode(p1["image_base64"])
        raw2 = base64.b64decode(p2["image_base64"])
        assert raw1[:2] == b"\xff\xd8" and raw2[:2] == b"\xff\xd8"
        assert raw1 != raw2

    def test_offset_beyond_duration_reports_offset_beyond_media(self, wired):
        """2 秒片上请求 offset=999：如实 offset_beyond_media，不给帧。"""
        video = wired["tmp"] / "clip.avi"
        _write_test_video(video)
        ref = quote(str(video), safe="")
        payload, status = _get(
            wired["state"],
            "/api/ui/analyze/source_frame?source_ref=%s&offset_s=999" % ref)
        assert status == 200
        assert payload["ok"] is False
        assert payload["reason_kind"] == "offset_beyond_media"
        assert "image_base64" not in payload

    def test_missing_file_reports_source_missing(self, wired):
        missing = str(wired["tmp"] / "no-such-video.mp4")
        ref = quote(missing, safe="")
        payload, status = _get(
            wired["state"],
            "/api/ui/analyze/source_frame?source_ref=%s&offset_s=0.5" % ref)
        assert status == 200
        assert payload == {"ok": False, "reason_kind": "source_missing"}

    def test_directory_source_ref_reports_source_missing(self, wired):
        """防御：source_ref 必须是普通文件——目录不当源打开。"""
        ref = quote(str(wired["tmp"]), safe="")
        payload, status = _get(
            wired["state"],
            "/api/ui/analyze/source_frame?source_ref=%s&offset_s=0.5" % ref)
        assert status == 200
        assert payload == {"ok": False, "reason_kind": "source_missing"}

    def test_invalid_offset_is_400(self, wired):
        video = wired["tmp"] / "clip.avi"
        _write_test_video(video)
        ref = quote(str(video), safe="")
        for bad in ("abc", "-1", "inf", "nan", ""):
            payload, status = _get(
                wired["state"],
                "/api/ui/analyze/source_frame?source_ref=%s&offset_s=%s"
                % (ref, bad))
            assert status == 400, bad
            assert "error" in payload, bad


# ---- GET /api/ui/observations/unattached ----

class TestUnattachedObservationsEndpoint:
    def test_returns_only_unattached_with_full_fields(self, wired):
        """一条挂事件、一条未挂：端点只回未挂那条，六字段齐全。"""
        store = wired["store"]
        _insert_event(store, "ev-1", "cam1", "run1")
        attached = _obs(t=1764633605.0, frame="obj-a", obj="person-1")
        _attach(store, "ev-1", attached)
        gone = _obs(t=1764633610.0, frame="obj-b", obj="person-2",
                    offset=12.5)
        assert store.record_observation(gone)
        payload, status = _get(wired["state"],
                               "/api/ui/observations/unattached"
                               "?camera_id=cam1")
        assert status == 200
        assert payload["count"] == 1
        rows = payload["observations"]
        assert len(rows) == 1
        row = rows[0]
        assert row["observation_id"] == gone.observation_id
        assert row["camera_id"] == "cam1"
        assert row["kind"] == "object"
        assert row["observed_at"] == 1764633610.0
        assert row["object_ref"] == "person-2"
        assert row["media_offset_s"] == 12.5
        # 已归属的不出现。
        assert all(r["observation_id"] != attached.observation_id
                   for r in rows)

    def test_time_window_filter_semantics_pass_through(self, wired):
        """from_ts/to_ts 过滤沿用 store 语义（时间闭区间，升序）。"""
        store = wired["store"]
        early = _obs(t=1764633601.0, frame="obj-e1", obj="person-a")
        late = _obs(t=1764633602.0, frame="obj-e2", obj="person-b")
        for obs in (early, late):
            assert store.record_observation(obs)
        payload, _ = _get(wired["state"],
                          "/api/ui/observations/unattached"
                          "?from_ts=1764633601.5&to_ts=1764633602.5")
        assert payload["count"] == 1
        assert payload["observations"][0]["observation_id"] == \
            late.observation_id

    def test_invalid_time_filter_is_400(self, wired):
        payload, status = _get(wired["state"],
                               "/api/ui/observations/unattached"
                               "?from_ts=not-a-number")
        assert status == 400
        assert "error" in payload

    def test_without_convergence_db_is_honest_empty(self, wired):
        """未接线 convergence_db：observations []，不伪造观察。"""
        wired["state"].convergence_db = None
        payload, status = _get(wired["state"],
                               "/api/ui/observations/unattached")
        assert status == 200
        assert payload == {"observations": [], "count": 0}


# ---- source_playback 富化（事件级偏移） ----

class TestSourcePlaybackEventOffset:
    def test_event_offset_is_max_of_attached_observations(self, wired):
        """analyze 事件两条观察（3.0 / 7.5）：event_media_offset_s == 7.5。"""
        store = wired["store"]
        _insert_run(store, "analyze:abc123", "file-abc123",
                    payload={"video_key": "abc123", "size": 123,
                             "mtime_ns": 1})
        _insert_event(store, "ev-off", "file-abc123", "analyze:abc123")
        _attach(store, "ev-off", _obs(camera="file-abc123",
                                      run="analyze:abc123",
                                      t=1764633603.0, frame="obj-o1",
                                      offset=3.0))
        _attach(store, "ev-off", _obs(camera="file-abc123",
                                      run="analyze:abc123",
                                      t=1764633607.5, frame="obj-o2",
                                      offset=7.5), role="late_archive")
        payload, status = _get(wired["state"],
                               "/api/ui/events/ev-off/source_playback")
        assert status == 200
        assert payload["event_media_offset_s"] == 7.5
        assert payload["has_event_offset"] is True
        # run 级 watermark 字段保持原样（未设置时 None，桌面据此回退）。
        assert payload["media_offset_s"] is None

    def test_event_without_offsets_reports_has_event_offset_false(self, wired):
        """观察全无媒体偏移：has_event_offset false、事件级偏移 None。"""
        store = wired["store"]
        _insert_run(store, "analyze:abc123", "file-abc123",
                    payload={"video_key": "abc123", "size": 123,
                             "mtime_ns": 1})
        _insert_event(store, "ev-nooff", "file-abc123", "analyze:abc123")
        _attach(store, "ev-nooff", _obs(camera="file-abc123",
                                        run="analyze:abc123",
                                        t=1764633603.0, frame="obj-n1"))
        payload, status = _get(wired["state"],
                               "/api/ui/events/ev-nooff/source_playback")
        assert status == 200
        assert payload["event_media_offset_s"] is None
        assert payload["has_event_offset"] is False
