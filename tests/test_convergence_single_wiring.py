"""单一装配路径：模型/检测/通知接线只写一处（消除入口漂移）。"""

from __future__ import annotations

import json
import sys

import pytest

import scam.win11_convergence as conv


def _venue(tmp_path, **extra):
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}]}
    payload.update(extra)
    return payload


class FakeRuntime:
    last = None

    def __init__(self, cameras, *, event_db, stop_event=None, **kwargs):
        FakeRuntime.last = kwargs
        self.stop_event = stop_event

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": [], "threads_alive": 0}


def test_build_runtime_forwards_local_model(tmp_path, monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    venue = _venue(tmp_path, l3={"enabled": True, "provider": "local",
                                 "model_path": str(tmp_path / "m")})
    runtime = conv.build_runtime(venue, venue["cameras"],
                                 event_db=str(tmp_path / "e.db"))
    assert runtime is not None
    assert FakeRuntime.last["understanding_provider"] is not None
    assert FakeRuntime.last["understanding_model_ref"].startswith("local:")


def test_build_runtime_without_model_keeps_understanding_off(tmp_path,
                                                             monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    venue = _venue(tmp_path)
    conv.build_runtime(venue, venue["cameras"], event_db=str(tmp_path / "e.db"))
    assert FakeRuntime.last["understanding_provider"] is None


def test_main_uses_shared_builder(tmp_path, monkeypatch):
    """main() 必须走同一装配路径，否则配置模型也不会理解。"""
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    calls = []
    real_build = conv.build_runtime

    def spy(venue, cameras, **kwargs):
        calls.append(kwargs)
        return real_build(venue, cameras, **kwargs)

    monkeypatch.setattr(conv, "build_runtime", spy)
    config = tmp_path / "venue.json"
    config.write_text(json.dumps(_venue(tmp_path)), encoding="utf-8")
    code = conv.main(["--config", str(config), "--db",
                      str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0
    assert len(calls) == 1
