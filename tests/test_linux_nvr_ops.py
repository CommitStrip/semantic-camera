"""Linux NVR 运维接线（本轮）：默认链看门狗 / 旧库零宽限恢复 / Linux 帮助。

证据档位：隔离配置、隔离库、受控 runtime（stub / 注入 adapter）。不是真机
RTSP、systemd、24h、理解质量或真实 VUS 证据。

- A：默认链常驻（linux_nvr.main → nvr_runtime.main，edition=linux-nvr）
  把 HealthRegistry 挂到工作台状态，/api/health 附加 watchdog/resources；
  采集线程把真实帧事实喂给看门狗（共享 main 无条件启用）。
- C：默认链启动按 Linux 合同零宽限收口旧库（./storage/scam.db）四层开放
  记录；收敛链自己的 events 表由运行时启动恢复以 crash_recovery 收口。
- D：--help 在包装层给出 Linux NVR 说明（包装层自有文本）。

登记（2026-11-30，平台收敛阶段 1）：已退役平台分支的对照用例随共享
main 收紧为 edition 严格占位（只接受 None/"linux-nvr"）并改为看门狗无条件
启用而移除。
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
import time

import numpy as np
import pytest

import scam.nvr_runtime as convergence_module
from scam.db import connect, init_schema, open_event_fact, open_review_segment, \
    open_semantic_event, open_tracked_object
from scam.event_store import EventStore
from scam.health import HealthRegistry
from scam.linux_nvr import _recover_legacy_db_zero_grace, main as linux_nvr_main
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime


def _venue(camera_id="gate"):
    """无规则、无人物检测器；显式关闭缓存复用，避免测试外写。"""
    return {
        "version": "0.3",
        "cameras": [{
            "id": camera_id,
            "enabled": True,
            "source": "unused",
            "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}],
        }],
        "l3": {"enabled": False,
               "confirmation": {"cache_reuse_enabled": False}},
        "enhancement": {"enabled": False},
    }


class _StubRuntime:
    """受控 runtime：只提供共享 main 常驻段需要的面。"""

    def __init__(self):
        self.stop_event = threading.Event()

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": []}

    def snapshot(self):
        return {"cameras": []}


# ---------- A：默认链常驻 → /api/health 附加 watchdog/resources ----------

def _run_chain_and_query_health(tmp_path, monkeypatch, entry):
    """起常驻（runtime 被替换成受控桩），返回 (状态码, /api/health, 捕获)。"""
    seen = {}

    def fake_build_runtime(venue, cameras, *, event_db, health_registry=None,
                           **kwargs):
        seen["cameras"] = [c["id"] for c in cameras]
        seen["health_registry"] = health_registry
        return _StubRuntime()

    monkeypatch.setattr(convergence_module, "build_runtime",
                        fake_build_runtime)

    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps(_venue(), ensure_ascii=False),
                   encoding="utf-8")
    db_path = tmp_path / "storage" / "events-v3.db"
    db_path.parent.mkdir(exist_ok=True)

    stop_event = threading.Event()
    holder = {}

    def hook(event, **fields):
        if event == "http_ready":
            holder["port"] = fields.get("port")

    def runner():
        holder["rc"] = entry(cfg, db_path, stop_event, hook)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and "port" not in holder:
        time.sleep(0.1)
    assert "port" in holder, "30s 内工作台未就绪"
    try:
        conn = http.client.HTTPConnection("127.0.0.1", holder["port"],
                                          timeout=5.0)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        status = resp.status
        conn.close()
    finally:
        stop_event.set()
        thread.join(timeout=20.0)
    assert not thread.is_alive(), "stop_event 置位后常驻未退出"
    return status, body, seen


def test_default_chain_resident_health_has_linux_watchdog(tmp_path, monkeypatch):
    status, body, seen = _run_chain_and_query_health(
        tmp_path, monkeypatch,
        lambda cfg, db, stop_event, hook: linux_nvr_main(
            ["--config", str(cfg), "--db", str(db), "--port", "0"],
            stop_event=stop_event, lifecycle_hook=hook))

    assert status == 200
    assert seen["cameras"] == ["gate"]
    assert isinstance(seen["health_registry"], HealthRegistry)
    # 与 tests/test_linux_health_api.py 同一合同：watchdog + resources 附加
    watchdog = body["watchdog"]
    assert watchdog["count"] == 1
    assert watchdog["cameras"][0]["camera"] == "gate"
    for key in ("sampled_at", "cpu_percent", "rss_bytes", "threads",
                "open_fds", "disk"):
        assert key in body["resources"]


# ---------- A：采集线程把真实帧事实喂给看门狗 ----------

def test_convergence_runtime_feeds_watchdog_truth(tmp_path):
    registry = HealthRegistry(["gate"], str(tmp_path))

    class _Adapter:
        """受控合成源：持续出亮帧 + 运动观察（隔离验收，非真实相机/VUS）。"""

        camera_id = "gate"
        run_id = "run:gate:watchdog-stub"

        def __init__(self):
            self._n = 0

        def read_frame(self):
            self._n += 1
            time.sleep(0.02)
            frame = np.full((360, 640, 3), 200, np.uint8)
            ts = time.time()
            observation = Observation.build(
                camera_id="gate", run_id=self.run_id, kind="motion",
                observed_at=ts, time_kind="host_receive",
                payload={"motion_ratio": 0.5})
            return True, frame, [observation], ts

        def close(self):
            pass

    venue_camera = _venue()["cameras"][0]
    runtime = ConvergenceRuntime(
        [venue_camera], event_db=str(tmp_path / "events-v3.db"),
        adapter_factory=lambda camera: _Adapter(),
        health_registry=registry,
        understanding_provider=None).start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = registry.camera("gate").snapshot()
            if snap["frames"] >= 3:
                break
            time.sleep(0.05)
        assert snap["frames"] >= 3, "看门狗没有收到采集帧事实"
        assert snap["state"] == "online"
        assert snap["timestamp_kind"] == "unknown"
        assert snap["last_source_ts"] is not None
    finally:
        runtime.stop()
    assert registry.camera("gate").snapshot()["state"] == "stopped"


def test_adapter_failure_feeds_watchdog_read_failure(tmp_path):
    registry = HealthRegistry(["gate"], str(tmp_path))

    class _BrokenAdapter:
        camera_id = "gate"
        run_id = "run:gate:broken-stub"

        def read_frame(self):
            raise RuntimeError("source exploded")

        def close(self):
            pass

    venue_camera = _venue()["cameras"][0]
    runtime = ConvergenceRuntime(
        [venue_camera], event_db=str(tmp_path / "events-v3.db"),
        adapter_factory=lambda camera: _BrokenAdapter(),
        health_registry=registry).start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snap = registry.camera("gate").snapshot()
            if snap["read_failures"] >= 1:
                break
            time.sleep(0.05)
        assert snap["read_failures"] >= 1, "读失败没有进看门狗"
        assert snap["state"] == "recovering"
        assert snap["last_error"] == "source exploded"
    finally:
        runtime.stop()


# ---------- C：默认链启动零宽限收口旧库 + 收敛链 events 启动恢复 ----------

def _seed_legacy_db(path):
    conn = connect(str(path))
    init_schema(conn)
    old = time.time() - 600.0
    open_tracked_object(conn, object_id="front:old:track:1", camera="front",
                        t_start=old, cls="person")
    open_review_segment(conn, review_id="front:old:review", camera="front",
                        t_start=old)
    open_semantic_event(conn, semantic_event_id="front:old:sem",
                        camera="front", review_id="front:old:review",
                        object_id="front:old:track:1", t_start=old,
                        template="enter-dwell")
    open_event_fact(conn, event_id="front:old:fact", camera="front",
                    object_id="front:old:track:1", t_start=old, cls="person")
    conn.close()
    return {"tracked_objects": "front:old:track:1",
            "review_segments": "front:old:review",
            "semantic_events": "front:old:sem",
            "event_facts": "front:old:fact"}


def test_legacy_zero_grace_recovery_closes_all_layers(tmp_path):
    """隔离旧库：零宽限恢复按最后活动闭合四层开放记录，不删除行。"""
    db_path = tmp_path / "scam.db"
    keys = _seed_legacy_db(db_path)
    counts = _recover_legacy_db_zero_grace(str(db_path))
    assert counts is not None and sum(counts.values()) == 4, counts

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = {
            "tracked_objects": conn.execute(
                "SELECT object_id, t_start, t_last, t_end, end_reason"
                " FROM tracked_objects").fetchall(),
            "review_segments": conn.execute(
                "SELECT review_id, t_start, t_last, t_end, end_reason"
                " FROM review_segments").fetchall(),
            "semantic_events": conn.execute(
                "SELECT semantic_event_id, t_start, t_last, t_end,"
                " end_reason, state FROM semantic_events").fetchall(),
            "event_facts": conn.execute(
                "SELECT event_id, t_start, t_last, t_end, end_reason, state"
                " FROM event_facts").fetchall(),
        }
    finally:
        conn.close()
    for table, pk in (("tracked_objects", "object_id"),
                      ("review_segments", "review_id"),
                      ("semantic_events", "semantic_event_id"),
                      ("event_facts", "event_id")):
        assert len(rows[table]) == 1, f"{table} 行被删除"
        row = rows[table][0]
        assert row[pk] == keys[table]
        assert row["end_reason"] == "recovered_after_restart"
        # Linux 合同：结束时刻=最后真实活动，不伪造崩溃后的活动。
        assert row["t_end"] == row["t_last"]
        assert row["t_end"] >= row["t_start"]
    conn2 = sqlite3.connect(str(db_path))
    try:
        for table in ("semantic_events", "event_facts"):
            assert conn2.execute(
                f"SELECT state FROM {table}").fetchone()[0] == "closed"
    finally:
        conn2.close()


def test_missing_legacy_db_is_noop():
    assert _recover_legacy_db_zero_grace(
        "/nonexistent-dir-ops-slice/scam.db") is None


def test_default_chain_startup_closes_both_stores(tmp_path, monkeypatch):
    """经默认入口启动（受控 runtime）：旧库零宽限收口 + events crash_recovery。

    旧库走产品默认相对路径 ./storage/scam.db（monkeypatch.chdir 隔离）；
    事件库的开放事件由 ConvergenceRuntime 启动恢复闭合。
    """
    storage = tmp_path / "storage"
    storage.mkdir()
    legacy_db = storage / "scam.db"
    _seed_legacy_db(legacy_db)
    events_db = storage / "events-v3.db"
    with EventStore(str(events_db)) as store:
        assert store.open_event(
            "ev-open-1", "gate", "run:gate:leftover",
            "obs-leftover-1", time.time() - 120.0)

    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps(_venue(), ensure_ascii=False),
                   encoding="utf-8")

    class _QuietAdapter:
        camera_id = "gate"
        run_id = "run:gate:quiet-stub"

        def read_frame(self):
            time.sleep(0.05)
            frame = np.full((360, 640, 3), 10, np.uint8)
            ts = time.time()
            return True, frame, [], ts

        def close(self):
            pass

    def factory(venue, cameras, *, event_db, media_runs, **kwargs):
        return ConvergenceRuntime(
            cameras, event_db=event_db,
            adapter_factory=lambda camera: _QuietAdapter(),
            media_runs=media_runs, stop_event=kwargs.get("stop_event"),
            merge_gap_s=kwargs.get("merge_gap_s", 10.0),
            quiesce_s=kwargs.get("quiesce_s", 30.0))

    stop_event = threading.Event()
    stop_event.set()  # 启动即请求停机：只验证启动路径上的恢复行为
    monkeypatch.chdir(tmp_path)
    rc = linux_nvr_main(["--config", str(cfg), "--db", str(events_db)],
                        stop_event=stop_event, runtime_factory=factory)
    assert rc == 0

    conn = sqlite3.connect(str(legacy_db))
    conn.row_factory = sqlite3.Row
    try:
        for table in ("tracked_objects", "review_segments",
                      "semantic_events", "event_facts"):
            open_rows = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE t_end IS NULL"
            ).fetchone()[0]
            assert open_rows == 0, f"{table} 仍有开放记录"
            recovered = conn.execute(
                f"SELECT COUNT(*) FROM {table}"
                " WHERE end_reason='recovered_after_restart'"
            ).fetchone()[0]
            assert recovered == 1, f"{table} 缺少零宽限恢复标记"
    finally:
        conn.close()

    with EventStore(str(events_db)) as store:
        event = store.get_event("ev-open-1")
    assert event is not None and event["state"] == "closed"
    assert event["end_reason"] == "crash_recovery"
    assert event["t_end"] == pytest.approx(event["t_last"])


# ---------- D：--help 是 Linux NVR 的 ----------

def test_default_help_is_linux_convergence_chain(capsys):
    rc = linux_nvr_main(["--help"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Linux NVR" in out
    assert "events-v3.db" in out
    assert "--legacy" in out


def test_short_help_flag_uses_linux_text_too(capsys):
    rc = linux_nvr_main(["-h"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Linux NVR" in out


def test_legacy_help_still_reaches_old_runtime(monkeypatch, capsys):
    seen = {}

    def fake_nvr(argv=None, *, edition=None, stop_event=None,
                 lifecycle_hook=None):
        seen["argv"] = list(argv)
        seen["edition"] = edition
        return 0

    monkeypatch.setattr("scam.nvr.main", fake_nvr)
    rc = linux_nvr_main(["--legacy", "--help"])
    out = capsys.readouterr().out
    assert rc == 0
    assert seen["edition"] == "linux-nvr"
    assert "--help" in seen["argv"]
    assert "Linux NVR" not in out, "--legacy 下的帮助应来自旧运行时"
