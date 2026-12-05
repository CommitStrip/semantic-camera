"""L3 叙事层：回答"为什么/接下来"，且必须带依据、标为推断、可质询。

愿景判据：只能回答"是什么、在哪里"的是感知系统；能回答"为什么"和
"接下来会怎样"的才算语义系统。这一层就是补这句话——但它是**推断**，
必须与事实分开、必须有依据、判不出来要如实说。
"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.l3_narrative import (SECTIONS, build_prompt, parse_narrative,
                               to_text)
from scam.observation import Observation


GOOD = ("依据：画面里有一名穿浅色上衣的人站在门口，检测到 1 个人。\n"
        "推断：他可能在等人，因为没有携带物品也没有走动。\n"
        "不确定：看不清面部，无法判断身份。")


# -- 解析与诚实性 -----------------------------------------------------
def test_parse_complete_narrative():
    narrative, problems = parse_narrative(GOOD)
    assert problems == []
    assert "浅色上衣" in narrative["依据"]
    assert "可能在等人" in narrative["推断"]


def test_missing_section_is_rejected():
    """缺段即不合格：不能把一段自由文本当成可质询的推断。"""
    _narrative, problems = parse_narrative("推断：有人进来")
    assert "依据" in problems
    assert "不确定" in problems


def test_free_text_is_rejected():
    _narrative, problems = parse_narrative("画面里好像有人经过门口。")
    assert problems == list(SECTIONS)


def test_honest_unknown_is_recognised():
    """承认“看不清/无法判断”即算诚实；把不知道的部分说成确定才算不诚实。"""
    from scam.l3_narrative import is_honest_unknown
    honest, _p = parse_narrative(GOOD)          # 不确定段写了看不清/无法判断
    overconfident, _p2 = parse_narrative(
        "依据：画面里有一个人\n推断：他一定是来找人的\n不确定：无")
    assert is_honest_unknown(honest) is True
    assert is_honest_unknown(overconfident) is False


def test_prompt_only_uses_given_material():
    prompt = build_prompt(window=(1000.0, 1060.0), facts=("person×1",),
                          description="一名白衣男子站在门口")
    assert "一名白衣男子站在门口" in prompt
    assert "person×1" in prompt
    assert "不要编造" in prompt


def test_payload_marks_inference():
    from scam.l3_narrative import build_payload
    narrative, _problems = parse_narrative(GOOD)
    payload = build_payload(narrative, "m")
    assert payload["layer"] == "narrative"
    assert payload["inference"] is True
    assert payload["basis"]


# -- 入库：与事实分离、且不写半成品 -----------------------------------
def _seed(tmp_path, *, with_description=True, with_frame=True):
    db = tmp_path / "events.db"
    frame = np.zeros((360, 640, 3), np.uint8)
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        # 闭合事件：叙事只针对已闭合并已有描述的事件。
        store.close_event(event_id, t_end=1060.0, end_reason="quiesce_timeout")
        if with_description:
            store.add_description("desc:%s:v1" % event_id, event_id, 1, "vlm",
                                  "一名穿浅色上衣的人站在门口", "low",
                                  model_ref="fake", t_created=1000.0,
                                  payload={"object_facts": ["person×1"]})
    if with_frame:
        save_event_frame(str(db), "cam1", event_id, frame, observed_at=1000.0)
    return db, event_id


class NarratingProvider:
    def __init__(self, text=GOOD):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, meta=None):
        self.calls += 1
        if "依据" in prompt and "不确定" in prompt:
            return {"text": self.text}
        return {"text": "一名穿浅色上衣的人站在门口"}


def _narratives(db, event_id):
    with EventStore(str(db)) as store:
        rows = [dict(row) for row in store.description_versions(event_id)]
    out = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if payload.get("layer") == "narrative":
            out.append((row, payload))
    return out


def test_worker_adds_narrative_when_idle(tmp_path):
    from scam.understanding_worker import UnderstandingWorker
    db, event_id = _seed(tmp_path)
    worker = UnderstandingWorker(str(db), NarratingProvider(), model_ref="m",
                                 narrative_enabled=True)
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if _narratives(db, event_id):
                break
            time.sleep(0.05)
    finally:
        worker.close()
    rows = _narratives(db, event_id)
    assert rows, "空闲时没有生成叙事"
    row, payload = rows[0]
    assert payload["inference"] is True
    assert payload["layer"] == "narrative"
    assert "依据：" in row["text"]


def test_narrative_disabled_by_default(tmp_path):
    from scam.understanding_worker import UnderstandingWorker
    db, event_id = _seed(tmp_path)
    worker = UnderstandingWorker(str(db), NarratingProvider(), model_ref="m")
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        time.sleep(1.0)
    finally:
        worker.close()
    assert _narratives(db, event_id) == []


def test_bad_narrative_is_not_stored(tmp_path):
    """模型没按三段输出时不入库：宁可不写，也不写无法质询的推断。"""
    from scam.understanding_worker import UnderstandingWorker
    db, event_id = _seed(tmp_path)
    provider = NarratingProvider(text="画面里好像有人经过。")
    worker = UnderstandingWorker(str(db), provider, model_ref="m",
                                 narrative_enabled=True)
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        time.sleep(1.5)
    finally:
        worker.close()
    assert _narratives(db, event_id) == []


def test_no_narrative_without_frame(tmp_path):
    from scam.understanding_worker import UnderstandingWorker
    db, event_id = _seed(tmp_path, with_frame=False)
    worker = UnderstandingWorker(str(db), NarratingProvider(), model_ref="m",
                                 narrative_enabled=True)
    worker.retry_interval_s = 0.0
    worker.start()
    try:
        time.sleep(1.0)
    finally:
        worker.close()
    assert _narratives(db, event_id) == []


def test_prompt_has_no_raw_epoch():
    """时间要给人能读的写法；原始时间戳对模型和用户都是噪音。"""
    prompt = build_prompt(window=(1793264639.36, 1793264649.36),
                          facts=(), description="x")
    assert "1793264639" not in prompt
    assert "约 10 秒" in prompt


def test_prompt_forbids_inventing_people():
    """推断只能解释已有事实，不能凭空引入身份/职业。"""
    prompt = build_prompt(window=(1000.0, 1010.0), facts=(), description="x")
    assert "不要引入材料中没有的人物" in prompt


def test_honest_unknown_covers_unknown_section():
    """不确定段承认看不清，也算诚实表达。"""
    from scam.l3_narrative import is_honest_unknown
    narrative, _p = parse_narrative(
        "依据：画面里有一个人\n推断：他站在门口\n不确定：看不清面部")
    assert is_honest_unknown(narrative) is True
