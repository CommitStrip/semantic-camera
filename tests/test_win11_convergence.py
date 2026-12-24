"""Win11 收敛组合根测试：无对象事件、唯一写入、正常停机、失败拒绝。

使用假适配器（仍经真实 EventProjector/EventStore），不启动相机或模型；
另有一条测试用真实 VUS SmartPipeline 验证合同拒绝路径。
"""

from __future__ import annotations

import sys
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from scam.event_store import EventStore
from scam.observation import Observation
from scam.win11_convergence import (ConvergenceRuntime,
                                    ConvergenceStartupError, default_event_db)
from scam.vus_adapter import VusContractError


class FakeAdapter:
    def __init__(self, camera_id, observations):
        self.camera_id = camera_id
        self._observations = list(observations)
        self.closed = False

    def read(self):
        if not self._observations:
            return False, []
        batch = self._observations.pop(0)
        return True, list(batch)

    def close(self):
        self.closed = True


def _obs(camera="cam1", t=1000.0, kind="motion", frame=None):
    return Observation.build(camera_id=camera, run_id="run1", kind=kind,
                             observed_at=t, frame_id=frame or "f%s" % t)


def _runtime(tmp_path, observations, camera="cam1", **kwargs):
    adapter = FakeAdapter(camera, observations)
    runtime = ConvergenceRuntime(
        [{"id": camera, "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter, **kwargs)
    return runtime, adapter


def test_runtime_error_history_is_bounded_and_reports_dropped_count(tmp_path):
    runtime, _ = _runtime(tmp_path, [])
    limit = runtime.ERROR_HISTORY_LIMIT
    try:
        for index in range(limit + 5):
            runtime._record_error("cam1", "test", "error-%d" % index)

        status = runtime.status()
        assert len(status["errors"]) == limit
        assert status["errors"][0]["error"] == "error-5"
        assert status["errors"][-1]["error"] == "error-%d" % (limit + 4)
        assert status["error_count_total"] == limit + 5
        assert status["error_history_dropped"] == 5
    finally:
        runtime.stop()


def test_health_reads_only_committed_camera_state(tmp_path):
    runtime, _ = _runtime(tmp_path, [])
    started = threading.Event()
    done = threading.Event()
    result = {}

    def read_health():
        started.set()
        result.update(runtime.health_snapshot())
        done.set()

    reader = threading.Thread(target=read_health)
    try:
        with pytest.raises(ValueError, match="abort"):
            with runtime._project_lock, runtime.store.transaction():
                list(runtime.projector.observe_in_transaction(_obs()))
                reader.start()
                assert started.wait(5)
                assert not done.wait(0.1)
                raise ValueError("abort")
        assert done.wait(5)
        assert result["open_events"] == result["maintenance"]["total_events"] == 0
    finally:
        if reader.ident is not None:
            reader.join(5)
        runtime.stop()


def test_failed_candidate_update_does_not_block_next_camera(tmp_path):
    runtime, _ = _runtime(tmp_path, [], clock=lambda: 1000.0)
    try:
        runtime.store.conn.execute(
            "CREATE TRIGGER reject_hint BEFORE INSERT ON candidate_hints "
            "BEGIN SELECT RAISE(ABORT, 'reject'); END")
        hint = dict(hint_id="h", candidate_ref="c", camera_id="cam1",
                    run_id="r", zone_id="z", rule_ref="rule",
                    first_detected_at=999, observed_at=1000, threshold_s=3)
        detection = SimpleNamespace(candidate_transitions=lambda: [],
                                    due_hints=lambda *a, **kw: [hint])
        runtime._sync_candidate_hints("cam1", detection, "r", 1000, {})
        assert runtime.status()["errors"][-1]["error"] == "IntegrityError"
        assert not runtime.store.conn.in_transaction
        runtime._project_batch([_obs(camera="cam2")])
        event = runtime.store.get_open_event("cam2")
        assert runtime.store.notifications_of(event["event_id"])
    finally:
        runtime.stop()


def test_pure_motion_creates_event_and_initial_notification(tmp_path):
    runtime, _ = _runtime(tmp_path, [[_obs(t=1000.0)]], clock=lambda: 1000.0)
    runtime.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if runtime.status()["open_events"]:
            break
        time.sleep(0.01)
    events = runtime.store.list_open_events()
    assert len(events) == 1
    assert events[0]["camera_id"] == "cam1"
    notifications = runtime.store.notifications_of(events[0]["event_id"])
    assert len(notifications) == 1
    assert notifications[0]["kind"] == "initial_fact"
    assert runtime.stop() == []


def test_retention_write_conflict_does_not_block_detection_writes(tmp_path):
    runtime, _ = _runtime(tmp_path, [], event_retention={"cam1": 1},
                          clock=lambda: 90000.0)
    try:
        store = runtime.store
        for t in (1000.0, 1001.0):
            store.record_observation(_obs(t=t))
        with closing(store.conn.execute("SELECT * FROM observations")) as reader:
            reader.fetchone()
            with EventStore(store.path) as other:
                other.record_observation(_obs(t=1002.0))
            result = runtime.run_maintenance(now=90000.0)
            assert result["errors"] == ["gc:OperationalError"]
            if sys.version_info >= (3, 11):
                assert runtime.status()["maintenance"]["last_gc_sqlite_error"] == (
                    "SQLITE_BUSY_SNAPSHOT")

        runtime._project_batch([_obs(t=1003.0)])
        event = store.get_open_event("cam1")
        assert event is not None
        runtime._handle_detection_outputs(
            "cam1", None, [_obs(t=1004.0, kind="object")], [])
        assert store.latest_observed_at("cam1", "run1") == 1004.0
        assert store.notifications_of(event["event_id"])
    finally:
        runtime.stop()


def test_no_second_writer_and_shutdown_closes_events(tmp_path):
    runtime, _ = _runtime(tmp_path, [[_obs(t=1000.0), _obs(t=1001.0)]])
    runtime.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if runtime.store.list_open_events():
            break
        time.sleep(0.01)
    alive = runtime.stop()
    assert alive == []
    with EventStore(tmp_path / "events.db") as store:
        events = store.conn.execute("SELECT * FROM events").fetchall()
        assert len(events) == 1
        assert events[0]["state"] == "closed"
        assert events[0]["end_reason"] == "shutdown"
        assert store.conn.execute(
            "SELECT COUNT(*) FROM event_observations").fetchone()[0] == 2
        # 没有旧库 event_facts 写入面：新库只有本链自己的表
        tables = {row[0] for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "event_facts" not in tables
        assert "semantic_events" not in tables


def test_idle_event_is_closed_by_periodic_tick(tmp_path):
    """静默画面无新观察时，事件必须由周期 tick 闭合，不能无限 open。"""
    runtime, _ = _runtime(
        tmp_path, [[_obs(t=1000.0)]], quiesce_s=0.2)
    runtime.start()
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if runtime.store.list_open_events():
            break
        time.sleep(0.01)
    event_id = runtime.store.list_open_events()[0]["event_id"]
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        row = runtime.store.get_event(event_id)
        if row["state"] == "closed":
            break
        time.sleep(0.05)
    row = runtime.store.get_event(event_id)
    assert row["state"] == "closed"
    assert row["end_reason"] == "quiesce_timeout"
    runtime.stop()


def test_runtime_opens_source_before_read(tmp_path):
    """回归：真实 CameraSource 必须先 open；否则 _src=None 读帧 AttributeError。"""
    opened = {"open": 0, "read": 0, "closed": 0}

    class Source:
        def __init__(self, *args, **kwargs):
            self.stop_event = None

        def open(self):
            opened["open"] += 1
            return True

        def read(self):
            opened["read"] += 1
            return False, None, None

        def close(self):
            opened["closed"] += 1

    import scam.win11_convergence as conv

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: conv.VusObservationAdapter(
            camera_id=camera["id"], run_id="run1",
            source=Source(), expected_commit=conv.VusObservationAdapter.__init__.__defaults__[0]))
    # 直接验证默认装配路径：替换模块内 CameraSource
    import scam.win11_convergence as module
    original = module._build_source
    module._build_source = lambda camera, stop: Source()
    try:
        runtime = ConvergenceRuntime(
            [{"id": "cam1", "source": "synthetic"}],
            event_db=str(tmp_path / "events2.db"))
        runtime.start()
        assert opened["open"] == 1
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and opened["read"] == 0:
            time.sleep(0.01)
        assert opened["read"] >= 1
        runtime.stop()
        assert opened["closed"] >= 1
    finally:
        module._build_source = original


def test_detection_attaches_objects_without_creating_events(tmp_path):
    """对象观察只能附加；无开放事件时不得创建事件。"""
    from scam.convergence_detection import CameraDetection

    class FrameAdapter(FakeAdapter):
        run_id = "run1"

        def read_frame(self):
            if not self._observations:
                return False, None, [], None
            batch = self._observations.pop(0)
            return True, "frame", list(batch), 1000.0

    class Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.9,
                     "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]

    adapter = FrameAdapter("cam1", [[], []])
    def detection_factory(camera):
        detection = CameraDetection(camera, Detector())
        # This test isolates attachment ownership; confirmation is covered separately.
        detection.step("frame", 999900.0, "run1")
        return detection

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        detection_factory=detection_factory)
    runtime.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if runtime.store.conn.execute(
                "SELECT COUNT(*) FROM observations").fetchone()[0] >= 2:
            break
        time.sleep(0.01)
    assert runtime.store.conn.execute(
        "SELECT COUNT(*) FROM events").fetchone()[0] == 0, \
        "对象观察不得创建事件"
    assert runtime.status()["unassociated_observations"] >= 1
    runtime.stop()


def test_detection_attaches_to_existing_event(tmp_path):
    """有开放事件时对象观察附加到该事件，事件边界不被对象推进。"""
    from scam.convergence_detection import CameraDetection

    class FrameAdapter(FakeAdapter):
        run_id = "run1"

        def read_frame(self):
            if not self._observations:
                return False, None, [], None
            batch = self._observations.pop(0)
            return True, "frame", list(batch), 1000.0

    class Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.9,
                     "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]

    adapter = FrameAdapter("cam1", [[_obs(t=1000.0)],
                                           [_obs(t=1000.0, frame="f2")], []])
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, Detector()))
    runtime.start()
    deadline = time.monotonic() + 3.0
    event_id = None
    while time.monotonic() < deadline:
        rows = runtime.store.list_open_events()
        if rows:
            event_id = rows[0]["event_id"]
            break
        time.sleep(0.01)
    assert event_id
    before = dict(runtime.store.get_event(event_id))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        row = runtime.store.get_event(event_id)
        if "object" in row["kinds_seen"]:
            break
        time.sleep(0.01)
    after = runtime.store.get_event(event_id)
    assert "object" in after["kinds_seen"]
    assert after["t_start"] == before["t_start"]
    assert after["t_last"] == before["t_last"]
    runtime.stop()


def test_contract_failure_aborts_before_any_thread(tmp_path):
    def bad_factory(_camera):
        raise VusContractError("version mismatch")

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"), adapter_factory=bad_factory)
    with pytest.raises(ConvergenceStartupError, match="VUS 观察源合同不符"):
        runtime.start()
    assert runtime._threads == []
    # 启动失败**不得删除事件库**：库是用户数据。合同不符是配置/版本问题，
    # 删库救不回本次启动，却会让用户永久失去已录事件且无法事后取证。
    # 库文件在构造 Runtime 时就已建立（EventStore 在 __init__ 里创建），
    # 这里锁的是"失败路径不销毁它"，而不是"失败后没有文件"。
    assert (tmp_path / "events.db").exists()


def test_empty_camera_list_rejected(tmp_path):
    with pytest.raises(ConvergenceStartupError, match="没有可启动的相机"):
        ConvergenceRuntime([], event_db=str(tmp_path / "e.db"))


def test_default_event_db_is_separate_file(tmp_path):
    legacy = str(tmp_path / "storage" / "scam.db")
    target = default_event_db(legacy)
    assert target != legacy
    assert target.endswith("events-v3.db")


def test_stop_closes_all_events_across_cameras(tmp_path):
    adapters = {
        "cam1": FakeAdapter("cam1", [[_obs(camera="cam1", t=1000.0)]]),
        "cam2": FakeAdapter("cam2", [[_obs(camera="cam2", t=2000.0)]]),
    }
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"},
         {"id": "cam2", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        clock=lambda: 2000.0,
        quiesce_s=1200.0,
        adapter_factory=lambda camera: adapters[camera["id"]])
    runtime.start()
    # 全量并行负载下相机线程可能慢于数秒（实测满负载跑全套时，两路相机建
    # 事件被模型加载与浏览器用例挤到 30 秒之外）；等待窗口放宽，但**不放宽
    # 最终断言**：超时仍失败，并给出可定位的原因（慢 vs 丢事件）。
    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        if runtime.status()["open_events"] == 2:
            break
        time.sleep(0.01)
    open_now = runtime.store.list_open_events()
    assert len(open_now) == 2, (
        "等待超时后只有 %d 个开放事件（相机线程可能未在时限内产出，"
        "或观察被丢弃）" % (len(open_now),))
    assert runtime.stop() == []
    with EventStore(tmp_path / "events.db") as store:
        assert store.list_open_events() == []
        assert store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE end_reason='shutdown'"
        ).fetchone()[0] == 2
