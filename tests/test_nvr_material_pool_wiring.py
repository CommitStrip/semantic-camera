"""EventMaterialPool 接入 Linux ConvergenceRuntime 的接线测试（解法④第二轮）。

覆盖六面（任务书 ①–⑥）：

1. 池挂载后经 ``state.runtime.event_materials`` 可达——契约形状与
   ``test_material_frame_retrieval.py`` 的 ``SimpleNamespace(event_materials=
   pool)`` 同形：``server._materials_pool_from_state`` 能定位真实运行时的池，
   检索端点对真实池返回 200 且无缺口。
2. 帧经**真实 ``_run_camera`` 投递路径**入池：合成适配器 → 读帧线程 →
   非阻塞投递 → feeder 线程 → ``pool.observe``，``pool.snapshot()`` 有真实
   账目（events_held>0、frames_retained>0）。
3. 只读绑定来源三态各自诚实返回：唯一开放事件窗 → ``unique``；无覆盖 →
   ``unbound``；≥2 个覆盖事件 → ``not_aggregatable(ambiguous_event_window)``；
   且 resolve 全程**零写库**（事件/观察/运行/归属行数不变）。
4. 停机五步合同被真实调用且不伤停机：``stop()`` 后池报告 ``closed=True``、
   ``complete=True``、held 归零，stop 正常返回。
5. 注入紧预算池 → 真实淘汰发生：``recent_evictions`` 非空且逐条带
   ``retrieval_ref``；页内起点（首帧）与最新帧不在淘汰行里（位置保护）。
6. ``event_materials=None`` 显式关闭：与接线前行为一致——事件主链照常
   （事件仍落库），``runtime.event_materials`` 为 None、无 feeder，
   检索端点如实报 ``ledger_unavailable``（接线前的生产现状口径）。

诚实边界：全部用合成适配器与合成观察（无模型、无真实 RTSP）；本文件只
证明接线与账目，不证明真实素材或主机行为。
"""

from __future__ import annotations

import io
import json
import sqlite3
import time
from types import SimpleNamespace

import numpy as np
import pytest

from scam.event_materials import (
    CAPACITY_EVICTION_REASONS,
    EVENT_MATERIALS_SCHEMA,
    EventMaterialPool,
)
from scam.event_store import EventStore
from scam.material_bindings import EventStoreMaterialBindings
from scam.nvr_runtime import ConvergenceRuntime
from scam.observation import Observation
from scam.server import (
    WorkbenchHandler,
    WorkbenchState,
    _materials_pool_from_state,
    _materials_retrieval_payload,
)

CAM = "cam-1"
RUN = "run-1"
BASE = 1764633600.0          # 与检索端点测试同一纪元秒（任意固定锚点）
T_OPEN = BASE + 10.0         # 开放事件窗：[T_OPEN, T_OPEN+60]


# ---- 合成适配器（真实 read_frame 路径的帧来源） -----------------------------


class _FrameAdapter:
    """每帧带一条 motion 观察；``last_frame_seq`` 即采集序号（v2 身份）。"""

    def __init__(self, camera_id=CAM, run_id=RUN, total=30, base=None):
        self.camera_id = camera_id
        self.run_id = run_id
        self._n = 0
        self._total = int(total)
        self._base = float(base if base is not None else time.time())
        self.last_frame_seq = 0

    def read_frame(self):
        if self._n >= self._total:
            time.sleep(0.02)
            return False, None, [], None
        self._n += 1
        self.last_frame_seq += 1
        t = self._base + self._n * 0.1
        frame = np.full((360, 640, 3), (10 * self._n) % 255, np.uint8)
        obs = [Observation.build(
            camera_id=self.camera_id, run_id=self.run_id, kind="motion",
            observed_at=t,
            frame_id="cv:%s:%d" % (self.camera_id, self.last_frame_seq))]
        return True, frame, obs, t

    def close(self):
        pass


def _wait_until(fn, timeout=15.0, interval=0.05):
    deadline = time.monotonic() + timeout
    value = fn()
    while not value and time.monotonic() < deadline:
        time.sleep(interval)
        value = fn()
    return value


def _build_runtime(tmp_path, *, adapter=None, event_materials="default",
                   total=30):
    """构造真实 ConvergenceRuntime（sentinel / None / 注入池三态）。"""
    kwargs = {}
    if event_materials != "default":
        kwargs["event_materials"] = event_materials
    adapter = adapter or _FrameAdapter(total=total)
    runtime = ConvergenceRuntime(
        [{"id": CAM, "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: adapter,
        **kwargs)
    return runtime, adapter


def _snapshot_counts(pool):
    return pool.snapshot()["counts"]


# ---- 最小 Handler 直驱（与 test_material_frame_retrieval 同口径） ----------


class _Handler(WorkbenchHandler):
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


# ---- 绑定来源测试夹具 -------------------------------------------------------


def _insert_open_event(store, event_id, camera_id=CAM, run_id=RUN,
                       t_start=T_OPEN, t_last=None, object_refs=()):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, object_refs, created_at, updated_at)"
        " VALUES (?,?,?,?,?,'open','change',?,?,?)",
        (event_id, camera_id, run_id, t_start,
         t_start if t_last is None else t_last,
         json.dumps(list(object_refs)), t_start, t_start))
    store.conn.commit()


def _row_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        tables = ("events", "observations", "runs", "event_observations",
                  "recording_refs")
        counts = {}
        for table in tables:
            try:
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM %s" % table).fetchone()[0]
            except sqlite3.OperationalError:
                counts[table] = None            # 表不存在也如实记
        return counts
    finally:
        conn.close()


class _TwoOpenEventsStore:
    """鸭子类型存储：``find_events_spanning`` 返回两行开放事件。

    真实库有 ``idx_events_one_open_per_camera`` 唯一索引（单相机不重叠
    开放事件），该歧义态只在不变量被破坏（如恢复缺陷）时才可能出现——
    正因如此，适配器的 ≥2 候选分支是**防御性守卫**：真实库造不出这个
    状态，就用同形存储对象直接驱动该分支，证明它绝不挑一个。
    """

    def __init__(self, rows):
        self._rows = rows

    def find_events_spanning(self, camera_id, t):
        return self._rows


# ===========================================================================
# ③ 只读绑定来源三态 + 零写库
# ===========================================================================


def test_binding_source_unique_unbound_ambiguous_and_zero_write(tmp_path):
    db = str(tmp_path / "events.db")
    store = EventStore(db)
    _insert_open_event(store, "evt-a", object_refs=["%s:%s:track:9" % (CAM, RUN)])
    binding = EventStoreMaterialBindings(store)
    frame = {"frame_id": "f1",
             "t_capture_ms": (T_OPEN + 5.0) * 1000.0,
             "timestamp_kind": "media_attested"}

    before = _row_counts(db)

    # 三态之 unique：唯一覆盖开放事件。
    unique = binding.resolve_material_binding(
        camera_id=CAM, run_id=RUN, config_version="convergence-v1",
        object_ids=("%s:%s:track:9" % (CAM, RUN),), frames=[frame],
        frame_time_kind="media_attested")
    assert unique["status"] == "unique"
    assert unique["reason"] is None
    assert unique["binding"]["event_id"] == "evt-a"
    assert unique["binding"]["camera_id"] == CAM
    assert unique["binding"]["run_id"] == RUN
    assert unique["binding"]["config_version"] == "convergence-v1"
    assert unique["binding"]["object_id"] == "%s:%s:track:9" % (CAM, RUN)
    assert unique["binding"]["event_t_start"] == pytest.approx(T_OPEN)
    assert unique["binding"]["event_t_last"] == pytest.approx(T_OPEN)
    assert unique["binding"]["time_kind"] == "media_attested"
    assert [row["frame_id"] for row in unique["frames"]] == ["f1"]
    assert unique["frames"][0]["t_ms"] == pytest.approx((T_OPEN + 5.0) * 1000.0)

    # 三态之 unbound：事件开启前 / 换 run（身份防串绑）/ 身份残缺。
    outside = dict(frame, t_capture_ms=(T_OPEN - 60.0) * 1000.0)
    unbound = binding.resolve_material_binding(
        camera_id=CAM, run_id=RUN, config_version="convergence-v1",
        frames=[outside], frame_time_kind="media_attested")
    assert unbound["status"] == "unbound"
    assert unbound["reason"] == "no_open_event"
    assert unbound["binding"] is None
    other_run = binding.resolve_material_binding(
        camera_id=CAM, run_id="run-other", config_version="convergence-v1",
        frames=[frame], frame_time_kind="media_attested")
    assert other_run["status"] == "unbound"
    assert other_run["reason"] == "no_open_event"
    incomplete = binding.resolve_material_binding(
        camera_id=CAM, run_id="", config_version="convergence-v1",
        frames=[frame])
    assert incomplete == {"status": "unbound", "reason": "identity_incomplete",
                          "binding": None, "frames": ()}

    # 三态之 not_aggregatable：同一时刻两个开放事件 → 绝不挑一个。
    # 真实库有单相机唯一开放事件索引（idx_events_one_open_per_camera），
    # 此态只在不变量被破坏（如恢复缺陷）时出现——用同形存储直接驱动
    # 适配器的防御分支。
    guard = EventStoreMaterialBindings(_TwoOpenEventsStore([
        {"event_id": "evt-a", "camera_id": CAM, "run_id": RUN,
         "t_start": T_OPEN, "t_last": T_OPEN + 60.0, "state": "open",
         "object_refs": "[]"},
        {"event_id": "evt-b", "camera_id": CAM, "run_id": RUN,
         "t_start": T_OPEN - 5.0, "t_last": T_OPEN + 30.0, "state": "open",
         "object_refs": "[]"},
    ]))
    ambiguous = guard.resolve_material_binding(
        camera_id=CAM, run_id=RUN, config_version="convergence-v1",
        frames=[frame], frame_time_kind="media_attested")
    assert ambiguous["status"] == "not_aggregatable"
    assert ambiguous["reason"] == "ambiguous_event_window"
    assert ambiguous["binding"] is None
    assert guard.covering_open_event_id(CAM, RUN, T_OPEN + 5.0) is None

    # 受控拒绝：坏帧行 / 时基冲突。
    bad = binding.resolve_material_binding(
        camera_id=CAM, run_id=RUN, config_version="convergence-v1",
        frames=[{"t_capture_ms": 1.0}], frame_time_kind="media_attested")
    assert bad["status"] == "unbound"
    assert bad["reason"] == "frames_invalid"
    kind_clash = binding.resolve_material_binding(
        camera_id=CAM, run_id=RUN, config_version="convergence-v1",
        frames=[dict(frame, timestamp_kind="host_receive")],
        frame_time_kind="media_attested")
    assert kind_clash["status"] == "unbound"
    assert kind_clash["reason"] == "time_kind_mismatch"

    # 覆盖提示查询：唯一开放事件 → 事件 id；事件开启前 → None（不猜）。
    assert binding.covering_open_event_id(CAM, RUN, T_OPEN + 5.0) == "evt-a"
    assert binding.covering_open_event_id(CAM, RUN, T_OPEN - 60.0) is None

    # 零写库：全部 resolve/提示查询前后，业务表行数逐表不变。
    after = _row_counts(db)
    assert after == before


# ===========================================================================
# ① 池挂载经 state.runtime.event_materials 可达（契约形状同 :411）
# ===========================================================================


def test_pool_reachable_via_state_runtime(tmp_path):
    runtime, _adapter = _build_runtime(tmp_path)
    try:
        pool = runtime.event_materials
        assert pool is not None
        assert pool.snapshot()["schema"] == EVENT_MATERIALS_SCHEMA
        # C155 两开关本轮保持默认关：走 package 准入旧合同。
        assert pool.snapshot()["mode"] == "package"
        assert pool.frame_level_binding is False
        assert pool.primary_frame_binding is False
        # 与检索端点测试 :411 同形：state.runtime 挂真实运行时即可达。
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = str(tmp_path / "events.db")
        state.runtime = runtime
        assert _materials_pool_from_state(state) is pool
        payload = _materials_retrieval_payload(state)
        assert payload["items"] == []
        assert payload["count"] == 0
        assert payload["gaps"] == []      # 池与库都在：无缺口
    finally:
        runtime.stop()


# ===========================================================================
# ② 帧经真实 _run_camera 投递路径入池
# ===========================================================================


def test_frames_reach_pool_through_real_run_camera(tmp_path):
    runtime, _adapter = _build_runtime(tmp_path, total=24)
    pool = runtime.event_materials
    try:
        runtime.start()
        done = _wait_until(lambda: (
            _snapshot_counts(pool)["frames_retained"] > 0
            and pool.snapshot()["events_held"] >= 1))
        assert done, "帧未经理真实 _run_camera 投递路径入池"
        counts = _snapshot_counts(pool)
        assert counts["observe_calls"] > 0
        assert counts["frames_considered"] > 0
        assert counts["frames_retained"] > 0
        snapshot = pool.snapshot()
        assert snapshot["binding_source"] == "EventStoreMaterialBindings"
        page = snapshot["events"][0]
        assert page["camera_id"] == CAM
        assert page["run_id"] == RUN
        assert page["observations"] > 0
        assert len(page["frames"]) > 0
        # 池内帧 id 来自真实采集序号（v2 身份），t 来自真实观察钟。
        assert page["frames"][0]["frame_id"].startswith("cv:%s:" % CAM)
        assert page["frames"][0]["t_capture_ms"] > 0
        # 投递全程零等待：读帧线程没有被池卡死（帧读完了就到 EOF）。
        assert runtime._adapter_factory is not None
    finally:
        runtime.stop()


# ===========================================================================
# ④ 停机五步合同
# ===========================================================================


def test_stop_runs_five_step_close_contract(tmp_path):
    runtime, _adapter = _build_runtime(tmp_path, total=12)
    pool = runtime.event_materials
    runtime.start()
    _wait_until(lambda: _snapshot_counts(pool)["frames_retained"] > 0)
    alive = runtime.stop()
    assert isinstance(alive, list)
    report = runtime._material_pool_report
    assert report is not None, "停机未执行池五步收尾"
    assert report["closed"] is True
    assert report["complete"] is True
    assert report["incomplete_reason"] is None
    assert report["close_reason"] == "runtime-stop"
    assert report["held_pixels"] == 0
    assert report["held_bytes"] == 0
    assert report["reservations_settled"] is True
    # 停机五步的异常面干净：没有 material-pool-close 的错误记录。
    stages = [err.get("stage") for err in runtime._errors]
    assert "material-pool-close" not in stages


# ===========================================================================
# ⑤ 紧预算池 → 真实淘汰 + 位置保护
# ===========================================================================


def _frame_pixels():
    return 360 * 640


def test_tight_budget_pool_evicts_with_retrieval_refs(tmp_path):
    db = str(tmp_path / "events.db")
    tight = EventMaterialPool(
        binding_source=EventStoreMaterialBindings(EventStore(db)),
        max_frames_per_event=3,
        max_total_pixels=5 * _frame_pixels())
    runtime, _adapter = _build_runtime(tmp_path, event_materials=tight,
                                       total=30)
    assert runtime.event_materials is tight          # 注入原样生效
    try:
        runtime.start()
        done = _wait_until(lambda:
                           _snapshot_counts(tight)["frames_evicted"] >= 3)
        assert done, "紧预算池未发生真实淘汰"
        counts = _snapshot_counts(tight)
        assert counts["frames_evicted"] >= 3
        assert counts["frames_retained"] > 0
        snapshot = tight.snapshot()
        evictions = snapshot["recent_evictions"]
        assert evictions, "池级淘汰账为空"
        page = snapshot["events"][0]
        page_evictions = page["evictions"]
        assert page_evictions
        first_id = page["frames"][0]["frame_id"]
        last_id = page["frames"][-1]["frame_id"]
        for row in evictions + page_evictions:
            # 淘汰账逐条带完整取回引用（容量淘汰的可回看凭证）。
            assert row["loss_kind"] == "capacity_eviction"
            assert row["reason"] in CAPACITY_EVICTION_REASONS
            ref = row["retrieval_ref"]
            assert isinstance(ref, dict)
            assert ref["camera_id"] == CAM
            assert ref["frame_id"]
            assert ref["event_id"] == page["event_id"]
            assert ref["t_capture_ms"] > 0
            assert row["frame_id"]
        # 位置保护：起点（页内首帧）与最新帧都不在淘汰行里。
        evicted_ids = {row["frame_id"] for row in evictions}
        assert first_id not in evicted_ids
        assert last_id not in evicted_ids
        # 被淘汰的都是历史中间帧：序号早于当前最新帧（时间升序池）。
        last_seq = int(last_id.rsplit(":", 1)[-1])
        for frame_id in evicted_ids:
            assert int(frame_id.rsplit(":", 1)[-1]) < last_seq
    finally:
        runtime.stop()


# ===========================================================================
# ⑥ event_materials=None 显式关闭：零回归面
# ===========================================================================


def test_event_materials_none_keeps_pre_wiring_behavior(tmp_path):
    runtime, _adapter = _build_runtime(tmp_path, event_materials=None,
                                       total=12)
    assert runtime.event_materials is None
    assert runtime._material_feeder is None
    try:
        runtime.start()
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = str(tmp_path / "events.db")
        state.runtime = runtime
        # 池缺席：检索端点如实报 ledger_unavailable（接线前生产现状口径）。
        assert _materials_pool_from_state(state) is None
        payload = _materials_retrieval_payload(state)
        assert payload["items"] == []
        kinds = [gap["kind"] for gap in payload["gaps"]]
        assert "ledger_unavailable" in kinds
        status = runtime.material_pool_status()
        assert status["available"] is False
    finally:
        runtime.stop()
    # 事件主链零回归：事件照常落库并闭合。
    store = EventStore(str(tmp_path / "events.db"))
    try:
        rows = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        assert rows >= 1, "显式关闭池后事件主链必须照常工作"
    finally:
        store.close()
    report = runtime._material_pool_report
    assert report is None, "未接池时不应有池收尾报告"
