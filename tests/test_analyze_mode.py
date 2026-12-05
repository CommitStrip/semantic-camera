"""文件分析模式：尽快读完、媒体时钟、可重跑去重、读完即收尾。"""

from __future__ import annotations

import os
import time

import cv2
import numpy as np
import pytest

from scam.event_store import EventStore
from scam.source import MediaFileSource
from scam.win11_convergence import (ConvergenceRuntime, analyze_file,
                                    analyze_run_identity,
                                    resolve_media_anchor)


def _video(path, frames=40, fps=10.0, active=(10, 20)):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"),
                             fps, (64, 48))
    for index in range(frames):
        value = 200 if active[0] <= index < active[1] else 10
        writer.write(np.full((48, 64, 3), value, np.uint8))
    writer.release()
    return str(path)


class _Pipeline:
    """亮帧给一条运动观察（替代 VUS 的变化检测，只用于测试装配）。"""

    def process_frame(self, frame, ts):
        if float(frame.mean()) > 100:
            return [{"type": "motion", "t": ts, "motion_ratio": 0.5}]
        return []


def _factory(monkeypatch):
    import scam.vus_runtime as vus_runtime
    monkeypatch.setattr(vus_runtime, "ensure_vus_importable",
                        lambda *a, **k: (None, {"commit": "test"}))
    from scam.vus_adapter import VusObservationAdapter

    def factory(venue, cameras, *, event_db, media_runs, **kwargs):
        def adapter_factory(camera):
            media = media_runs[camera["id"]]
            source = MediaFileSource(media["path"])
            assert source.open()
            return VusObservationAdapter(
                camera_id=camera["id"], run_id=media["run_id"],
                source=source, pipeline=_Pipeline(),
                media_anchor=media["anchor"],
                media_time_kind=media["time_kind"])
        return ConvergenceRuntime(
            cameras, event_db=event_db, adapter_factory=adapter_factory,
            media_runs=media_runs, quiesce_s=kwargs.get("quiesce_s", 30.0),
            merge_gap_s=kwargs.get("merge_gap_s", 10.0),
            stop_event=kwargs.get("stop_event"))
    return factory


def test_media_file_source_reads_once_with_offsets(tmp_path):
    source = MediaFileSource(_video(tmp_path / "a.avi", frames=12))
    assert source.open()
    offsets = []
    while True:
        ok, frame, ts = source.read()
        if not ok:
            break
        offsets.append(ts)
    assert source.exhausted
    assert len(offsets) == 12
    assert offsets[0] == 0.0
    assert offsets[-1] == pytest.approx(1.1, abs=0.05)


def test_analyze_relative_clock_and_completion(tmp_path, monkeypatch):
    video = _video(tmp_path / "clip.avi")
    db = tmp_path / "events-v3.db"
    before = time.time()
    result = analyze_file({"cameras": []}, video, event_db=str(db),
                          runtime_factory=_factory(monkeypatch),
                          quiesce_s=0.5)
    assert result["state"] == "completed"
    assert result["time_kind"] == "media_relative"
    assert result["frames"] == 40
    with EventStore(db) as store:
        run = store.get_run(result["run_id"])
        assert run["state"] == "completed"
        assert run["mode"] == "analyze"
        assert run["start_trusted"] == 0
        assert run["media_anchor"] >= before
        assert run["watermark_offset_s"] == pytest.approx(3.9, abs=0.05)
        rows = store.conn.execute(
            "SELECT observed_at, time_kind, media_offset_s FROM observations"
            " WHERE camera_id=?", (result["camera_id"],)).fetchall()
        assert rows and all(r["time_kind"] == "media_relative" for r in rows)
        for row in rows:
            assert row["observed_at"] == pytest.approx(
                run["media_anchor"] + row["media_offset_s"])
        assert min(r["media_offset_s"] for r in rows) == pytest.approx(1.0)
        events = store.conn.execute(
            "SELECT * FROM events WHERE camera_id=?",
            (result["camera_id"],)).fetchall()
        assert len(events) == 1
        assert events[0]["state"] == "closed"
        # 实时流水位不含媒体时间轴
        assert store.latest_observed_at(result["camera_id"]) is None


def test_rerun_is_deduplicated(tmp_path, monkeypatch):
    video = _video(tmp_path / "clip.avi")
    db = tmp_path / "events-v3.db"
    factory = _factory(monkeypatch)
    first = analyze_file({"cameras": []}, video, event_db=str(db),
                         runtime_factory=factory, quiesce_s=0.5)
    again = analyze_file({"cameras": []}, video, event_db=str(db),
                         runtime_factory=factory, quiesce_s=0.5)
    assert again["state"] == "already_completed"
    assert again["run_id"] == first["run_id"]
    with EventStore(db) as store:
        # 中断后重跑：把运行改回未完成再跑一遍，观察按身份去重。
        store.conn.execute("UPDATE runs SET state='interrupted'"
                           " WHERE run_id=?", (first["run_id"],))
        store.conn.commit()
        count = store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0]
    third = analyze_file({"cameras": []}, video, event_db=str(db),
                         runtime_factory=factory, quiesce_s=0.5)
    assert third["state"] == "completed"
    with EventStore(db) as store:
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0] == count
        assert store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_segment_name_gives_attested_clock(tmp_path, monkeypatch):
    name = "seg_20261113-101500.mp4"
    day = tmp_path / "rec" / "cam1" / "2026-11-13"
    day.mkdir(parents=True)
    video = _video(tmp_path / "clip.avi")
    target = day / name
    os.replace(video, target)
    db = tmp_path / "events-v3.db"
    result = analyze_file({"cameras": []}, str(target), event_db=str(db),
                          runtime_factory=_factory(monkeypatch),
                          quiesce_s=0.5)
    assert result["time_kind"] == "media_attested"
    with EventStore(db) as store:
        run = store.get_run(result["run_id"])
    assert run["start_trusted"] == 1
    assert run["start_source"] == "segment_name"
    assert run["media_anchor"] == time.mktime(
        (2026, 11, 13, 10, 15, 0, 0, 0, -1))


def test_explicit_start_and_previous_run_anchor():
    assert resolve_media_anchor("x.mp4", start_time=1000.0) == (
        1000.0, "media_attested", "explicit")
    previous = {"media_anchor": 5.0, "time_kind": "media_relative",
                "start_source": "analysis_start"}
    assert resolve_media_anchor("x.mp4", start_time=1000.0,
                                existing_run=previous) == (
        5.0, "media_relative", "analysis_start")
    anchor, kind, source = resolve_media_anchor("x.mp4", clock=lambda: 42.0)
    assert (anchor, kind, source) == (42.0, "media_relative",
                                      "analysis_start")


def test_identity_changes_with_file_content(tmp_path):
    path = tmp_path / "v.avi"
    path.write_bytes(b"abc")
    first = analyze_run_identity(path)
    assert first == analyze_run_identity(path)
    path.write_bytes(b"abcd")
    assert analyze_run_identity(path)["run_id"] != first["run_id"]
    assert first["camera_id"].startswith("file-")


def test_unknown_template_camera_rejected(tmp_path):
    from scam.win11_convergence import ConvergenceStartupError
    video = tmp_path / "v.avi"
    video.write_bytes(b"x")
    with pytest.raises(ConvergenceStartupError):
        analyze_file({"cameras": [{"id": "cam1"}]}, str(video),
                     event_db=str(tmp_path / "e.db"), camera_id="nope")


def test_live_runtime_leaves_running_analysis_open(tmp_path):
    """实时值守启动时不得把正在进行的文件分析事件当遗留收口。"""
    from scam.event_projector import EventProjector
    from scam.observation import Observation
    db = tmp_path / "events-v3.db"
    with EventStore(db) as store:
        store.begin_run("analyze:x", "file-x", mode="analyze",
                        time_kind="media_relative", media_anchor=100.0)
        EventProjector(store).observe(Observation.build(
            camera_id="file-x", run_id="analyze:x", kind="motion",
            observed_at=101.0, frame_id="f1", time_kind="media_relative",
            media_offset_s=1.0))
        EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r", kind="motion",
            observed_at=101.0, frame_id="f1"))
        EventProjector(store).observe(Observation.build(
            camera_id="gone", run_id="r", kind="motion",
            observed_at=101.0, frame_id="f1"))
    runtime = ConvergenceRuntime([{"id": "cam1", "source": "x"}],
                                 event_db=str(db),
                                 adapter_factory=lambda c: None)
    try:
        open_cameras = {row["camera_id"]
                        for row in runtime.store.list_open_events()}
        assert open_cameras == {"file-x"}
        assert runtime.recovered_open_events == 2
    finally:
        runtime.store.close()
