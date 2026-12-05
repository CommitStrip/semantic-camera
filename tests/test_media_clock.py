"""媒体时钟接线：适配器、检测观察与理解队列的分析模式。"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from scam.convergence_detection import CameraDetection
from scam.source import CameraSource
from scam.understanding_worker import UnderstandingWorker
from scam.vus_adapter import VusContractError, translate_vus_event


def test_translate_carries_media_offset():
    obs = translate_vus_event(
        camera_id="c", run_id="r", event={"type": "motion", "t": 2.5},
        frame_id="f", observed_at=1002.5, time_kind="media_attested",
        media_offset_s=2.5)
    assert obs.time_kind == "media_attested"
    assert obs.media_offset_s == 2.5
    live = translate_vus_event(camera_id="c", run_id="r",
                               event={"type": "keyframe"}, frame_id="f",
                               observed_at=10.0)
    assert live.time_kind == "host_receive" and live.media_offset_s is None


class _Source:
    def __init__(self, stamps):
        self.stamps = list(stamps)
        self.exhausted = False

    def read(self):
        if not self.stamps:
            self.exhausted = True
            return False, None, None
        return True, np.zeros((4, 4, 3), np.uint8), self.stamps.pop(0)


class _Pipeline:
    def process_frame(self, frame, ts):
        return [{"type": "motion", "t": ts}]


def _adapter(monkeypatch, stamps, **kwargs):
    import scam.vus_runtime as vus_runtime
    monkeypatch.setattr(vus_runtime, "ensure_vus_importable",
                        lambda *a, **k: (None, {}))
    from scam.vus_adapter import VusObservationAdapter
    return VusObservationAdapter(camera_id="c", run_id="r",
                                 source=_Source(stamps), pipeline=_Pipeline(),
                                 **kwargs)


def test_media_adapter_maps_anchor_plus_offset(monkeypatch):
    adapter = _adapter(monkeypatch, [0.0, 0.5],
                       media_anchor=1000.0, media_time_kind="media_relative")
    ok, _frame, observations, mapped = adapter.read_frame()
    assert ok and mapped == 1000.0
    assert observations[0].observed_at == 1000.0
    assert observations[0].media_offset_s == 0.0
    ok, _frame, observations, mapped = adapter.read_frame()
    assert mapped == 1000.5 and observations[0].media_offset_s == 0.5
    ok, *_rest = adapter.read_frame()
    assert not ok and adapter.exhausted


def test_media_adapter_requires_anchor_and_kind_together(monkeypatch):
    with pytest.raises(VusContractError):
        _adapter(monkeypatch, [], media_anchor=1.0)
    with pytest.raises(VusContractError):
        _adapter(monkeypatch, [], media_anchor=1.0, media_time_kind="bogus")


def test_live_adapter_not_exhausted_on_read_failure(monkeypatch):
    adapter = _adapter(monkeypatch, [])
    ok, *_rest = adapter.read_frame()
    assert not ok and not adapter.exhausted


class _Detector:
    def detect(self, frame):
        return [{"bbox": [0.1, 0.1, 0.2, 0.2], "cls": "person",
                 "conf": 0.9}]


def test_detection_object_observations_follow_frame_clock():
    detection = CameraDetection({"id": "c"}, _Detector())
    observations = []
    for index in range(6):
        found, _decisions = detection.step(
            np.zeros((8, 8, 3), np.uint8), (1000.0 + index) * 1000.0, "r",
            time_kind="media_relative", media_offset_s=float(index))
        observations.extend(found)
    assert observations
    assert all(o.time_kind == "media_relative" for o in observations)
    assert all(o.media_offset_s is not None for o in observations)


def test_file_watch_source_uses_host_time_not_media_offset(monkeypatch):
    class FakeFile:
        def read(self):
            return True, np.zeros((2, 2, 3), np.uint8), 0.04

    source = CameraSource("c", "x.mp4", source_kind="file")
    source._src = FakeFile()
    source._vus_monotonic = False
    before = time.time()
    ok, _frame, ts = source.read()
    assert ok and ts >= before
    assert source.last_media_offset == 0.04


class _SlowProvider:
    model = "slow"

    def __init__(self):
        self.calls = 0
        self.release = threading.Event()


def test_block_mode_waits_instead_of_dropping(tmp_path, monkeypatch):
    worker = UnderstandingWorker(str(tmp_path / "e.db"), _SlowProvider())
    worker.block_when_full = True
    monkeypatch.setattr(worker, "_record_attempt", lambda *a, **k: None)
    frame = np.zeros((480, 640, 3), np.uint8)
    # 不启动 worker 线程：队列装满后，下一次提交应等待而不是丢弃。
    for index in range(worker.MAX_QUEUE):
        assert worker.submit("e%d" % index, frame) is True
    done = threading.Event()

    def late():
        worker.submit("late", frame)
        done.set()

    thread = threading.Thread(target=late, daemon=True)
    thread.start()
    assert not done.wait(0.3), "队列满时必须等待"
    worker._queue.get(timeout=0.1)              # 腾出一个位置
    assert done.wait(2.0)
    assert worker._stats["dropped"] == 0
    worker.stop_event.set()


def test_wait_idle_true_without_provider(tmp_path):
    worker = UnderstandingWorker(str(tmp_path / "e.db"), None)
    assert worker.wait_idle(timeout=0.1) is True
