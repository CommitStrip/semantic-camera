"""P3 硬指标：启用增强不得推迟 v1（首版描述）。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_pipeline import EnhancementPipeline
from scam.understanding_worker import UnderstandingWorker


class SlowProvider:
    def __init__(self, delay_s=0.2):
        self.delay_s = delay_s

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        time.sleep(self.delay_s)
        return {"text": "画面中有一名人员"}


class SlowEnhancer:
    """增强故意很慢：若 v1 被增强阻塞，时延会明显变大。"""

    def __init__(self, delay_s=1.0):
        self.delay_s = delay_s

    def __call__(self, _context):
        time.sleep(self.delay_s)
        return [("person", "hold", "cup")]


def _event(db):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def _time_to_first_description(db, event, worker, timeout=15.0):
    started = time.monotonic()
    worker.start()
    try:
        worker.submit(event, np.zeros((360, 640, 3), np.uint8))
        deadline = started + timeout
        while time.monotonic() < deadline:
            with EventStore(db) as store:
                if store.description_versions(event):
                    return time.monotonic() - started
            time.sleep(0.01)
        return None
    finally:
        worker.close()


def test_enhancement_does_not_delay_v1(tmp_path):
    provider_delay = 0.2
    enhancer_delay = 1.0

    baseline_db = tmp_path / "baseline.db"
    baseline_event = _event(baseline_db)
    baseline = UnderstandingWorker(str(baseline_db), SlowProvider(provider_delay),
                                   model_ref="m")
    baseline_time = _time_to_first_description(
        baseline_db, baseline_event, baseline)
    assert baseline_time is not None

    enhanced_db = tmp_path / "enhanced.db"
    enhanced_event = _event(enhanced_db)
    worker = UnderstandingWorker(str(enhanced_db), SlowProvider(provider_delay),
                                 model_ref="m")
    worker.enhancement = EnhancementPipeline(l2_runner=SlowEnhancer(enhancer_delay),
                                             l4_fuser=lambda c, r: "融合文本")
    enhanced_time = _time_to_first_description(enhanced_db, enhanced_event, worker)
    assert enhanced_time is not None

    # v1 必须在增强完成之前就可见：额外延迟应远小于增强耗时。
    assert enhanced_time - baseline_time < enhancer_delay, (
        "v1 被增强阻塞：基线 %.2fs，启用增强后 %.2fs（增强本身 %.1fs）"
        % (baseline_time, enhanced_time, enhancer_delay))
