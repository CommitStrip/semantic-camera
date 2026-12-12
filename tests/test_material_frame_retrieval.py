"""材料池容量淘汰帧的可取回核对端点测试（解法④「被选帧丢掉后还能取回」）。

覆盖三面：

1. ``EventStore.list_capacity_evictions``：内存账视图缺席时如实返回
   空列表（淘汰账在 EventMaterialPool 进程内存，无 SQLite 持久化——
   不伪造持久化）；真实池对象（超预算真实触发容量淘汰）传入后按
   at_mono_ms 降序返回淘汰行，event_id/camera_id 过滤与 limit 收窄
   生效；pool_total_cap 与 event_frame_cap 两类原因都可见。
2. ``GET /api/ui/materials/retrieval``：有录像段且文件在盘 →
   retrievable=true 且定位字段齐（segment path+offset+时间戳，含时间窗
   内的 offset 建议）；analyze 运行源片不在盘 → source_missing；录像段
   不在盘 → segment_missing；两路都不在 → segment_and_source_missing；
   无任何定位 → no_retrieval_location。全部只做 isfile 探测，不解码。
3. 诚实缺口：拿不到池对象 → gaps=[ledger_unavailable]（原因写明
   ledger_not_persisted）；未接 convergence_db → store_unavailable；
   池计数多于内存账可见行 → ledger_window_truncated。

与 test_analyze_endpoints 同口径：进程内最小 _Handler 直驱
WorkbenchHandler，不经网络栈；数据库用 tmp_path 下真实 EventStore；
池用真实 EventMaterialPool 小预算触发淘汰 + duck-typed 假池控制行形态，
不依赖相机/模型/真实视频文件（isfile 探测只要求文件存在，不要求可解码）。
"""

import io
import json
from types import SimpleNamespace

import numpy as np
import pytest

from scam.event_materials import (
    EVICT_REASON_EVENT_FRAME_CAP,
    EVICT_REASON_POOL_TOTAL_CAP,
    EventMaterialPool,
)
from scam.event_store import EventStore
from scam.server import (
    WorkbenchHandler,
    WorkbenchState,
    _materials_retrieval_payload,
)

CAM = "cam1"
RUN = "run1"
CFG = 1
OBJ = "cam1:run1:track:1"
EVT = "cam1:run1:event:1"

CAMX = "cam-x"
EVT_REC = "evt-rec"
EVT_SRC = "evt-src"
EVT_BOTH = "evt-both"
EVT_NONE = "evt-none"
GONE_SEGMENT = "/nonexistent/seg-missing.mp4"
GONE_SOURCE = "/nonexistent/clip.mp4"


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


# ---- 池侧工具（与 test_event_materials_capacity 同款最小形态） ----------


class _FakeClock:
    def __init__(self, start=1000.0, step=100.0):
        self._now = float(start)
        self._step = float(step)

    def __call__(self):
        cur = self._now
        self._now += self._step
        return cur


class _UniqueBindingSource:
    """最小只读绑定来源：唯一对象 → 唯一事件（真实触发容量淘汰用）。"""

    def resolve_material_binding(self, *, camera_id, run_id, config_version,
                                 object_ids=(), frames=(),
                                 frame_time_kind=None):
        ids = tuple(object_ids or ())
        if not ids:
            return {"status": "not_aggregatable",
                    "reason": "object_ids_missing",
                    "binding": None, "frames": ()}
        object_id = ids[0]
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
                "event_id": EVT,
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


def _frame_row(fid, t_ms, *, media_offset_s=None, ref_id=None):
    row = {
        "frame_id": fid,
        "frame_bgr": _img(),
        "t_capture_ms": float(t_ms),
        "timestamp_kind": "media_relative",
        "material_reason": "patrol",
    }
    if media_offset_s is not None:
        row["media_offset_s"] = media_offset_s
    if ref_id is not None:
        row["ref_id"] = ref_id
    return row


def _observe_one(pool, row, *, window_id, material_id):
    return pool.observe(
        camera_id=CAM,
        run_id=RUN,
        config_version=CFG,
        window_key=(CAM, RUN, CFG, window_id),
        window_id=window_id,
        material_id=material_id,
        frames=[row],
        object_ids=(OBJ,),
        frame_time_kind="media_relative",
        material_reason="patrol",
    )


def _pool_with_pool_total_cap_evictions():
    """5 帧顺序入池、3 帧总预算 → 真实淘汰 2 个中间帧（pool_total_cap）。"""
    one_pixels = 10 * 10
    one_bytes = 10 * 10 * 3
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=6,
        max_total_pixels=one_pixels * 3,
        max_total_bytes=one_bytes * 3,
        mono_ms=_FakeClock(),
    )
    # 帧钟取 1000–1040 秒（t_capture_ms），与端点测试里的录像段时间窗
    # [1000, 1060] 对齐，可核 offset 建议值。
    seq = [
        _frame_row("f0", 1000000, media_offset_s=1.0, ref_id="rec:seg0"),
        _frame_row("f1", 1010000, media_offset_s=2.0, ref_id="rec:seg1"),
        _frame_row("f2", 1020000, media_offset_s=3.0, ref_id="rec:seg2"),
        _frame_row("f3", 1030000, media_offset_s=4.0, ref_id="rec:seg3"),
        _frame_row("f4", 1040000, media_offset_s=5.0, ref_id="rec:seg4"),
    ]
    for idx, row in enumerate(seq):
        rec = _observe_one(pool, row, window_id=idx + 1,
                           material_id="mat-%d" % idx)
        assert rec["status"] == "aggregated_allowed"
        assert rec["refused"] == 0
    return pool


def _pool_with_event_frame_cap_eviction():
    """4 帧顺序入池、每事件 3 帧上限 → 真实淘汰 1 帧（event_frame_cap）。"""
    pool = EventMaterialPool(
        binding_source=_UniqueBindingSource(),
        max_frames_per_event=3,
        max_total_pixels=10 * 10 * 100,
        max_total_bytes=10 * 10 * 3 * 100,
        mono_ms=_FakeClock(),
    )
    for idx in range(4):
        row = _frame_row("g%d" % idx, 100 + idx * 10)
        rec = _observe_one(pool, row, window_id=idx + 1,
                           material_id="gmat-%d" % idx)
        assert rec["status"] == "aggregated_allowed"
    return pool


class _FakePool:
    """duck-typed 池替身：只提供 snapshot()，行形态手工控制。

    （真实淘汰账存储形态 = snapshot() 的 events[].evictions + 
    recent_evictions + counts，按实际形态构造，不另造接口。）
    """

    def __init__(self, snapshot):
        self._snapshot = snapshot

    def snapshot(self):
        return self._snapshot


def _fake_eviction_row(event_id, frame_id, *, segment_path=None,
                       source_path=None, media_offset_s=None,
                       reason=EVICT_REASON_POOL_TOTAL_CAP,
                       at_mono_ms=5000.0, camera_id=CAMX):
    ref = {"frame_id": frame_id, "event_id": event_id,
           "camera_id": camera_id}
    if media_offset_s is not None:
        ref["media_offset_s"] = media_offset_s
    if segment_path is not None:
        ref["segment_path"] = segment_path
    if source_path is not None:
        ref["source_path"] = source_path
    return {
        "loss_kind": "capacity_eviction",
        "reason": reason,
        "event_id": event_id,
        "camera_id": camera_id,
        "frame_id": frame_id,
        "t_capture_ms": 1010000.0,
        "timestamp_kind": "media_relative",
        "role": "middle_sample",
        "positional_role": "middle",
        "at_mono_ms": at_mono_ms,
        "media_offset_s": media_offset_s,
        "retrieval_ref": ref,
    }


def _fake_pool(rows, *, frames_evicted=None):
    visible = list(rows)
    counts = {"frames_evicted": len(visible)}
    if frames_evicted is not None:
        counts["frames_evicted"] = int(frames_evicted)
    return _FakePool({
        "events": [{"evictions": list(visible)}],
        "recent_evictions": list(visible),
        "counts": counts,
    })


# ---- DB 插桩（与 test_analyze_endpoints 同款直插 SQL） --------------------


def _insert_run(store, run_id, camera_id, *, mode="live",
                source_ref=None):
    store.conn.execute(
        "INSERT INTO runs (run_id, camera_id, mode, source_ref, time_kind,"
        " state, started_at, frames, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, camera_id, mode, source_ref, "media_attested", "completed",
         1764633600.0, 3, "{}"))
    store.conn.commit()


def _insert_event(store, event_id, camera_id, run_id):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, run_id, 1764633600.0, 1764633700.0,
         "closed", "change", 1764633600.0, 1764633700.0))
    store.conn.commit()


def _insert_recording_ref(store, ref_id, event_id, camera_id, segment_path,
                          *, t_start=1000.0, t_end=1060.0,
                          offset_start_s=5.0, offset_end_s=65.0):
    store.conn.execute(
        "INSERT INTO recording_refs (ref_id, event_id, camera_id,"
        " segment_path, segment_start, offset_start_s, offset_end_s,"
        " t_start, t_end, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (ref_id, event_id, camera_id, segment_path, t_start,
         offset_start_s, offset_end_s, t_start, t_end, 1764633700.0))
    store.conn.commit()


def _insert_observation_with_offset(store, observation_id, event_id,
                                    camera_id, run_id, media_offset_s):
    store.conn.execute(
        "INSERT INTO observations (observation_id, camera_id, run_id,"
        " observed_at, time_kind, kind, payload, received_at,"
        " media_offset_s) VALUES (?,?,?,?,?,?,?,?,?)",
        (observation_id, camera_id, run_id, 1764633605.0,
         "media_attested", "change", "{}", 1764633605.0, media_offset_s))
    store.conn.execute(
        "INSERT INTO event_observations (event_id, observation_id, role,"
        " attached_at) VALUES (?,?,?,?)",
        (event_id, observation_id, "member", 1764633700.0))
    store.conn.commit()


# ---- 1. EventStore.list_capacity_evictions ------------------------------


def test_store_query_without_ledger_returns_empty_honestly(wired):
    """无内存账视图 → 空列表（账本无持久化；不伪造持久化记录）。"""
    store = wired["store"]
    assert EventStore.materials_pool is None
    assert store.list_capacity_evictions() == []
    assert store.list_capacity_evictions(event_id=EVT) == []
    # duck-typed 校验：没有 callable snapshot 的对象不算账视图。
    assert store.list_capacity_evictions(ledger=object()) == []
    assert store.list_capacity_evictions(ledger="not-a-pool") == []


def test_store_query_reads_real_pool_evictions_ordered(wired):
    """真实池超预算淘汰 → 查询按 at_mono_ms 降序返回全部淘汰行。"""
    store = wired["store"]
    pool = _pool_with_pool_total_cap_evictions()
    rows = store.list_capacity_evictions(ledger=pool)
    assert [row["frame_id"] for row in rows] == ["f2", "f1"]
    assert all(row["reason"] == EVICT_REASON_POOL_TOTAL_CAP for row in rows)
    assert rows[0]["at_mono_ms"] >= rows[1]["at_mono_ms"]
    # 淘汰行保留完整取回引用（⑤-a 契约在本查询面如实透传）。
    ref = rows[0]["retrieval_ref"]
    assert ref["media_offset_s"] == 3.0
    assert ref["ref_id"] == "rec:seg2"
    assert ref["event_id"] == EVT
    assert rows[0]["media_offset_s"] == 3.0


def test_store_query_filters_and_limits(wired):
    store = wired["store"]
    pool = _pool_with_pool_total_cap_evictions()
    rows = store.list_capacity_evictions(ledger=pool, event_id=EVT)
    assert len(rows) == 2
    assert store.list_capacity_evictions(
        ledger=pool, event_id="other-event") == []
    assert store.list_capacity_evictions(
        ledger=pool, camera_id=CAM)[0]["camera_id"] == CAM
    assert store.list_capacity_evictions(
        ledger=pool, camera_id="other-cam") == []
    limited = store.list_capacity_evictions(ledger=pool, limit=1)
    assert [row["frame_id"] for row in limited] == ["f2"]


def test_store_query_sees_event_frame_cap_reason(wired):
    """event_frame_cap 原因的淘汰同样从池账可见。"""
    store = wired["store"]
    pool = _pool_with_event_frame_cap_eviction()
    rows = store.list_capacity_evictions(ledger=pool)
    assert len(rows) >= 1
    assert all(row["reason"] == EVICT_REASON_EVENT_FRAME_CAP
               for row in rows)


def test_endpoint_returns_retrievable_items_with_recording_location(
        wired, tmp_path):
    """有录像段且文件在盘：retrievable=true 且定位字段齐（含时间窗内
    offset 建议）；池计数与可见行一致 → 无缺口。"""
    state = wired["state"]
    store = wired["store"]
    segment = tmp_path / "seg-live.mp4"
    segment.write_bytes(b"\x00\x01stub-not-decoded")  # isfile 探测足够
    _insert_run(store, RUN, CAM, mode="live")
    _insert_event(store, EVT, CAM, RUN)
    _insert_recording_ref(store, "ref-live", EVT, CAM, str(segment))
    pool = _pool_with_pool_total_cap_evictions()
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT)
    assert status == 200
    assert payload["event_id"] == EVT
    assert payload["gaps"] == []
    assert payload["count"] == 2
    by_frame = {item["frame_id"]: item for item in payload["items"]}
    assert set(by_frame) == {"f1", "f2"}
    for frame_id, expect_offset in (("f1", 15.0), ("f2", 25.0)):
        item = by_frame[frame_id]
        assert item["retrievable"] is True
        assert item["unavailable_reason"] is None
        assert item["evict_reason"] == EVICT_REASON_POOL_TOTAL_CAP
        assert item["camera_id"] == CAM
        assert item["media_offset_s"] == pytest.approx(
            2.0 if frame_id == "f1" else 3.0)
        recording = item["recording"]
        assert recording["exists"] is True
        assert recording["ref_id"] == "ref-live"
        assert recording["segment_path"] == str(segment)
        assert recording["offset_start_s"] == pytest.approx(5.0)
        assert recording["offset_end_s"] == pytest.approx(65.0)
        assert recording["offset_s"] == pytest.approx(expect_offset)
        assert item["t_capture_ms"] == pytest.approx(
            1010000.0 if frame_id == "f1" else 1020000.0)
        # 定位字段集如实透传（淘汰行自带的 ref_id 等字段不丢）。
        assert item["locator"]["ref_id"].startswith("rec:seg")
        assert item["source"] is None


def test_endpoint_source_missing_when_analyze_source_gone(wired):
    """analyze 事件源片不在盘：retrievable=false + source_missing，
    偏移取事件观察里的 media_offset_s。"""
    state = wired["state"]
    store = wired["store"]
    _insert_run(store, "run-src", CAMX, mode="analyze",
                source_ref=GONE_SOURCE)
    _insert_event(store, EVT_SRC, CAMX, "run-src")
    _insert_observation_with_offset(store, "obs-src", EVT_SRC, CAMX,
                                    "run-src", 7.5)
    pool = _fake_pool([
        _fake_eviction_row(EVT_SRC, "fx", media_offset_s=None),
    ])
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_SRC)
    assert status == 200
    assert payload["count"] == 1
    item = payload["items"][0]
    assert item["retrievable"] is False
    assert item["unavailable_reason"] == "source_missing"
    assert item["recording"] is None
    assert item["source"]["path"] == GONE_SOURCE
    assert item["source"]["exists"] is False
    assert item["source"]["offset_s"] == pytest.approx(7.5)


def test_endpoint_segment_missing_when_recording_gone(wired):
    """录像段引用存在但文件不在盘：segment_missing（isfile 探测，
    不解码、不给可读性结论）。"""
    state = wired["state"]
    store = wired["store"]
    _insert_run(store, "run-seg", CAMX, mode="live")
    _insert_event(store, EVT_REC, CAMX, "run-seg")
    _insert_recording_ref(store, "ref-gone", EVT_REC, CAMX, GONE_SEGMENT)
    pool = _fake_pool([
        _fake_eviction_row(EVT_REC, "fy"),
    ])
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_REC)
    assert status == 200
    item = payload["items"][0]
    assert item["retrievable"] is False
    assert item["unavailable_reason"] == "segment_missing"
    assert item["recording"]["segment_path"] == GONE_SEGMENT
    assert item["recording"]["exists"] is False
    assert item["source"] is None


def test_endpoint_both_missing_reports_combined_reason(wired):
    """录像段与源片都不在盘：segment_and_source_missing。"""
    state = wired["state"]
    store = wired["store"]
    _insert_run(store, "run-both", CAMX, mode="analyze",
                source_ref=GONE_SOURCE)
    _insert_event(store, EVT_BOTH, CAMX, "run-both")
    _insert_recording_ref(store, "ref-both", EVT_BOTH, CAMX, GONE_SEGMENT)
    pool = _fake_pool([
        _fake_eviction_row(EVT_BOTH, "fz"),
    ])
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, _ = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_BOTH)
    item = payload["items"][0]
    assert item["retrievable"] is False
    assert item["unavailable_reason"] == "segment_and_source_missing"


def test_endpoint_without_any_locator_reports_honestly(wired):
    """淘汰行无自带定位、事件无录像段也无 analyze 源片：
    no_retrieval_location（不冒充可取回）。"""
    state = wired["state"]
    pool = _fake_pool([
        _fake_eviction_row(EVT_NONE, "fn"),
    ])
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_NONE)
    assert status == 200
    item = payload["items"][0]
    assert item["retrievable"] is False
    assert item["unavailable_reason"] == "no_retrieval_location"
    assert item["recording"] is None
    assert item["source"] is None


def test_endpoint_without_pool_reports_ledger_unavailable(wired):
    """拿不到池对象：items 空 + gaps=[ledger_unavailable]，原因写明
    ledger_not_persisted——不把查不到说成没淘汰。"""
    state = wired["state"]
    state.runtime = None
    payload, status = _get(state, "/api/ui/materials/retrieval")
    assert status == 200
    assert payload["items"] == []
    assert payload["count"] == 0
    kinds = [gap["kind"] for gap in payload["gaps"]]
    assert kinds == ["ledger_unavailable"]
    assert "ledger_not_persisted" in payload["gaps"][0]["reason"]


def test_endpoint_pool_without_db_reports_store_unavailable(wired):
    """池在但 convergence_db 未接线：store_unavailable（事件↔录像段
    映射无从查证，不冒充空账）。"""
    state = wired["state"]
    state.convergence_db = None
    state.runtime = SimpleNamespace(
        event_materials=_fake_pool([
            _fake_eviction_row(EVT_NONE, "fn2"),
        ]))
    payload, status = _get(state, "/api/ui/materials/retrieval")
    assert status == 200
    assert payload["items"] == []
    kinds = [gap["kind"] for gap in payload["gaps"]]
    assert kinds == ["store_unavailable"]


def test_endpoint_reads_pool_from_state_l2_and_reports_truncation(wired):
    """池挂 state.l2 时同样可达；池计数多于可见行 → ledger_window_truncated
    缺口如实记（有界内存账滚出的旧行无持久化可补），条目照常返回。"""
    state = wired["state"]
    pool = _fake_pool([
        _fake_eviction_row(EVT_NONE, "fa", at_mono_ms=100.0),
        _fake_eviction_row(EVT_NONE, "fb", at_mono_ms=200.0),
    ], frames_evicted=5)
    state.runtime = None
    state.l2 = SimpleNamespace(event_materials=pool)
    payload, status = _get(state, "/api/ui/materials/retrieval")
    assert status == 200
    assert payload["count"] == 2
    kinds = [gap["kind"] for gap in payload["gaps"]]
    assert kinds == ["ledger_window_truncated"]
    assert "frames_evicted=5" in payload["gaps"][0]["reason"]
    # 降序：更新的淘汰在前。
    assert [item["frame_id"] for item in payload["items"]] == ["fb", "fa"]


def test_endpoint_event_filter_and_limit(wired):
    """event_id 过滤只留该事件条目；limit 收窄返回条数。"""
    state = wired["state"]
    pool = _fake_pool([
        _fake_eviction_row(EVT_SRC, "s1"),
        _fake_eviction_row(EVT_BOTH, "b1"),
        _fake_eviction_row(EVT_BOTH, "b2", at_mono_ms=6000.0),
    ])
    state.runtime = SimpleNamespace(event_materials=pool)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_BOTH)
    assert status == 200
    assert payload["count"] == 2
    assert {item["event_id"] for item in payload["items"]} == {EVT_BOTH}
    payload, status = _get(
        state,
        "/api/ui/materials/retrieval?event_id=%s&limit=1" % EVT_BOTH)
    assert status == 200
    assert payload["count"] == 1
    assert payload["items"][0]["frame_id"] == "b2"  # 降序取最新


def test_endpoint_invalid_limit_is_400(wired):
    state = wired["state"]
    payload, status = _get(state, "/api/ui/materials/retrieval?limit=abc")
    assert status == 400
    assert payload == {"error": "invalid limit"}


def test_payload_helper_matches_route_contract(wired):
    """模块级助手与路由同参同果（与 _source_frame_payload 同款模式）。"""
    state = wired["state"]
    state.runtime = SimpleNamespace(
        event_materials=_fake_pool([
            _fake_eviction_row(EVT_NONE, "fh"),
        ]))
    direct = _materials_retrieval_payload(state, event_id=EVT_NONE)
    payload, status = _get(
        state, "/api/ui/materials/retrieval?event_id=%s" % EVT_NONE)
    assert status == 200
    assert direct == payload


def test_store_rows_are_read_only_copies(wired):
    """查询返回的行是拷贝：改动不影响池内账本（只读合同）。"""
    store = wired["store"]
    pool = _pool_with_pool_total_cap_evictions()
    rows = store.list_capacity_evictions(ledger=pool)
    rows[0]["frame_id"] = "tampered"
    rows[0]["retrieval_ref"]["ref_id"] = "tampered"
    again = store.list_capacity_evictions(ledger=pool)
    assert {row["frame_id"] for row in again} == {"f1", "f2"}
    assert again[0]["retrieval_ref"]["ref_id"] == "rec:seg2"
