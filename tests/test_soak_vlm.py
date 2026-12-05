"""VLM 浸泡脚本：可导入、缺模型明确拒绝。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.soak_vlm as soak_vlm


def test_counts_missing_db_returns_empty(tmp_path):
    assert soak_vlm._counts(tmp_path / "nope.db") == {}


def test_counts_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    counts = soak_vlm._counts(db)
    assert counts["events"] == 0


def test_missing_model_path_fails_fast(tmp_path):
    """模型目录不存在时必须失败，不得静默跑空。"""
    with pytest.raises(Exception):
        soak_vlm.run_vlm_soak(model_path=str(tmp_path / "nope"),
                              seconds=1.0, sample_s=0.5)


def test_rss_helper_returns_number_or_none():
    value = soak_vlm._rss_mb()
    assert value is None or isinstance(value, float)
