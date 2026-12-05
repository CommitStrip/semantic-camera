"""收敛运行时通知接线：配置 notify 段才启动，未配置零开销。"""

from __future__ import annotations

import json

import scam.win11_convergence as conv


def _config(tmp_path, notify=None):
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}]}
    if notify is not None:
        payload["notify"] = notify
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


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


def test_no_notify_section_passes_none(tmp_path, monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(_config(tmp_path)),
                      "--db", str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0
    assert FakeRuntime.last.get("notify_cfg") is None


def test_notify_section_is_forwarded(tmp_path, monkeypatch):
    FakeRuntime.last = None
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    notify = {"webhook": {"url": "http://127.0.0.1:9/hook"}}
    code = conv.main(["--config", str(_config(tmp_path, notify)),
                      "--db", str(tmp_path / "e.db"), "--no-workbench",
                      "--seconds", "0.05"])
    assert code == 0
    assert FakeRuntime.last["notify_cfg"] == notify
