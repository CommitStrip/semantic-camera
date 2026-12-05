"""阶段 3 验收驱动测试：无安装包时拒绝、输入生成、报告结构。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.stage3_acceptance as stage3


def test_missing_setup_rejected(tmp_path):
    code = stage3.main(["--setup", str(tmp_path / "missing.exe")])
    assert code == 2


def test_prepare_inputs_creates_config_and_video(tmp_path):
    config, event_db = stage3._prepare_inputs(tmp_path)
    assert config.is_file()
    payload = json.loads(config.read_text(encoding="utf-8"))
    camera = payload["cameras"][0]
    assert camera["source_kind"] == "file"
    assert camera["detector"]["engine"] == "none"
    assert Path(camera["source"]).is_file()
    assert str(event_db).endswith("events.db")


def test_count_events_missing_returns_none(tmp_path):
    assert stage3._count_events(str(tmp_path / "nope.db")) is None


def test_count_events_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "events.db"
    with EventStore(db):
        pass
    counts = stage3._count_events(str(db))
    assert counts["events"] == 0
    assert counts["observations"] == 0


def test_emit_writes_json(tmp_path):
    out = tmp_path / "report.json"
    stage3._emit({"ok": True}, str(out))
    assert json.loads(out.read_text(encoding="utf-8"))["ok"] is True
