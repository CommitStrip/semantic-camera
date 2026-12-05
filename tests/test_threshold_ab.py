"""检测阈值的端到端影响：只比框数不够，要看事件与描述。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.threshold_ab as ab


def test_counts_missing_db_returns_empty(tmp_path):
    assert ab._counts(tmp_path / "nope.db") == {}


def test_counts_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    counts = ab._counts(db)
    assert counts["events"] == 0
    assert counts["objects"] == 0
    assert counts["evidence"] == {}


def test_cli_requires_video_and_model():
    import pytest
    with pytest.raises(SystemExit):
        ab.main([])


def test_run_records_threshold_used(tmp_path):
    """报告必须记录实际使用的阈值，便于核对是否真的只改了这一项。"""
    report = ab.run(0.31, str(tmp_path / "missing.mp4"),
                    model_path=str(tmp_path), work_dir=tmp_path, seconds=0.1)
    assert report["threshold"] == 0.31
