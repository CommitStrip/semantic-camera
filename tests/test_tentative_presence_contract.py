"""Single real hit produces elapsed tentative presence, never a formal rule."""
import pytest

from scam.convergence_detection import CameraDetection
from scam.win11_convergence import ConvergenceRuntime


@pytest.mark.parametrize("initially_present", [True, False])
def test_single_positive_change_then_stationary(tmp_path, initially_present):
    runtime = ConvergenceRuntime([{"id": "cam1", "source": "synthetic"}],
                                 event_db=str(tmp_path / "e.db"),
                                 adapter_factory=lambda camera: None)
    hit = {"cls": "object", "conf": .9, "bbox": [.4, .4, .1, .2]}
    class Detector:
        calls = 0
        def detect(self, frame):
            self.calls += 1
            return [hit] if initially_present or self.calls == 2 else []
    detector = Detector()
    camera = CameraDetection({"id": "cam1"}, detector)
    try:
        for sec in range(16):
            changed = [object()] if sec == 2 and not initially_present else []
            if runtime._should_detect(changed, 1000 + sec, "cam1"):
                camera.step(None, (1000 + sec) * 1000, "r")
            else:
                camera.presence_tick((1000 + sec) * 1000, "r")
        candidate = camera.tentative_presence((1000 + 15) * 1000, "r")
        assert len(candidate) == 1
        assert candidate[0]["elapsed_s"] == pytest.approx(15 if initially_present else 13)
        assert candidate[0]["identity_status"] == "tentative"
        assert detector.calls == (1 if initially_present else 2)
        assert camera.tracker.get_confirmed() == []
        observations, decisions = camera.presence_tick(1016000, "r")
        assert observations == [] and decisions == []
    finally:
        runtime.store.close()


def test_false_positive_candidate_retires_on_changed_empty_region():
    class Detector:
        def __init__(self):
            self.calls = 0
        def detect(self, frame):
            self.calls += 1
            return ([{"cls": "object", "conf": .9,
                      "bbox": [.4, .4, .1, .2]}] if self.calls == 1 else [])
    camera = CameraDetection({"id": "cam1", "zones": [{"id": "z",
        "cells": [207], "rules": [{"cls": "object", "template": "enter-dwell",
                                      "dwell_s": 5}]}]}, Detector())
    assert camera.step(None, 1000000, "r") == ([], [])
    assert len(camera.tentative_presence(1006000, "r")) == 1
    assert camera.step(None, 1007000, "r", change_regions=[(.4, .4, .1, .2)]) == ([], [])
    assert camera.tentative_presence(1008000, "r") == []
