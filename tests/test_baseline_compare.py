"""基线与候选对照脚本测试：合成输入、报告结构、无视频时拒绝。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.baseline_compare as baseline


def test_missing_video_rejected(tmp_path):
    code = baseline.main(["--video", str(tmp_path / "missing.mp4")])
    assert code == 2


def test_synthetic_video_and_config(tmp_path):
    video = tmp_path / "s.mp4"
    baseline._synthetic_video(video, frames=10)
    assert video.is_file() and video.stat().st_size > 0
    config = tmp_path / "venue.json"
    baseline._write_config(config, video)
    payload = json.loads(config.read_text(encoding="utf-8"))
    assert payload["cameras"][0]["source"] == str(video)
    assert payload["cameras"][0]["detector"]["engine"] == "none"


def test_counts_missing_db_returns_empty(tmp_path):
    assert baseline._counts(str(tmp_path / "nope.db")) == {}
