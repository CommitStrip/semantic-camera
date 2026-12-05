"""描述可信度防线：提示词约束 + 低分辨率拒绝（真实错误样本回归）。"""

from __future__ import annotations

import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_worker import (DEFAULT_PROMPT, MIN_FRAME_PIXELS,
                                       UnderstandingWorker)


class Provider:
    def __init__(self):
        self.calls = []

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls.append(prompt)
        return {"text": "画面中有衣物和杂物"}


def _event(db, run="r1", ts=1000.0):
    with EventStore(db) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id=run, kind="motion",
            observed_at=ts, frame_id="f-%s-%s" % (run, ts)))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


def test_prompt_forbids_time_inference():
    """实测：同一场景被读成 1970/2019 两个互斥年份。

    这里断言**语义意图**而不是某句原文：提示词措辞会随实测调整
    （长句加多处否定会让模型漏述），但"禁止编造时间"这条意图必须保留。
    """
    assert "时间" in DEFAULT_PROMPT, DEFAULT_PROMPT
    assert any(word in DEFAULT_PROMPT
               for word in ("不要读取", "不要推断", "编造时间", "不要写")), (
        "提示词必须明确禁止编造时间：" + DEFAULT_PROMPT)


def test_prompt_forbids_fabrication():
    """必须禁止编造画面里不存在的东西。

    同样断言意图而非原文：措辞可变，防编造这条约束不可丢。
    """
    assert "不存在的" in DEFAULT_PROMPT or "画面外" in DEFAULT_PROMPT, (
        DEFAULT_PROMPT)
    assert any(word in DEFAULT_PROMPT
               for word in ("物体", "人物", "事物")), DEFAULT_PROMPT


def test_small_frame_is_rejected_not_described(tmp_path):
    """实测：64x36 无人画面被描述成“有几个人物在活动”。"""
    db = tmp_path / "e.db"
    event = _event(db)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    try:
        tiny = np.zeros((36, 64, 3), dtype=np.uint8)
        assert worker.submit(event, tiny) is False
        assert provider.calls == []          # 根本没调用模型
        assert worker.status()["last_error"] == "frame_too_small"
    finally:
        worker.close()
    with EventStore(db) as store:
        state = store.understanding_state(event)
        assert state["state"] == "not_described"
        assert state["reason"] == "dropped"
        assert "帧过小" in state["detail"]


def test_full_size_frame_is_accepted(tmp_path):
    db = tmp_path / "e.db"
    event = _event(db)
    provider = Provider()
    worker = UnderstandingWorker(str(db), provider, model_ref="m")
    worker.start()
    try:
        frame = np.zeros((360, 640, 3), dtype=np.uint8)
        assert worker.submit(event, frame) is True
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and worker.status()["ok"] < 1:
            time.sleep(0.01)
        assert provider.calls and provider.calls[0] == DEFAULT_PROMPT
    finally:
        worker.close()


def test_none_frame_still_allowed_for_metadata_only(tmp_path):
    """无帧（仅元数据）不按低分辨率拒绝，交由 provider 决定。"""
    db = tmp_path / "e.db"
    event = _event(db)
    worker = UnderstandingWorker(str(db), Provider(), model_ref="m")
    try:
        assert worker.submit(event, None) is True
        assert worker.status()["last_error"] is None
    finally:
        worker.close()
