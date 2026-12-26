"""分段录像接入运行时，以及切片取料的三处修复。"""

from __future__ import annotations

import json
import os


from scam.recorder import SegmentRecorder


# -- 分段录像参数 -----------------------------------------------------
def test_plain_recorder_keeps_original_format():
    recorder = SegmentRecorder("cam1", "rtsp://example/1")
    args = recorder.ffmpeg_args("ffmpeg", "out.mp4")
    assert not any("frag_keyframe" in part for part in args)
    assert args[-1] == "out.mp4"


def test_fragmented_recorder_is_readable_while_writing():
    """切片要读"仍在写"的那一段；普通 MP4 的索引在文件尾，读不到。"""
    recorder = SegmentRecorder("cam1", "rtsp://example/1", fragmented=True)
    args = recorder.ffmpeg_args("ffmpeg", "out.mp4")
    joined = " ".join(args)
    assert "frag_keyframe" in joined
    assert "empty_moov" in joined
    assert args[-1] == "out.mp4"


# -- 装配：哪些情况会起录像 -------------------------------------------
def _cam(**extra):
    base = {"id": "cam1", "enabled": True,
            "source": "rtsp://example/1", "source_kind": "rtsp",
            "detector": {"engine": "none"}, "zones": []}
    base.update(extra)
    return base


def test_no_recorders_when_recording_disabled(capsys):
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": False, "storage_root": "x"}}
    assert _build_recorders(venue, [_cam(record_enabled=True)]) == []
    # 相机要录像但总开关没开，必须说出来。
    assert "录像总开关未启用" in capsys.readouterr().out


def test_no_recorders_without_storage_root(capsys):
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True}}
    assert _build_recorders(venue, [_cam(record_enabled=True)]) == []
    assert "未配置存储目录" in capsys.readouterr().out


def test_recorders_cover_all_recordable_source_kinds(tmp_path, capsys):
    """三种来源都能录：网络流、本机视频文件、本机摄像头。

    以前只放行 rtsp，用户打开录像开关后，用本机摄像头的场景会被静默跳过——
    界面上开关是开的、回放里却什么都没有。开关是用户的意图，只要相机能出画面
    就该留下录像，不该因为来源不是网络流而被悄悄跳过。
    """
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True, "storage_root": str(tmp_path)}}
    cameras = [_cam(record_enabled=True),
               _cam(id="filecam", record_enabled=True, source_kind="file"),
               _cam(id="camdev", record_enabled=True, source_kind="camera",
                    source="0")]
    recorders = _build_recorders(venue, cameras)
    assert [r.camera_id for r in recorders] == ["cam1", "filecam", "camdev"]
    # 各自带上来源形态，ffmpeg 输入写法据此选择
    assert [r.source_kind for r in recorders] == ["rtsp", "file", "camera"]
    assert "不支持录像" not in capsys.readouterr().out


def test_unknown_source_kind_is_skipped_and_reported(tmp_path, capsys):
    """认不出的来源要跳过并说清，不能假装录上了。"""
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True, "storage_root": str(tmp_path)}}
    cameras = [_cam(id="weird", record_enabled=True, source_kind="smoke-signal")]
    assert _build_recorders(venue, cameras) == []
    assert "不支持录像" in capsys.readouterr().out


def test_no_recorders_when_no_camera_asks(tmp_path, capsys):
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True, "storage_root": str(tmp_path)}}
    assert _build_recorders(venue, [_cam()]) == []
    assert "没有直播相机要求录像" in capsys.readouterr().out


def test_recorder_uses_fragmented_format(tmp_path):
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True, "storage_root": str(tmp_path)}}
    recorders = _build_recorders(venue, [_cam(record_enabled=True)])
    assert recorders[0].fragmented is True


# -- 录像引用钩子 -----------------------------------------------------
def test_recording_hook_off_when_recording_disabled():
    from scam.win11_convergence import _build_recording_hook
    assert _build_recording_hook({"recording": {"enabled": False}},
                                 [_cam()]) is None


def test_recording_hook_explains_missing_root(capsys):
    from scam.win11_convergence import _build_recording_hook
    hook = _build_recording_hook({"recording": {"enabled": True}}, [_cam()])
    assert hook is None
    assert "未配置录像存储目录" in capsys.readouterr().out


def test_recording_params_camera_overrides_venue():
    from scam.win11_convergence import _recording_params
    venue = {"recording": {"enabled": True, "storage_root": "x",
                           "retention_days": 7, "segment_seconds": 600}}
    params = _recording_params(venue, _cam(record_retention_days=3,
                                           record_cap_gb=50,
                                           record_segment_seconds=300))
    # The single venue retention policy wins for both recordings and events.
    assert params == {"segment_seconds": 300, "retention_days": 7.0,
                      "cap_gb": 50}
    assert _recording_params(venue, _cam())["retention_days"] == 7.0


def test_recorders_take_per_camera_retention(tmp_path):
    from scam.win11_convergence import _build_recorders
    venue = {"recording": {"enabled": True, "storage_root": str(tmp_path)}}
    recorder = _build_recorders(venue, [_cam(record_enabled=True,
                                             record_retention_days=2,
                                             record_cap_gb=10)])[0]
    assert recorder.retention_days == 2.0
    assert recorder.cap_gb == 10


# -- 设置页「开启录像」必须真的起录像器 ------------------------------
def test_save_settings_enables_recording_and_builds_recorder(tmp_path):
    """只改相机 record_enabled 是不够的：场所级录像开关也要打开，
    并且要有一个能解析到数据目录的存储根目录。"""
    from scam import ui_api
    from scam.server import WorkbenchState
    from scam.win11_convergence import _build_recorders

    venue_path = tmp_path / "venue.json"
    venue_path.write_text(json.dumps({
        "venue": {"name": "测试场所"},
        "cameras": [_cam(id="cam1")],
        "events": {"retention_days": 30},
    }, ensure_ascii=False), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "old.db"),
                           config_path=str(venue_path))
    state.convergence_db = str(tmp_path / "events.db")

    body, status = ui_api.save_settings(state, {
        "storage": {"record_enabled": True, "retention_days": 3}})
    assert status == 200 and body["ok"] is True

    venue = json.loads(venue_path.read_text(encoding="utf-8-sig"))
    recording = venue["recording"]
    assert recording["enabled"] is True
    # 相对路径或绝对路径都必须落在数据目录的 storage/recordings 下。
    root = recording["storage_root"]
    assert os.path.normpath(root).endswith(
        os.path.normpath(os.path.join("storage", "recordings")))
    # 保存保留期只写场所录像口径，旧别名归一到这一处。
    assert recording["retention_days"] == 3
    assert "retention_days" not in venue.get("events", {})
    assert "record_retention_days" not in venue["cameras"][0]
    from scam.config import effective_retention_days

    assert effective_retention_days(venue, venue["cameras"][0]) == 3

    recorders = _build_recorders(venue, venue["cameras"],
                                 data_dir=str(tmp_path))
    assert [item.camera_id for item in recorders] == ["cam1"]
    assert os.path.isabs(recorders[0].storage_root)


def test_recording_root_resolves_relative_to_data_dir(tmp_path):
    from scam.win11_convergence import _recording_root
    venue = {"recording": {"enabled": True,
                           "storage_root": os.path.join("storage", "recordings")}}
    assert _recording_root(venue, str(tmp_path)) == os.path.normpath(
        os.path.join(str(tmp_path), "storage", "recordings"))


def test_camera_pipe_recorder_arms_pushes_and_stops(tmp_path, monkeypatch):
    """本机摄像头通过值守帧管道喂给 ffmpeg，不二次打开独占硬件设备。"""
    import io
    import numpy as np

    recorder = SegmentRecorder("cam0", "0", storage_root=str(tmp_path),
                               fragmented=True, source_kind="camera", fps=10.0)
    args = recorder.ffmpeg_args("ffmpeg", "out.mp4", width=320, height=240)
    assert "-f" in args and "rawvideo" in args
    assert "-pix_fmt" in args and "bgr24" in args
    assert "pipe:0" in args
    assert "320x240" in args

    monkeypatch.setattr("scam.platform.find_ffmpeg", lambda: "ffmpeg")
    spawned = {}

    class FakeStdin:
        def __init__(self):
            self.buf = io.BytesIO()
            self.closed = False

        def write(self, data):
            if self.closed:
                raise ValueError("closed")
            self.buf.write(data)
            return len(data)

        def close(self):
            self.closed = True

    class FakeProc:
        def __init__(self):
            self.stdin = FakeStdin()
            self.rc = None

        def poll(self):
            return self.rc

        def wait(self, timeout=None):
            self.rc = 0
            return 0

        def terminate(self):
            self.rc = 0

        def kill(self):
            self.rc = -9

    def fake_spawn(cmd, **kwargs):
        proc = FakeProc()
        spawned["cmd"] = cmd
        spawned["proc"] = proc
        return proc

    monkeypatch.setattr("scam.process_job.spawn_managed", fake_spawn)
    recorder.start()
    assert recorder.running is True
    assert "proc" not in spawned, "首帧到达前不应提前拉起子进程"

    frame = np.zeros((24, 32, 3), dtype=np.uint8)
    assert recorder.push_frame(frame, force=True) is True
    assert "32x24" in spawned["cmd"]
    assert "pipe:0" in spawned["cmd"]

    recorder.stop()
    assert recorder.running is False
    assert spawned["proc"].stdin.closed is True
    assert len(spawned["proc"].stdin.buf.getvalue()) == 24 * 32 * 3


def test_camera_pipe_recorder_writes_real_mp4_when_ffmpeg_available(tmp_path):
    """真机有 ffmpeg 时，通过管道喂合成 BGR 帧必须写出可播放的非空 seg_*.mp4。"""
    import time as _time
    import numpy as np
    import pytest
    from scam.platform import find_ffmpeg
    from scam.recorder import valid_day_segments

    if not find_ffmpeg():
        pytest.skip("ffmpeg not available")

    recorder = SegmentRecorder("cam_real", "0", storage_root=str(tmp_path),
                               segment_seconds=5, fragmented=True,
                               source_kind="camera", fps=10.0)
    recorder.start()
    try:
        for idx in range(15):
            frame = np.full((120, 160, 3), (idx * 15) % 255, dtype=np.uint8)
            assert recorder.push_frame(frame, force=True) is True
            _time.sleep(0.03)
    finally:
        recorder.stop()

    segs = valid_day_segments(os.path.join(str(tmp_path), "cam_real"))
    assert segs, "管道录像停止后必须产出现成分段 mp4"
    assert max(os.path.getsize(p) for p in segs) > 0
