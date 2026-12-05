"""桌面壳状态上报：真实相机健康、真实模型标识、且要持续更新。

方案 §P0-2 要"消灭假离线"：顶栏若只在启动时取一次快照，相机后来掉线
也不会变。这里用假运行时验证上报内容与周期，不依赖真实摄像头。
"""

from __future__ import annotations

import json
import threading



class FakeUnderstanding:
    def __init__(self, model_ref="unknown"):
        self.model_ref = model_ref

    def status(self):
        return {"submitted": 0, "dropped": 0, "throttled": 0, "ok": 0,
                "failed": 0, "last_error": None, "queued": 0,
                "running": False}

    def start(self):
        return None

    def close(self, *args, **kwargs):
        return []


class FakeRuntime:
    """只实现 main 会用到的那几项。"""

    def __init__(self, *, online_after=2, model_ref=None):
        self.stop_event = threading.Event()
        self.understanding = FakeUnderstanding(model_ref or "unknown")
        self.understanding_provider = (None if model_ref is None else object())
        self._calls = 0
        self._online_after = online_after
        self.recording_hook = None
        self.recorders = []

    def start(self):
        # 装配约定：main 用 build_runtime(...).start() 的返回值当运行时，
        # 所以 start() 必须返回自身。
        return self

    def snapshot(self):
        self._calls += 1
        online = self._calls > self._online_after
        return {"cameras": [{"camera": "cam1", "online": online}]}

    def stop(self):
        return []

    def status(self):
        return {"errors": []}

    def latest_frame(self, camera_id):
        return None

    @property
    def store(self):
        class _Store:
            def add_notification(self, *a, **k):
                return None
        return _Store()


def _run(monkeypatch, tmp_path, *, seconds, model_ref=None, online_after=2):
    import scam.win11_convergence as conv

    fake = FakeRuntime(model_ref=model_ref, online_after=online_after)
    monkeypatch.setattr(conv, "build_runtime", lambda *a, **k: fake)
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps({
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False}}), encoding="utf-8")
    events = []
    import io
    import contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        conv.main(["--config", str(cfg), "--port", "0", "--no-workbench",
                   "--seconds", str(seconds)],
                  lifecycle_hook=lambda ev, **f: events.append((ev, dict(f))))
    return [f for ev, f in events if ev == "runtime_state"]


def test_state_reports_runtime_health_and_model(monkeypatch, tmp_path):
    states = _run(monkeypatch, tmp_path, seconds=12)
    running = [s for s in states if s.get("running")]
    assert running, "没有收到运行态上报"
    first = running[0]
    assert first["camera_health_source"] == "runtime"
    # 没配理解模型时必须说"none"，而不是含糊的"unknown"。
    assert first["models"] == "none"


def test_state_is_reported_periodically(monkeypatch, tmp_path):
    """只在启动时报一次的话，相机后来掉线顶栏也不会变。"""
    running = [s for s in _run(monkeypatch, tmp_path, seconds=12)
               if s.get("running")]
    assert len(running) >= 2, "运行态只在启动时上报了一次"
    online = [s.get("cameras_online") for s in running]
    # 假运行时在第 2 次快照后转为在线：必须能看到这个变化。
    assert 0 in online and 1 in online, online


def test_state_reports_configured_model(monkeypatch, tmp_path):
    running = [s for s in _run(monkeypatch, tmp_path, seconds=4,
                               model_ref="cloud:deepseek-flash")
               if s.get("running")]
    assert running[0]["models"] == "cloud:deepseek-flash"


def test_stop_state_has_no_fake_health(monkeypatch, tmp_path):
    """停机后不该继续宣称相机在线。"""
    states = _run(monkeypatch, tmp_path, seconds=4)
    stopped = [s for s in states if not s.get("running")]
    assert stopped
    assert stopped[-1].get("camera_health_source") in (None, "")
