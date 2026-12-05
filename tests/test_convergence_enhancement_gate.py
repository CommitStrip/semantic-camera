"""收敛入口的收益裁决：冻结层无证据拒绝启动，旧运行时不受影响。"""

from __future__ import annotations

import json

import pytest

import scam.win11_convergence as conv
from scam.config import validate_venue


def _config(tmp_path, **extra):
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}]}
    payload.update(extra)
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class FakeRuntime:
    def __init__(self, cameras, *, event_db, stop_event=None, **kwargs):
        self.stop_event = stop_event

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": [], "threads_alive": 0}


def test_l2_without_evidence_does_not_block_startup(tmp_path, monkeypatch):
    """第 20 轮契约：无收益证据不阻断启动，只限制正式发布。

    原先 main() 会 return 1，导致“首次运行永远无法积累合法证据”，
    是循环依赖。现在启动照常，由运行时把 L4 挡在正式告警之外。
    """
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(tmp_path, l2={"enabled": True})),
                      "--db", str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0

def test_l2_disabled_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(tmp_path,
                                             l2={"enabled": False})),
                      "--db", str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0


def test_generic_venue_validation_does_not_gate_l2(tmp_path):
    """通用配置校验不因缺少收益证据拒绝，避免误伤旧运行时。"""
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}],
               "l2": {"enabled": True, "repo_path": "x",
                      "checkpoint": "y"}}
    assert validate_venue(payload) == []
