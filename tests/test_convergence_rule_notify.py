"""规则通知出口：规则裁决触发独立升级通知，不改事件边界。"""

from __future__ import annotations

import time

from scam.convergence_detection import CameraDetection
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime


class Detector:
    def detect(self, frame):
        return [{"cls": "person", "conf": 0.9,
                 "bbox": [0.4, 0.4, 0.1, 0.2], "cx": 0.45, "cy": 0.5}]


class FrameAdapter:
    run_id = "run1"

    def __init__(self):
        self.batches = [[Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1")], [Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f2")], []]

    def read_frame(self):
        if not self.batches:
            return False, None, [], None
        return True, "frame", self.batches.pop(0), 1000.0

    def close(self):
        pass


def _zone():
    return {"id": "door", "name": "door", "cells": [207],
            "rules": [{"cls": "person", "template": "immediate",
                       "severity": "high"}]}


def _wait(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_rule_creates_escalation_notification(tmp_path):
    adapter = FrameAdapter()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic",
          "grid": {"rows": 18, "cols": 22}, "zones": [_zone()]}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, Detector()))
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.conn.execute(
            "SELECT COUNT(*) FROM rule_decisions").fetchone()[0] >= 1), (
            "等待规则裁决超时；errors=%s" % (runtime.status()["errors"],))
        event_id = runtime.store.list_open_events()[0]["event_id"]
        notifications = runtime.store.notifications_of(event_id)
        kinds = [row["kind"] for row in notifications]
        assert "initial_fact" in kinds
        assert "escalation" in kinds
        escalation = [row for row in notifications
                      if row["kind"] == "escalation"][0]
        assert "规则触发" in escalation["text"]
        event = runtime.store.get_event(event_id)
        assert event["state"] == "open"      # 通知不改事件状态
    finally:
        runtime.stop()


def test_duplicate_rule_does_not_duplicate_notification(tmp_path):
    adapter = FrameAdapter()
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic",
          "grid": {"rows": 18, "cols": 22}, "zones": [_zone()]}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda _camera: adapter,
        detection_factory=lambda camera: CameraDetection(camera, Detector()))
    runtime.start()
    try:
        assert _wait(lambda: runtime.store.conn.execute(
            "SELECT COUNT(*) FROM rule_decisions").fetchone()[0] >= 1)
        time.sleep(0.3)
        event_id = runtime.store.list_open_events()[0]["event_id"]
        escalations = [row for row in runtime.store.notifications_of(event_id)
                       if row["kind"] == "escalation"]
        assert len(escalations) == 1
    finally:
        runtime.stop()
