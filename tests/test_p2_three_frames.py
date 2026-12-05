"""P2 三帧引用：非首事件必须带上前帧。"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import UnderstandingWorker


class Provider:
    def __init__(self):
        self.frame_counts = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.frame_counts.append(len(frames_bgr))
        return {"text": "画面中有一名人员"}


def _run_worker(db, event, frames, missing=()):
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        worker.submit(event, frames[-1], frames=frames,
                      missing_frames=missing)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = worker.status()
            if status["ok"] or status["failed"]:
                break
            time.sleep(0.02)
        time.sleep(0.2)
    finally:
        worker.close()
    return provider


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_pre_plus_current_frames_sent_to_model(tmp_path):
    """有前帧时必须把两帧一起送模型（不是只送当前帧）。"""
    db = tmp_path / "e.db"
    event = _event(db)
    frames = [np.full((360, 640, 3), value, np.uint8) for value in (80, 160)]
    provider = _run_worker(db, event, frames)
    assert provider.frame_counts == [2], provider.frame_counts
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[0]["payload"])
    assert payload["frame_count"] == 2
    assert payload["missing_frames"] == []


def test_single_frame_when_pre_missing(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    frames = [np.full((360, 640, 3), 80, np.uint8)]
    provider = _run_worker(db, event, frames, missing=("pre_frame",))
    assert provider.frame_counts == [1]
    with EventStore(db) as store:
        payload = json.loads(store.description_versions(event)[0]["payload"])
    assert payload["missing_frames"] == ["pre_frame"]


def test_three_frames_capped_at_three(tmp_path):
    """超过 3 帧时必须截断为 3（保留首尾）。"""
    db = tmp_path / "e.db"
    event = _event(db)
    frames = [np.full((360, 640, 3), value, np.uint8)
              for value in (60, 90, 120, 150, 180)]
    provider = _run_worker(db, event, frames)
    assert provider.frame_counts == [3], provider.frame_counts
