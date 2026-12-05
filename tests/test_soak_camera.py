"""真实摄像头浸泡脚本：可导入、缺相机明确拒绝。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.soak_camera as soak_camera


def test_missing_config_file(tmp_path):
    code = soak_camera.main(["--config", str(tmp_path / "nope.json")])
    assert code != 0


def test_no_enabled_camera(tmp_path):
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"version": "0.3", "cameras": []}),
                      encoding="utf-8")
    assert soak_camera.main(["--config", str(config)]) == 2


def test_unknown_camera_id(tmp_path):
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic"}]}),
        encoding="utf-8")
    assert soak_camera.main(["--config", str(config),
                             "--camera", "nope"]) == 2


def test_counts_missing_db_returns_empty(tmp_path):
    assert soak_camera._counts(str(tmp_path / "nope.db")) == {}


def test_counts_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    counts = soak_camera._counts(str(db))
    assert counts["events"] == 0
    assert counts["observations"] == 0
