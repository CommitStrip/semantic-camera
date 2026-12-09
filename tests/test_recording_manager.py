"""旧链路分段录像管理：ffmpeg 缺失只降级，健康接口可见原因。"""

from __future__ import annotations

import importlib.util

from scam.recorder import RecordingManager


def test_missing_ffmpeg_degrades_with_visible_reason(tmp_path, monkeypatch):
    import scam.platform as platform
    monkeypatch.setattr(platform, "find_ffmpeg", lambda: None)
    manager = RecordingManager(str(tmp_path / "cameras"))
    assert manager.enable("cam/1", "rtsp://example/stream") is False
    status = manager.status()
    assert status[0]["camera"] == "cam-1", "相机号折叠成安全目录名"
    assert status[0]["recording"] is False
    assert "ffmpeg" in status[0]["error"]
    assert manager.maintain() == 0
    manager.stop_all()


def test_legacy_clip_export_module_is_gone():
    assert importlib.util.find_spec("scam.recording") is None
    assert importlib.util.find_spec("scam.nvr") is None
