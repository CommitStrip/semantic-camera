"""P0-2：运行时内存态必须挂到工作台，否则相机/画面/健康检查全空。"""

from __future__ import annotations

import numpy as np

from scam.server import WorkbenchState


class FakeRing:
    def __init__(self, frame):
        self._frame = frame

    def latest(self):
        return (1000.0, self._frame) if self._frame is not None else None


class FakeFrames:
    def __init__(self, frames):
        self._frames = frames

    def ring(self, camera_id):
        return FakeRing(self._frames.get(camera_id))


class FakeRuntime:
    def __init__(self, cameras, frames):
        self.cameras = cameras
        self.frames = FakeFrames(frames)

    def latest_frame(self, camera_id):
        ring = self.frames.ring(camera_id)
        latest = ring.latest()
        return latest[1] if latest else None

    def snapshot(self):
        rows = []
        for camera in self.cameras:
            camera_id = camera.get("id")
            frame = self.latest_frame(camera_id)
            rows.append({"camera": camera_id, "online": frame is not None,
                         "has_frame": frame is not None})
        return {"cameras": rows}


def test_cameras_lists_runtime_cameras(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.runtime = FakeRuntime([{"id": "cam1"}, {"id": "cam2"}],
                                {"cam1": np.zeros((10, 10, 3), np.uint8)})
    # 契约返回：[{"id": ...}, ...]，不是字符串列表。
    ids = [row["id"] for row in state.cameras()]
    assert "cam1" in ids and "cam2" in ids


def test_read_frame_uses_runtime_when_no_monitor(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    frame = np.full((72, 128, 3), 120, np.uint8)
    state.runtime = FakeRuntime([{"id": "cam1"}], {"cam1": frame})
    status, content = state.read_frame("cam1")
    assert status == "available", status
    assert content and content[:2] == b"\xff\xd8"


def test_read_frame_offline_without_any_frame(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.runtime = FakeRuntime([{"id": "cam1"}], {})
    status, content = state.read_frame("cam1")
    assert status == "offline"
    assert content is None


def test_snapshot_provides_hint_for_frontend(tmp_path):
    """前端读 camera.hint；缺字段会显示“状态未知”。"""
    from scam.win11_convergence import ConvergenceRuntime

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"))
    snapshot = runtime.snapshot()
    runtime.store.close()
    row = snapshot["cameras"][0]
    assert row["camera"] == "cam1"
    assert isinstance(row["hint"], str) and row["hint"]
    assert row["state"] in ("online", "connecting")


def test_read_frame_rejects_bad_camera_id(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.runtime = FakeRuntime([], {})
    status, _content = state.read_frame("../etc/passwd")
    assert status == "unknown"
