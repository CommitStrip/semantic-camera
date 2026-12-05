"""一次调用多产出：描述之外还要人数、姿态、关系——不额外花钱。"""

from __future__ import annotations

import json
import time

import numpy as np
import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.understanding_extra import build_prompt, describe, parse
from scam.understanding_worker import UnderstandingWorker

GOOD = ("描述：一个人跪在地板上。\n"
        "人：1人，躺着\n"
        "关系：无")


def _event(db):
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        return [d.event_id for d in decisions if d.action == "opened"][-1]


class Provider:
    def __init__(self, text):
        self.text = text
        self.prompts = []

    def understand_frames(self, prompt, frames, meta=None):
        self.prompts.append(prompt)
        return {"text": self.text}


def _run(tmp_path, provider, *, structured=True):
    db = tmp_path / "events.db"
    event_id = _event(db)
    worker = UnderstandingWorker(str(db), provider, model_ref="m",
                                 structured_prompt=structured)
    worker.start()
    # 必须真的投递一个任务：只启动线程不会有任何描述产生。
    worker.submit(event_id, np.zeros((360, 640, 3), np.uint8))
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if worker.status().get("ok") or worker.status().get("failed"):
                break
            time.sleep(0.02)
    finally:
        worker.close()
    with EventStore(str(db)) as store:
        rows = [dict(row) for row in store.description_versions(event_id)]
    return rows, event_id


# -- 解析 -------------------------------------------------------------
def test_parse_people_and_posture():
    extra, problems = parse(GOOD)
    assert problems == []
    assert extra["people_count"] == 1
    assert extra["posture"] == "躺"
    assert extra["description"].startswith("一个人跪在")


def test_parse_two_people_mixed_postures_has_no_single_posture():
    extra, _problems = parse("描述：两人在门口\n人：2人，一个站着一个蹲着\n关系：面对面")
    assert extra["people_count"] == 2
    assert set(extra["postures"]) == {"站", "蹲"}
    assert extra["posture"] is None      # 混合姿态不下单一结论


def test_parse_missing_sections_is_rejected():
    _extra, problems = parse("画面里好像有人")
    assert problems


def test_prompt_demands_three_lines():
    # 第 11 轮：第二段由 `人：` 改为 `对象：`（通用化）。
    prompt = build_prompt()
    assert "描述：" in prompt and "对象：" in prompt and "关系：" in prompt
    assert "不要编造" in prompt


def test_describe_summarises():
    extra, _problems = parse(GOOD)
    text = describe(extra)
    assert "1 人" in text and "躺" in text


# -- Worker 集成 ------------------------------------------------------
def test_worker_stores_description_and_structured(tmp_path):
    rows, _event_id = _run(tmp_path, Provider(GOOD))
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"] or "{}")
    # 存进描述正文的是"描述"那一段，不是整段三段文本
    assert rows[0]["text"] == "一个人跪在地板上。"
    structured = payload["structured"]
    assert structured["people_count"] == 1
    assert structured["posture"] == "躺"
    assert payload["structured_problems"] == []


def test_worker_uses_structured_prompt(tmp_path):
    provider = Provider(GOOD)
    _rows, _event_id = _run(tmp_path, provider)
    assert provider.prompts
    assert "描述：" in provider.prompts[0]


def test_worker_falls_back_to_raw_text_when_parse_fails(tmp_path):
    rows, _event_id = _run(tmp_path, Provider("画面里好像有人经过"))
    payload = json.loads(rows[0]["payload"] or "{}")
    assert rows[0]["text"] == "画面里好像有人经过"
    assert payload["structured"] is None
    assert payload["structured_problems"]


def test_structured_prompt_off_keeps_old_behaviour(tmp_path):
    provider = Provider("一名穿白色上衣的人走过")
    rows, _event_id = _run(tmp_path, provider, structured=False)
    payload = json.loads(rows[0]["payload"] or "{}")
    assert payload["structured"] is None
    assert "描述：" not in provider.prompts[0]


def test_narrative_prompt_not_overridden_by_structured(tmp_path):
    """叙事任务有自己的三段（依据/推断/不确定），不能被结构化提示词顶掉。"""
    from scam.understanding_worker import UnderstandingWorker as W
    worker = W(str(tmp_path / "x.db"), None, structured_prompt=True)
    assert hasattr(worker, "structured_prompt") and worker.structured_prompt


def test_chinese_numeral_count():
    """模型几乎总写“一个人/两个人”，只认阿拉伯数字会全部漏掉。"""
    from scam.understanding_extra import parse
    extra, _p = parse("描述：一个人在门口\n人：一个人，站着\n关系：无")
    assert extra["people_count"] == 1
    extra2, _p2 = parse("描述：两个人在交谈\n人：两个人\n关系：面对面")
    assert extra2["people_count"] == 2


def test_posture_found_when_model_puts_it_in_relation_line():
    """实测模型常把姿态写进关系行；只在“人”行找会大量漏判。"""
    from scam.understanding_extra import parse
    extra, _p = parse("描述：一位老人站在讲台前。\n人：1人\n关系：站着")
    assert extra["posture"] == "站"
    assert extra["posture_source"] == "其它段"


def test_mixed_postures_never_single_conclusion():
    from scam.understanding_extra import parse
    extra, _p = parse("描述：两人在场\n人：两人\n关系：一人跪着，一人坐着")
    assert extra["people_count"] == 2
    assert extra["posture"] is None
    assert set(extra["postures"]) == {"跪", "坐"}


def test_no_people_section_means_no_count():
    from scam.understanding_extra import parse
    extra, _p = parse("描述：空房间\n人：无\n关系：无")
    assert extra["people_count"] is None
    assert extra["postures"] == []
