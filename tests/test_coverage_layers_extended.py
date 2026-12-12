"""覆盖账扩展层（三层 → 七层）测试（解法⑤-D「某一秒在哪一层」续）。

既有三层内存账（observe_change/detect_run/gated_skip）的单测在
test_coverage_ledger.py，本文件只测新增四层与端点结构：

- source_frame：真帧环（RingBook + FrameRing.frames_between 范围查询）；
- object_observation：真 EventStore 注入 kind='object' 观察（含未归属）；
- material_sent / conclusion_referenced：真库造数直判 + 注入数据源函数
  断言「命中出层、缺失不出层 + layers_unavailable」；
- 端点：进程内最小 _Handler 直驱 WorkbenchHandler（与
  test_analyze_endpoints.py 同口径），断言七层 JSON 结构。
"""

import io
import json
from types import SimpleNamespace

import pytest

import scam.nvr_runtime as nvr_runtime_mod
from scam.event_store import EventStore
from scam.frame_ring import RingBook
from scam.nvr_runtime import (
    COVERAGE_EVENT_PAD_S,
    COVERAGE_WINDOW_S,
    ConvergenceRuntime,
    CoverageLedger,
    conclusion_referenced_at,
    coverage_layers_from_db,
    material_sent_at,
    object_observation_at,
)
from scam.observation import Observation
from scam.server import WorkbenchHandler, WorkbenchState


# ---- 最小驱动（与 test_analyze_endpoints.py 同口径） ----

class _Handler(WorkbenchHandler):
    """绕过网络栈的最小 Handler 驱动。"""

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
def store(tmp_path):
    with EventStore(str(tmp_path / "events-v3.db")) as s:
        yield s


@pytest.fixture()
def wired(tmp_path, store):
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    state.convergence_db = str(tmp_path / "events-v3.db")
    return {"state": state, "store": store}


def _runtime_with(store=None, ring_frames=(), ledger=()):
    """注入式精简 runtime：只带覆盖账、帧环与（可选）event store。

    生产 ConvergenceRuntime.__init__ 会起线程/适配器，这里按测试需要
    只装配 coverage_report_at 读的三样东西（getattr 容忍缺 store）。
    """
    runtime = object.__new__(ConvergenceRuntime)
    runtime._coverage = CoverageLedger()
    runtime.frames = RingBook(capacity=6)
    if store is not None:
        runtime.store = store
    for camera_id, ts in ring_frames:
        runtime.frames.ring(camera_id).push(b"frame", ts)
    for camera_id, kind, ts in ledger:
        runtime._coverage.add(camera_id, kind, ts)
    return runtime


def _insert_event(store, event_id, camera_id, *, t_start, t_last,
                  payload=None, run_id="run-x"):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at, payload)"
        " VALUES (?,?,?,?,?,'closed','change',?,?,?)",
        (event_id, camera_id, run_id, t_start, t_last, t_start, t_last,
         json.dumps(payload, ensure_ascii=False)
         if payload is not None else None))
    store.conn.commit()


def _insert_frame_evidence(store, evidence_id, camera_id, *, t_start,
                           event_id=None, role="best_frame"):
    store.conn.execute(
        "INSERT INTO evidence (evidence_id, camera_id, kind, path, sha256,"
        " size_bytes, t_start, t_end, state, source, created_at)"
        " VALUES (?,?,'frame','evidence/blobs/aa/x.jpg',?,10,?,?,"
        " 'available','convergence',?)",
        (evidence_id, camera_id, "sha-" + evidence_id, t_start, t_start,
         t_start or 0.0))
    if event_id is not None:
        store.conn.execute(
            "INSERT INTO event_evidence (event_id, evidence_id, role,"
            " created_at) VALUES (?,?,?,?)",
            (event_id, evidence_id, role, t_start or 0.0))
    store.conn.commit()


# ---- source_frame：真帧环 ----

def test_source_frame_layer_hit_with_real_ring():
    runtime = _runtime_with(ring_frames=[("cam-1", 100.0)])
    report = runtime.coverage_report_at("cam-1", 100.2)
    hit = [layer for layer in report["layers"]
           if layer["kind"] == "source_frame"]
    assert hit == [{"kind": "source_frame", "start": 100.0, "end": 100.0}]
    assert "source_frame" not in report["layers_unavailable"]


def test_source_frame_layer_miss_outside_window_is_unavailable():
    runtime = _runtime_with(ring_frames=[("cam-1", 100.0)])
    report = runtime.coverage_report_at("cam-1", 100.0 + COVERAGE_WINDOW_S
                                        + 0.1)
    assert [layer for layer in report["layers"]
            if layer["kind"] == "source_frame"] == []
    assert "source_frame" in report["layers_unavailable"]
    assert report["layer_reasons"]["source_frame"] == "no_frame_in_ring"


def test_ring_contains_returns_nearest_stamp_in_window():
    runtime = _runtime_with(
        ring_frames=[("cam-1", 100.0), ("cam-1", 100.4)])
    assert runtime.ring_contains("cam-1", 100.35) == pytest.approx(100.4)
    assert runtime.ring_contains("cam-1", 99.9) == pytest.approx(100.0)
    assert runtime.ring_contains("cam-1", 105.0) is None
    # 相机隔离：别的相机的帧不算。
    assert runtime.ring_contains("cam-2", 100.1) is None


def test_source_frame_layer_without_ring_is_unavailable():
    runtime = _runtime_with()
    runtime.frames = None
    report = runtime.coverage_report_at("cam-1", 1.0)
    assert report["layer_reasons"]["source_frame"] == "frame_ring_unavailable"


# ---- object_observation：真 EventStore（含未归属） ----

def test_object_observation_hit_with_unattributed_object_observation(store):
    # 未归属对象观察（object_ref=None，无事件容器）也在 observations
    # 全量表里——这正是该层要如实给出的时段。
    store.record_observation(Observation.build(
        camera_id="cam-1", run_id="run-x", kind="object", observed_at=500.0))
    layer, reason = object_observation_at(store, "cam-1", 500.3)
    assert reason is None
    assert layer == {"kind": "object_observation", "start": 500.0,
                     "end": 500.0}
    runtime = _runtime_with(store=store)
    report = runtime.coverage_report_at("cam-1", 500.3)
    assert {"kind": "object_observation", "start": 500.0, "end": 500.0} \
        in report["layers"]


def test_object_observation_ignores_change_and_far_observations(store):
    store.record_observation(Observation.build(
        camera_id="cam-1", run_id="run-x", kind="change", observed_at=600.0))
    # change 观察不算对象观察层。
    assert object_observation_at(store, "cam-1", 600.1) == \
        (None, "no_object_observation")
    assert object_observation_at(store, "cam-1", 700.0) == \
        (None, "no_object_observation")


def test_object_observation_without_store_is_unavailable():
    runtime = _runtime_with()
    report = runtime.coverage_report_at("cam-1", 1.0)
    assert report["layer_reasons"]["object_observation"] == \
        "event_db_unavailable"


# ---- material_sent：events.payload.selection_ledger（第一版事件级近似） ----

def test_material_sent_hit_via_ledger_payload(store):
    _insert_event(store, "ev-m1", "cam-1", t_start=1000.0, t_last=1010.0,
                  payload={"selection_ledger": {
                      "kept": 2,
                      "final": [{"frame_id": "frame:a"}]},
                      "complete": True})
    layer, reason = material_sent_at(store, "cam-1", 1005.0)
    assert reason is None
    assert layer["kind"] == "material_sent"
    assert layer["start"] == pytest.approx(1000.0 - COVERAGE_EVENT_PAD_S)
    assert layer["end"] == pytest.approx(1010.0 + COVERAGE_EVENT_PAD_S)


def test_material_sent_miss_outside_and_empty_ledger(store):
    _insert_event(store, "ev-m2", "cam-1", t_start=1000.0, t_last=1010.0,
                  payload={"selection_ledger": {"kept": 0, "final": []}})
    _insert_event(store, "ev-m3", "cam-1", t_start=1020.0, t_last=1030.0,
                  payload=None)
    # 账面 kept=0 且 final 空＝没有帧真的进了送出材料，不出层。
    assert material_sent_at(store, "cam-1", 1005.0) == \
        (None, "no_material_events")
    # 事件窗口外如实判无。
    assert material_sent_at(store, "cam-1", 2000.0) == \
        (None, "no_material_events")


def test_material_sent_injected_source_hit_and_miss(store, monkeypatch):
    """注入数据源函数：命中出层、缺失不出层 + layers_unavailable。"""
    runtime = _runtime_with(store=store)
    monkeypatch.setattr(
        nvr_runtime_mod, "material_sent_at",
        lambda db, cam, ts, pad: (
            {"kind": "material_sent", "start": 1.0, "end": 2.0}, None))
    report = runtime.coverage_report_at("cam-1", 1.5)
    assert {"kind": "material_sent", "start": 1.0, "end": 2.0} \
        in report["layers"]
    assert "material_sent" not in report["layers_unavailable"]
    monkeypatch.setattr(
        nvr_runtime_mod, "material_sent_at",
        lambda db, cam, ts, pad: (None, "no_material_events"))
    report = runtime.coverage_report_at("cam-1", 1.5)
    assert [layer for layer in report["layers"]
            if layer["kind"] == "material_sent"] == []
    assert report["layer_reasons"]["material_sent"] == "no_material_events"


# ---- conclusion_referenced：已提交理解事件的 keyframe 证据时间 ----

def test_conclusion_referenced_hit_requires_description_and_time(store):
    _insert_event(store, "ev-c1", "cam-1", t_start=2000.0, t_last=2010.0)
    _insert_frame_evidence(store, "frame:ev-c1", "cam-1", t_start=2005.0,
                           event_id="ev-c1")
    # 没有已提交理解（description_versions 无行）→ 不出层。
    assert conclusion_referenced_at(store, "cam-1", 2005.3) == \
        (None, "no_conclusion_keyframes")
    store.add_description("desc-c1", "ev-c1", 1, "vlm", "结论文本", "low",
                          t_created=2011.0)
    layer, reason = conclusion_referenced_at(store, "cam-1", 2005.3)
    assert reason is None
    assert layer == {"kind": "conclusion_referenced", "start": 2005.0,
                     "end": 2005.0}


def test_conclusion_referenced_ignores_null_time_and_unlinked(store):
    _insert_event(store, "ev-c2", "cam-1", t_start=3000.0, t_last=3010.0)
    store.add_description("desc-c2", "ev-c2", 1, "vlm", "结论文本", "low",
                          t_created=3011.0)
    # keyframe 时间为 NULL 的证据行不参与（没有时间就不猜）。
    _insert_frame_evidence(store, "frame:ev-c2-null", "cam-1", t_start=None,
                           event_id="ev-c2")
    assert conclusion_referenced_at(store, "cam-1", 3000.2) == \
        (None, "no_conclusion_keyframes")
    # 有时间但未关联到事件（无 event_evidence 行）→ 也不出层。
    _insert_frame_evidence(store, "frame:ev-c2-orphan", "cam-1",
                           t_start=3005.0, event_id=None)
    assert conclusion_referenced_at(store, "cam-1", 3005.2) == \
        (None, "no_conclusion_keyframes")


# ---- coverage_layers_from_db：无 runtime 的 DB 兜底口径 ----

def test_coverage_layers_from_db_judges_db_layers_and_marks_source_frame(
        store):
    store.record_observation(Observation.build(
        camera_id="cam-1", run_id="run-x", kind="object", observed_at=500.0))
    layers, unavailable, reasons = coverage_layers_from_db(
        store, "cam-1", 500.2)
    kinds = [layer["kind"] for layer in layers]
    assert "object_observation" in kinds
    # source_frame 判不了（要进程内帧环）；本库无材料事件/无已提交理解，
    # 对应两层如实判无。
    assert unavailable == ["source_frame", "material_sent",
                           "conclusion_referenced"]
    assert reasons["source_frame"] == "frame_ring_needs_runtime"
    assert reasons["material_sent"] == "no_material_events"
    assert reasons["conclusion_referenced"] == "no_conclusion_keyframes"
    # 空库相机：DB 三层都判无 + source_frame 不可判。
    layers, unavailable, reasons = coverage_layers_from_db(
        store, "cam-9", 1.0)
    assert layers == []
    assert unavailable == ["source_frame", "object_observation",
                           "material_sent", "conclusion_referenced"]


# ---- 端点：进程内直驱（七层 JSON 结构） ----

def test_endpoint_seven_layer_json_structure(wired):
    store = wired["store"]
    state = wired["state"]
    store.record_observation(Observation.build(
        camera_id="cam-1", run_id="run-x", kind="object", observed_at=500.0))
    runtime = _runtime_with(store=store,
                            ring_frames=[("cam-1", 500.0)],
                            ledger=[("cam-1", "observe_change", 500.0),
                                    ("cam-1", "observe_change", 500.9)])
    state.runtime = runtime
    payload, status = _get(state, "/api/ui/coverage/at"
                                 "?camera_id=cam-1&ts=500.2")
    assert status == 200
    assert payload["camera_id"] == "cam-1"
    assert payload["ts"] == pytest.approx(500.2)
    kinds = [layer["kind"] for layer in payload["layers"]]
    # 三层内存账 + 命中的扩展层，全部 {kind,start,end} 同构。
    assert kinds == ["observe_change", "source_frame", "object_observation"]
    for layer in payload["layers"]:
        assert set(layer) == {"kind", "start", "end"}
    # 未命中的三层账层保持既有行为（只缺席 layers，不进 unavailable）；
    # 扩展层未命中/不可判定的如实进 unavailable 并带原因短语。
    assert payload["layers_unavailable"] == ["material_sent",
                                             "conclusion_referenced"]
    assert payload["layer_reasons"]["material_sent"] == "no_material_events"
    assert payload["layer_reasons"]["conclusion_referenced"] == \
        "no_conclusion_keyframes"
    assert payload["reason"] == ""


def test_endpoint_without_runtime_still_judges_object_observation(wired):
    store = wired["store"]
    state = wired["state"]
    store.record_observation(Observation.build(
        camera_id="cam-1", run_id="run-x", kind="object", observed_at=500.0))
    state.runtime = None
    payload, status = _get(state, "/api/ui/coverage/at"
                                 "?camera_id=cam-1&ts=500.2")
    assert status == 200
    assert payload["reason"] == "runtime_unavailable"
    assert [layer["kind"] for layer in payload["layers"]] == [
        "object_observation"]
    assert payload["layers_unavailable"][0] == "source_frame"
    assert payload["layer_reasons"]["source_frame"] == \
        "frame_ring_needs_runtime"


def test_endpoint_runtime_without_extended_layers_keeps_legacy_layers(wired):
    """只带旧 coverage_at 契约的 runtime：旧层原样返回，扩展层走 DB 兜底。"""
    state = wired["state"]
    state.runtime = type(
        "R", (), {"coverage_at":
                  staticmethod(lambda cam, ts: [
                      {"kind": "observe_change", "start": 12.0,
                       "end": 13.0}])})()
    payload, status = _get(state, "/api/ui/coverage/at"
                                 "?camera_id=cam-1&ts=12.4")
    assert status == 200
    assert payload["layers"][0] == {"kind": "observe_change", "start": 12.0,
                                    "end": 13.0}
    assert payload["layers_unavailable"][0] == "source_frame"


def test_endpoint_runtime_error_is_honest(wired):
    state = wired["state"]
    state.runtime = type(
        "R", (), {"coverage_report_at":
                  staticmethod(lambda cam, ts: (_ for _ in ()).throw(
                      RuntimeError("boom")))})()
    payload, status = _get(state, "/api/ui/coverage/at"
                                 "?camera_id=cam-1&ts=1.0")
    assert status == 200
    assert payload["layers"] == []
    assert payload["reason"] == "coverage_error"
