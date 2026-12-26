"""自动建立环境基线：库表自举与画面来源回退。"""

from __future__ import annotations

import sqlite3
import time

import pytest

from scam.win11_convergence import _auto_establish_baselines


def _init_legacy_db(path):
    from scam.db import connect, init_schema
    conn = connect(str(path))
    try:
        init_schema(conn)
    finally:
        conn.close()


class _FakeRuntime:
    def __init__(self, db_path):
        self.baseline_db_path = str(db_path)


class _FakeServer:
    def __init__(self, result=("ok", {"v": 1})):
        self.monitors = {}
        self.calls = []
        self._result = result

    def establish_environment_baseline(self, camera_id, **_kwargs):
        self.calls.append(camera_id)
        return self._result


def _wait(timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.05)


def test_bootstrap_creates_missing_tables(tmp_path):
    """旧库不存在时必须先建表，否则查询会静默失败、基线永远建不起来。"""
    legacy = tmp_path / "legacy.db"
    assert not legacy.exists()
    server = _FakeServer()
    _auto_establish_baselines(server, _FakeRuntime(legacy),
                              [{"id": "cam"}], wait_s=0.1)
    _wait()
    # 表已建好，且确实尝试了建立基线。
    conn = sqlite3.connect(str(legacy))
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "meta" in tables
    assert "environment_baselines" in tables
    assert server.calls == ["cam"]


def test_ready_baseline_is_never_overwritten(tmp_path):
    """已有有效基线时不得重新建立（绝不覆盖既有版本）。"""
    legacy = tmp_path / "legacy.db"
    _init_legacy_db(legacy)
    from scam.db import connect, establish_environment_baseline
    conn = connect(str(legacy))
    try:
        establish_environment_baseline(
            conn, camera="cam", baseline_id="b1",
            established_at=time.time(), established_via="first-use",
            scene_summary="existing", machine_state="ok", profile={},
            model_id="m", config_fingerprint="f")
    finally:
        conn.close()
    server = _FakeServer()
    _auto_establish_baselines(server, _FakeRuntime(legacy),
                              [{"id": "cam"}], wait_s=0.1)
    _wait()
    assert server.calls == [], "已就绪的基线被重复建立"


def test_missing_camera_is_established(tmp_path):
    """基线就绪的是别的相机时，缺基线的相机仍要建立。"""
    legacy = tmp_path / "legacy.db"
    _init_legacy_db(legacy)
    from scam.db import connect, establish_environment_baseline
    conn = connect(str(legacy))
    try:
        establish_environment_baseline(
            conn, camera="other", baseline_id="b1",
            established_at=time.time(), established_via="first-use",
            scene_summary="existing", machine_state="ok", profile={},
            model_id="m", config_fingerprint="f")
    finally:
        conn.close()
    server = _FakeServer()
    _auto_establish_baselines(server, _FakeRuntime(legacy),
                              [{"id": "cam"}], wait_s=0.1)
    _wait()
    assert server.calls == ["cam"]


def test_no_baseline_db_is_noop(tmp_path):
    """没接线基线库时不应崩溃、也不应调用建立。"""
    class _NoDb:
        baseline_db_path = None

    server = _FakeServer()
    _auto_establish_baselines(server, _NoDb(), [{"id": "cam"}], wait_s=0.1)
    _wait(1.0)
    assert server.calls == []


def test_baseline_frame_falls_back_to_runtime(tmp_path):
    """monitors 为空时必须回退到收敛运行时的最新画面。"""
    from scam.server import WorkbenchState

    class _Frame:
        shape = (360, 640, 3)

    class _Runtime:
        def latest_frame(self, camera_id):
            return _Frame()

    state = WorkbenchState(str(tmp_path / "scam.db"))
    state.runtime = _Runtime()
    # monitors 是空的（实测从没被填充过）。
    assert state.monitors == {}
    assert state._baseline_frame("cam") is not None


def test_baseline_frame_none_when_unavailable(tmp_path):
    """没有任何画面来源时如实返回 None，不伪造。"""
    from scam.server import WorkbenchState
    state = WorkbenchState(str(tmp_path / "scam.db"))
    assert state._baseline_frame("cam") is None


def test_state_writes_baseline_to_baseline_db_not_event_db(tmp_path):
    """收敛模式下事件库没有 meta 表；基线失败记录必须写进 baseline_db 而不是抛 OperationalError。"""
    import numpy as np

    from scam.server_state import WorkbenchState

    event_db = tmp_path / "events-v3.db"
    sqlite3.connect(str(event_db)).execute("CREATE TABLE events(id TEXT)").connection.close()
    baseline_db = tmp_path / "scam.db"
    _init_legacy_db(baseline_db)
    state = WorkbenchState(str(event_db))
    state.baseline_db = str(baseline_db)
    state.cameras = lambda: [{"id": "cam"}]
    state._baseline_frame = lambda _cid: np.zeros((48, 64, 3), np.uint8)
    result, _payload = state.establish_environment_baseline("cam")
    assert result == "unavailable"
    assert state.environment_baseline("cam")["state"] != "ready"
