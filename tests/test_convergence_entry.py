"""收敛入口契约测试：默认走收敛链，--legacy 仅对照，工作台只读新库。"""

from __future__ import annotations

import json
import time

import pytest

import scam.win11_convergence as conv


@pytest.fixture(autouse=True)
def _isolated_app_data(tmp_path, monkeypatch):
    """入口会打开默认数据目录下的旧库（区域、工作台）；测试必须指向临时
    目录，绝不能碰用户真实的 %LOCALAPPDATA%\\semantic-camera。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))


def _config(tmp_path):
    path = tmp_path / "venue.json"
    path.write_text(json.dumps({
        "version": "0.3", "venue": "test",
        "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic",
                     "source_kind": "file",
                     "detector": {"engine": "none"}}]}), encoding="utf-8")
    return path


class FakeRuntime:
    created = []

    def __init__(self, cameras, *, event_db, stop_event=None, **kwargs):
        self.cameras = cameras
        self.event_db = event_db
        self.stop_event = stop_event
        FakeRuntime.created.append(self)

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": [], "threads_alive": 0}


def test_default_entry_uses_convergence_runtime(tmp_path, monkeypatch):
    FakeRuntime.created = []
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(tmp_path)),
                      "--db", str(tmp_path / "events.db"),
                      "--no-workbench", "--seconds", "0.1"])
    assert code == 0
    assert len(FakeRuntime.created) == 1
    assert FakeRuntime.created[0].event_db == str(tmp_path / "events.db")


def test_legacy_flag_routes_to_old_runtime(tmp_path, monkeypatch):
    import scam.nvr as nvr

    seen = {}

    def fake_legacy(argv, *, edition=None):
        seen["argv"] = list(argv)
        seen["edition"] = edition
        return 0

    monkeypatch.setattr(nvr, "main", fake_legacy)
    code = conv.main(["--config", str(_config(tmp_path)), "--legacy"])
    assert code == 0
    assert seen["edition"] == "win11"
    assert "--legacy" in seen["argv"]


def test_missing_config_returns_error(tmp_path):
    code = conv.main(["--config", str(tmp_path / "missing.json"),
                      "--no-workbench", "--seconds", "0.1"])
    assert code in (1, 2)


def test_workbench_reads_convergence_db(tmp_path, monkeypatch):
    FakeRuntime.created = []
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    seen = {}

    class FakeState:
        def __init__(self, db_path, **kwargs):
            # 接受额外关键字（如 config_path）：入口会传入，
            # 假状态类只需忽略它们，不影响本测试关心的桥接行为。
            self.db_path = db_path
            self.config_path = kwargs.get("config_path")
            self.convergence_db = None
            seen["state"] = self

    class FakeServer:
        def __init__(self, state, host, port, habituation=None, bus=None):
            self.server_port = port
            seen["state"] = state
            seen["habituation"] = habituation
            seen["bus"] = bus

        def serve_forever(self):
            pass

        def shutdown(self):
            pass

        def server_close(self):
            pass

    import scam.server as server_mod
    monkeypatch.setattr(server_mod, "WorkbenchState", FakeState)
    monkeypatch.setattr(server_mod, "WorkbenchServer", FakeServer)
    db = str(tmp_path / "events.db")
    code = conv.main(["--config", str(_config(tmp_path)), "--db", db,
                      "--seconds", "0.1"])
    assert code == 0
    assert seen["state"].convergence_db == db
