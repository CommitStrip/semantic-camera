"""发行包启动回归：事件库父目录必须自动创建。

真实失败：打包 exe 首次启动时 sqlite3.OperationalError: unable to open
database file——收敛入口没有创建数据目录。源码测试因 tmp_path 已存在而未暴露。
"""

from __future__ import annotations

import json

import scam.win11_convergence as conv


class FakeRuntime:
    def __init__(self, cameras, *, event_db, stop_event=None, **kwargs):
        self.event_db = event_db
        self.stop_event = stop_event
        self.calls = 0

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": [], "threads_alive": 0}


def test_entry_creates_missing_event_db_parent(tmp_path, monkeypatch):
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({
        "version": "0.3", "cameras": [{
            "id": "cam1", "enabled": True, "source": "synthetic",
            "source_kind": "file", "detector": {"engine": "none"}}]}),
        encoding="utf-8")
    target = tmp_path / "new-data" / "nested" / "events.db"
    assert not target.parent.exists()
    monkeypatch.setattr(conv, "ConvergenceRuntime", FakeRuntime)
    code = conv.main(["--config", str(config), "--db", str(target),
                      "--no-workbench", "--seconds", "0.05"])
    assert code == 0
    assert target.parent.is_dir()
