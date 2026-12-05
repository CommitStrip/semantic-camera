"""配置文件里的 file_mode：watch 照常值守，analyze 读完一遍即收尾。"""

from __future__ import annotations

import json
import threading

import pytest

from scam.config import validate_venue
from scam.win11_convergence import (analyze_cameras, analyze_configured,
                                    main)


def _venue(**camera):
    base = {"id": "clip1", "source": "D:/videos/a.mp4", "source_kind": "file",
            "detector": {"engine": "none"}}
    base.update(camera)
    return {"cameras": [base]}


@pytest.mark.parametrize("camera", [
    {"file_mode": "watch"},
    {"file_mode": "analyze"},
    {"file_mode": "analyze", "file_start_time": "2026-11-13 10:00:00"},
    {"file_mode": "analyze", "file_start_time": "1794550000"},
])
def test_valid_file_mode_passes(camera):
    errors = validate_venue(_venue(**camera))
    assert not [e for e in errors if "file_" in e], errors


@pytest.mark.parametrize("camera, message", [
    ({"file_mode": "replay"}, "file_mode 必须为 watch|analyze"),
    ({"file_mode": "analyze", "source": "rtsp://cam/stream",
      "source_kind": "rtsp"}, "只适用于视频文件源"),
    ({"file_mode": "analyze", "file_start_time": "昨天"}, "file_start_time"),
    ({"file_start_time": "2026-11-13 10:00:00"}, "只在 file_mode=analyze"),
])
def test_invalid_file_mode_rejected(camera, message):
    errors = validate_venue(_venue(**camera))
    assert any(message in e for e in errors), errors


def test_analyze_cameras_picks_only_enabled_analyze():
    venue = {"cameras": [
        {"id": "a", "source": "a.mp4", "file_mode": "analyze"},
        {"id": "b", "source": "b.mp4", "file_mode": "watch"},
        {"id": "c", "source": "c.mp4", "file_mode": "analyze",
         "enabled": False},
        {"id": "d", "source": "rtsp://x"}]}
    assert [c["id"] for c in analyze_cameras(venue)] == ["a"]


def test_analyze_configured_passes_template_and_start_time(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    calls = []

    def fake_analyze(venue, path, **kwargs):
        calls.append((path, kwargs["camera_id"], kwargs["start_time"]))
        return {"state": "completed", "run_id": "analyze:1"}

    cameras = [{"id": "clip1", "source": str(video),
                "file_start_time": "1794550000"},
               {"id": "clip2", "source": str(tmp_path / "missing.mp4")}]
    results = analyze_configured({"cameras": cameras}, cameras,
                                 event_db=str(tmp_path / "e.db"),
                                 analyze=fake_analyze)
    assert calls == [(str(video), "clip1", 1794550000.0)]
    assert [r["state"] for r in results] == ["completed", "failed"]
    assert results[1]["config_camera"] == "clip2"


def test_analyze_configured_stops_when_asked(tmp_path):
    stop = threading.Event()
    stop.set()
    results = analyze_configured(
        {}, [{"id": "a", "source": "a.mp4"}], event_db="x", stop_event=stop,
        analyze=lambda *a, **k: pytest.fail("不应再分析"))
    assert results == []


def test_main_with_only_analyze_cameras_runs_files_and_exits(tmp_path,
                                                            monkeypatch):
    """只有 analyze 相机时：逐个分析后退出，不起实时运行时与工作台。"""
    import scam.win11_convergence as conv
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"cameras": [
        {"id": "clip1", "source": str(video), "source_kind": "file",
         "file_mode": "analyze", "detector": {"engine": "none"}}]}), encoding="utf-8")
    seen = []
    monkeypatch.setattr(conv, "analyze_file",
                        lambda venue, path, **kw: seen.append(path)
                        or {"state": "completed", "run_id": "analyze:x"})
    monkeypatch.setattr(conv, "build_runtime",
                        lambda *a, **k: pytest.fail("不应起实时运行时"))
    code = main(["--config", str(config), "--db", str(tmp_path / "e.db"),
                 "--no-workbench"])
    assert code == 0
    assert seen == [str(video)]
