"""本地理解 provider 接线：配置驱动、模型缺失只关闭理解。"""

from __future__ import annotations

import json

import pytest

import scam.win11_convergence as conv


def _config(tmp_path, l3=None):
    cameras = [{"id": "cam1", "enabled": True, "source": "synthetic",
                "source_kind": "file", "detector": {"engine": "none"}}]
    payload = {"version": "0.3", "cameras": cameras}
    if l3 is not None:
        payload["l3"] = l3
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class FakeRuntime:
    last = None

    def __init__(self, cameras, *, event_db, stop_event=None, **kwargs):
        FakeRuntime.last = kwargs
        self.event_db = event_db
        self.stop_event = stop_event

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": [], "threads_alive": 0}


def test_disabled_l3_keeps_understanding_off(tmp_path, monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(tmp_path, {"enabled": False})),
                      "--db", str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0
    assert FakeRuntime.last.get("understanding_provider") is None


def test_enabled_l3_without_model_path_is_rejected(tmp_path, monkeypatch):
    """fail-closed：声明启用本地理解却不给模型路径，配置校验直接拒绝。"""
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(
        tmp_path, {"enabled": True, "provider": "local"})),
        "--db", str(tmp_path / "e.db"), "--no-workbench", "--seconds", "0.05"])
    assert code == 1
    assert FakeRuntime.last is None


def test_model_construction_failure_does_not_block_start(tmp_path,
                                                         monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)

    class Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("model_load_failed")

    import scam.win11_l3_backend as backend
    monkeypatch.setattr(backend, "LocalTransformersL3Backend", Boom)
    code = conv.main(["--config", str(_config(
        tmp_path, {"enabled": True, "provider": "local",
                   "model_path": str(tmp_path / "missing-model")})),
        "--db", str(tmp_path / "e.db"), "--no-workbench", "--seconds", "0.05"])
    assert code == 0
    assert FakeRuntime.last.get("understanding_provider") is None
