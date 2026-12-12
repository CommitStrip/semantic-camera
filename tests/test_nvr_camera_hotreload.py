"""相机热加载第一片测试：add_camera / remove_camera（QT 无关）。

合成适配器（可注入 factory）+ 真实 EventProjector/EventStore，不启动
相机或模型。覆盖：移除单相机后线程表/snapshot/健康不含它且另一相机
继续出帧出事件；热加第三台装配齐全；add 失败隔离；remove 不存在 id；
全局 stop 行为零变化回归。
"""

from __future__ import annotations

import threading
import time

import pytest

from scam.event_store import EventStore
from scam.health import HealthRegistry
from scam.nvr_runtime import ConvergenceRuntime
from scam.observation import Observation


class StreamAdapter:
    """合成流适配器：测试线程向队列投喂观察批次，采集线程 read_frame 取用。

    走 read_frame 路径（带 frame/mapped_ts），与真实采集循环同构；
    close() 记录调用，供移除合同断言。
    """

    def __init__(self, camera_id):
        self.camera_id = camera_id
        self.run_id = "run:%s" % camera_id
        self._queue = []
        self._lock = threading.Lock()
        self.closed = False

    def push(self, observation):
        with self._lock:
            self._queue.append(observation)

    def read_frame(self):
        with self._lock:
            if self._queue:
                batch = self._queue.pop(0)
                return True, "frame", list(batch), time.time()
        return False, None, [], None

    def close(self):
        self.closed = True


def _obs(camera, run_id, t=None):
    return Observation.build(
        camera_id=camera, run_id=run_id, kind="motion",
        observed_at=t if t is not None else time.time(),
        frame_id="f-%s-%.6f" % (camera, t if t is not None else time.time()))


def _camera_threads(runtime):
    return [t for t in runtime._threads
            if t.name.startswith("convergence-")]


def _wait_for(predicate, timeout_s=6.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _runtime(tmp_path, camera_ids, *, health_registry=None):
    adapters = {cid: StreamAdapter(cid) for cid in camera_ids}
    runtime = ConvergenceRuntime(
        [{"id": cid, "source": "synthetic"} for cid in camera_ids],
        event_db=str(tmp_path / "events.db"),
        quiesce_s=300.0,
        health_registry=health_registry,
        adapter_factory=lambda camera: adapters[camera["id"]])
    # 把 adapters 挂回运行时外：热加相机时测试向同一张注册表补适配器。
    runtime._test_adapters = adapters
    return runtime


def _open_events(runtime, camera_id):
    return [row for row in runtime.store.list_open_events()
            if row["camera_id"] == camera_id]


def test_remove_camera_stops_thread_and_other_camera_continues(tmp_path):
    health = HealthRegistry(["cam1", "cam2"], str(tmp_path))
    runtime = _runtime(tmp_path, ["cam1", "cam2"], health_registry=health)
    runtime.start()
    try:
        # 两台相机各自产出事件（先喂观察，等事件打开再动刀）。
        runtime._test_adapters["cam1"].push([_obs("cam1", "run:cam1")])
        runtime._test_adapters["cam2"].push([_obs("cam2", "run:cam2")])
        assert _wait_for(lambda: len(_open_events(runtime, "cam1")) == 1)
        assert _wait_for(lambda: len(_open_events(runtime, "cam2")) == 1)
        cam1_event = _open_events(runtime, "cam1")[0]["event_id"]
        cam2_event = _open_events(runtime, "cam2")[0]["event_id"]

        result = runtime.remove_camera("cam1")
        assert result["ok"] is True
        assert result["camera_id"] == "cam1"

        # 线程表少一：cam1 采集线程已退出并摘除，cam2 照旧。
        names = [t.name for t in runtime._threads]
        assert "convergence-cam1" not in names
        assert "convergence-cam2" in names
        assert runtime._test_adapters["cam1"].closed is True
        assert runtime._test_adapters["cam2"].closed is False

        # snapshot / 健康都不再含该相机；另一相机仍在。
        snapshot_ids = {row["camera"]
                        for row in runtime.snapshot()["cameras"]}
        assert snapshot_ids == {"cam2"}
        health_ids = {row["camera"]
                      for row in health.snapshot()["cameras"]}
        assert health_ids == {"cam2"}

        # 语义红线：只闭合该相机的开放事件，别的相机不动。
        assert runtime.store.get_event(cam1_event)["state"] == "closed"
        assert runtime.store.get_event(cam1_event)["end_reason"] == \
            "shutdown"
        assert runtime.store.get_event(cam2_event)["state"] == "open"

        # 另一相机继续出帧/事件：新观察照常推进 cam2 的事件链。
        t_new = time.time()
        runtime._test_adapters["cam2"].push([_obs("cam2", "run:cam2",
                                                  t=t_new)])
        assert _wait_for(lambda: runtime.store.get_event(cam2_event)[
            "t_last"] >= t_new)
        assert runtime.store.get_event(cam2_event)["state"] == "open"

        # 相机集合只剩 cam2（对外只读副本合同）。
        assert [c["id"] for c in runtime.cameras] == ["cam2"]
    finally:
        alive = runtime.stop()
    # 全局 stop 行为零变化：停机线程表干净，cam2 的开放事件照常收口
    # （stop() 会关库，库内断言经新连接读）。
    assert alive == []
    with EventStore(tmp_path / "events.db") as store:
        assert store.list_open_events() == []
        assert store.get_event(cam2_event)["end_reason"] == "shutdown"
        assert store.get_event(cam1_event)["end_reason"] == "shutdown"


def test_add_camera_assembles_and_produces(tmp_path):
    health = HealthRegistry(["cam1"], str(tmp_path))
    runtime = _runtime(tmp_path, ["cam1"], health_registry=health)
    runtime.start()
    try:
        threads_before = len(_camera_threads(runtime))
        # 既有相机先产出事件（与热加相机并存）。
        runtime._test_adapters["cam1"].push([_obs("cam1", "run:cam1")])
        assert _wait_for(lambda: len(_open_events(runtime, "cam1")) == 1)
        # 热加第三台：注册表先补适配器（模拟注入 factory 的可装配性）。
        runtime._test_adapters["cam3"] = StreamAdapter("cam3")
        result = runtime.add_camera({"id": "cam3", "source": "synthetic"})
        assert result == {"ok": True, "camera_id": "cam3",
                          "detection_ready": False}

        # 装配齐：线程 +1、相机集合含新机、健康含新机（watchdog 语义与
        # 既有相机一致——started 喂帧后 snapshot 可见）。
        assert len(_camera_threads(runtime)) == threads_before + 1
        names = [t.name for t in runtime._threads]
        assert "convergence-cam3" in names
        assert [c["id"] for c in runtime.cameras] == ["cam1", "cam3"]
        assert _wait_for(lambda: "cam3" in
                         {row["camera"] for row in
                          health.snapshot()["cameras"]})
        assert {row["camera"]
                for row in runtime.snapshot()["cameras"]} == \
            {"cam1", "cam3"}

        # 热加相机真的在跑：喂观察 → 产出事件。
        runtime._test_adapters["cam3"].push([_obs("cam3", "run:cam3")])
        assert _wait_for(lambda: len(_open_events(runtime, "cam3")) == 1)
    finally:
        alive = runtime.stop()
    assert alive == []
    # 全局停机把热加相机的事件一并收口：热加相机纳入既有停机合同。
    with EventStore(tmp_path / "events.db") as store:
        rows = store.conn.execute(
            "SELECT camera_id, state, end_reason FROM events").fetchall()
    assert {row["camera_id"] for row in rows} == {"cam1", "cam3"}
    assert all(row["state"] == "closed"
               and row["end_reason"] == "shutdown" for row in rows)


def test_add_camera_failure_isolated(tmp_path):
    adapters = {"cam1": StreamAdapter("cam1"),
                "cam2": StreamAdapter("cam2")}

    def factory(camera):
        if camera["id"] == "bad-cam":
            raise RuntimeError("源打开失败")
        return adapters[camera["id"]]

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"},
         {"id": "cam2", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        quiesce_s=300.0,
        adapter_factory=factory)
    runtime.start()
    try:
        adapters["cam1"].push([_obs("cam1", "run:cam1")])
        adapters["cam2"].push([_obs("cam2", "run:cam2")])
        assert _wait_for(lambda: len(_open_events(runtime, "cam1")) == 1
                         and len(_open_events(runtime, "cam2")) == 1)
        threads_before = sorted(t.name for t in runtime._threads)

        # factory 抛错：诚实失败原码，运行时存活、原两相机不受影响。
        result = runtime.add_camera({"id": "bad-cam",
                                     "source": "synthetic"})
        assert result["ok"] is False
        assert result["error"] == "adapter_failed"
        assert result["detail"] == "RuntimeError"

        assert sorted(t.name for t in runtime._threads) == threads_before
        assert [c["id"] for c in runtime.cameras] == ["cam1", "cam2"]
        assert {row["camera"]
                for row in runtime.snapshot()["cameras"]} == \
            {"cam1", "cam2"}
        # 两台原相机继续出帧/事件。
        t_new = time.time()
        adapters["cam1"].push([_obs("cam1", "run:cam1", t=t_new)])
        assert _wait_for(lambda: any(
            row["t_last"] >= t_new
            for row in _open_events(runtime, "cam1")))

        # 重复 id：camera_exists。
        dup = runtime.add_camera({"id": "cam1", "source": "synthetic"})
        assert dup == {"ok": False, "error": "camera_exists"}

        # 失败后运行时仍可正常热加好相机。
        adapters["cam3"] = StreamAdapter("cam3")
        ok = runtime.add_camera({"id": "cam3", "source": "synthetic"})
        assert ok["ok"] is True
    finally:
        alive = runtime.stop()
    assert alive == []
    # 失败相机没留下任何事件痕迹（装配失败发生在 adapter 构造，无采集）。
    with EventStore(tmp_path / "events.db") as store:
        rows = store.conn.execute(
            "SELECT DISTINCT camera_id FROM events").fetchall()
    assert {row["camera_id"] for row in rows} <= {"cam1", "cam2", "cam3"}


def test_remove_camera_unknown_id(tmp_path):
    runtime = _runtime(tmp_path, ["cam1"])
    runtime.start()
    try:
        result = runtime.remove_camera("no-such-cam")
        assert result == {"ok": False, "error": "camera_not_found"}
        # 幂等：移除后再移除同一 id 也是 camera_not_found。
        assert runtime.remove_camera("cam1")["ok"] is True
        again = runtime.remove_camera("cam1")
        assert again == {"ok": False, "error": "camera_not_found"}
    finally:
        alive = runtime.stop()
    assert alive == []


def test_add_remove_contract_guards(tmp_path):
    runtime = _runtime(tmp_path, ["cam1"])
    # 未启动的运行时拒绝热操作（诚实原码，不装半套）。
    assert runtime.add_camera({"id": "camX"}) == \
        {"ok": False, "error": "runtime_stopped"}
    assert runtime.remove_camera("cam1") == \
        {"ok": False, "error": "runtime_stopped"}
    runtime.start()
    try:
        assert runtime.add_camera({"source": "synthetic"}) == \
            {"ok": False, "error": "invalid_camera"}
        # cameras 属性是副本：外部改动不影响运行时。
        snapshot = runtime.cameras
        snapshot.append({"id": "ghost"})
        assert [c["id"] for c in runtime.cameras] == ["cam1"]
    finally:
        alive = runtime.stop()
    assert alive == []
    # 停止后热操作如实拒绝。
    assert runtime.add_camera({"id": "camY"}) == \
        {"ok": False, "error": "runtime_stopped"}
    assert runtime.remove_camera("cam1") == \
        {"ok": False, "error": "runtime_stopped"}


def test_remove_camera_with_detection_drains_and_stops_worker(tmp_path):
    """带检测器的相机移除：检测队列排空、工作者随取消标志退出。"""
    from scam.convergence_detection import CameraDetection

    class Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.9,
                     "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]

    adapters = {"cam1": StreamAdapter("cam1"),
                "cam2": StreamAdapter("cam2")}

    def factory(camera):
        detection = CameraDetection(camera, Detector())
        return detection

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"},
         {"id": "cam2", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        quiesce_s=300.0,
        detection_factory=factory,
        adapter_factory=lambda camera: adapters[camera["id"]])
    runtime.start()
    try:
        t0 = time.time()
        adapters["cam1"].push([_obs("cam1", "run:cam1", t=t0)])
        adapters["cam2"].push([_obs("cam2", "run:cam2", t=t0)])
        assert _wait_for(lambda: len(_open_events(runtime, "cam1")) == 1
                         and len(_open_events(runtime, "cam2")) == 1)
        # 检测队列懒建：有观察投递后，cam1 应有自己的检测工作者。
        assert _wait_for(lambda: "cam1" in runtime._detection_queues)
        result = runtime.remove_camera("cam1")
        assert result["ok"] is True
        assert result.get("detection_drain_timed_out") is None
        # 检测登记已摘除；cam2 不受影响、仍能推进。
        assert "cam1" not in runtime._detection_queues
        assert "cam1" not in runtime._camera_detects
        assert "cam1" not in runtime._detector_states
        t_new = time.time()
        adapters["cam2"].push([_obs("cam2", "run:cam2", t=t_new)])
        assert _wait_for(lambda: any(
            row["t_last"] >= t_new
            for row in _open_events(runtime, "cam2")))
    finally:
        alive = runtime.stop()
    assert alive == []
