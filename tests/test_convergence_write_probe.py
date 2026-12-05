"""启动前数据目录写入探测：不可写时给出可操作原因。"""

from __future__ import annotations

import json

import pytest

import scam.win11_convergence as conv


def _config(tmp_path):
    path = tmp_path / "venue.json"
    path.write_text(json.dumps({
        "version": "0.3", "cameras": [{
            "id": "cam1", "enabled": True, "source": "synthetic",
            "source_kind": "file", "detector": {"engine": "none"}}]}),
        encoding="utf-8")
    return path


def test_unwritable_data_dir_reports_actionable_reason(tmp_path, monkeypatch, capsys):
    config = _config(tmp_path)
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    target = blocker / "events.db"      # 父路径是文件 → 不可创建
    monkeypatch.setattr(conv, "ConvergenceRuntime", lambda *a, **k: pytest.fail(
        "不可写目录不得进入运行时"))
    code = conv.main(["--config", str(config), "--db", str(target),
                      "--no-workbench", "--seconds", "0.05"])
    # The shared instance lock now probes this directory before runtime startup.
    assert code == 3
    assert '数据目录是否可写' in capsys.readouterr().out


def test_writable_data_dir_passes_probe(tmp_path, monkeypatch):
    config = _config(tmp_path)
    seen = {}

    class FakeRuntime:
        def __init__(self, cameras, *, event_db, **kwargs):
            seen["db"] = event_db

        def start(self):
            return self

        def stop(self):
            return []

        def status(self):
            return {"errors": [], "threads_alive": 0}

    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    target = tmp_path / "ok" / "events.db"
    code = conv.main(["--config", str(config), "--db", str(target),
                      "--no-workbench", "--seconds", "0.05"])
    assert code == 0
    assert seen["db"] == str(target)
    assert not (target.parent / ".write-probe").exists()
