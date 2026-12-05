"""长稳浸泡：线程不泄漏、库完好、停止后无残留。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.soak as soak


def test_db_ok_reports_missing(tmp_path):
    assert soak._db_ok(str(tmp_path / "nope.db"))["ok"] is False


def test_db_ok_reads_schema(tmp_path):
    from scam.event_store import EventStore
    db = tmp_path / "e.db"
    with EventStore(db):
        pass
    state = soak._db_ok(str(db))
    assert state["ok"] is True
    assert state["user_version"] >= 4
    assert state["counts"]["events"] == 0


def test_short_soak_reports_no_thread_leak(tmp_path):
    """短浸泡：线程数不得增长，停止后不得残留，库必须完好。"""
    report = soak.run_soak(seconds=6.0, sample_s=2.0, interval_s=0.02,
                           work_dir=tmp_path)
    assert report["db"]["ok"] is True
    assert report["threads_alive_after_stop"] == []
    assert report["threads_end"] <= report["threads_start"], report["samples"]
    assert report["samples"], "必须采集到样本"
    assert report["ok"] is True, report


def test_soak_records_events(tmp_path):
    report = soak.run_soak(seconds=4.0, sample_s=2.0, interval_s=0.02,
                           work_dir=tmp_path)
    assert report["db"]["counts"]["events"] >= 1
    assert report["db"]["counts"]["observations"] >= 1
