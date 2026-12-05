"""人物主体与动作归属：三个边界输入 + p40 代表场景的回归。

第 41 轮。p40 改善了标准分隔格式，但主体识别仍是「含人就保留整句、
含车等词就停止吸收」，留下三个边界缺口：
  1. 「人形立牌 1 个，平躺」—— 任意子串「人」把**物品**当人；
  2. 「人 1 个站着和狗 1 只趴卧」—— 不切连接词，整句进抽取，狗的姿态混入；
  3. 「人 1 个，躺在汽车旁」—— 遇非人物词停吸收，**真人躺卧丢失**，兜底失效。

修复：
  - 人物主体精确判定（排除人形物品；裸「人」字需带量词/谓词）；
  - 按标点**与连接词**（和/与/及）切子句，实现主体级动作归属；
  - 参照物识别：含参照标记（旁/附近…）+ 动作词 = 主体在做事，
    提到的其它对象是地点参照，不整句丢弃。

**本文件不 mock 待验证逻辑**：parse_output、extract_people、enforce 全是真实实现；
只把模型 provider 换成返回合成文本的桩（外部依赖）。

**关注结果取的是生产写入值**：worker 会把 enforce() 之后的 attention 落库到
描述 payload（understanding_worker 第 960 行 `"attention": attention`），
因此这里从隔离库**直接读**落库的 attention，不从结构重算——
重算等于用测试自己的 enforce 结论代替生产结论。
"""

from __future__ import annotations

import json

import numpy as np
import pytest


class _StubProvider:
    """返回固定模型文本，不调用真实模型（外部依赖，可替换）。"""

    def __init__(self, text):
        self.text = text
        self.calls = 0

    def understand_frames(self, prompt, frames, extra):
        self.calls += 1
        return {"text": self.text, "evidence_refs": [],
                "model_ref": "stub/model"}


POLICY = {"role": "generic", "requirements": [], "memories": [],
          "venue_note": None, "facts_db": None, "max_facts": 5,
          "role_enabled": True}


def _policy_text(objects_line, *, person_line=None):
    text = ("描述：画面里有对象\n"
            + "对象：" + objects_line + "\n")
    if person_line is not None:
        text += "人：" + person_line + "\n"
    return (text + "关系：无\n关注：否\n等级：提示\n类别：秩序\n"
            + "依据：可见\n不确定：无")


@pytest.fixture()
def event_db(tmp_path):
    """隔离事件库：一个已闭合事件。"""
    from scam.event_store import EventStore
    db = str(tmp_path / "events.db")
    store = EventStore(db)
    store.open_event("ev1", "cam1", "run1", "obs1", 1000.0)
    store.close_event("ev1", 1010.0, "quiesce_timeout")
    store.close()
    return db


def _run_and_read(db, model_text):
    """跑真实 worker，返回 (structured, attention) —— 都从隔离库读回。

    attention 是 worker 写入的生产结果（含 enforce 后的 enforced_by），
    不从 structured 重新调用 enforce() 计算。
    """
    from scam.event_store import EventStore
    from scam.understanding_worker import UnderstandingWorker

    provider = _StubProvider(model_text)
    worker = UnderstandingWorker(db, provider=provider,
                                 model_ref="stub/model",
                                 structured_prompt=True, policy=POLICY)
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    worker._understand({"event_id": "ev1", "frames": [frame],
                        "object_facts": (), "evidence_refs": [],
                        "stage": "onset"})
    store = EventStore(db)
    try:
        row = store.conn.execute(
            "SELECT payload FROM description_versions"
            " WHERE event_id=? ORDER BY rowid DESC LIMIT 1",
            ("ev1",)).fetchone()
    finally:
        store.close()
    assert row is not None and row[0], "未落库任何描述版本"
    payload = json.loads(row[0])
    return (payload.get("structured") or {}), (payload.get("attention") or {})



# ============================ 一、三个边界输入（本轮修复点）


def test_human_shaped_board_is_not_a_person(event_db):
    """「人形立牌」是物品：不得产生人物数量/姿态，不得触发躺卧兜底。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人形立牌 1 个，平躺"))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured
    assert attention.get("attend") is False, attention
    assert "posture:躺" not in (attention.get("enforced_by") or []), attention


def test_human_shaped_board_keeps_object_text(event_db):
    """立牌不产生人物，但对象信息必须完整保留（不能用丢信息换干净）。"""
    structured, _att = _run_and_read(
        event_db, _policy_text("人形立牌 1 个，平躺"))
    objects_text = structured.get("objects_text") or ""
    assert "人形立牌" in objects_text, objects_text


def test_conjunction_splits_person_and_dog_actions(event_db):
    """「人…和狗…」：人物姿态只取站，狗的趴卧不进人物姿态。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个站着和狗 1 只趴卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], \
        "狗的姿态混进人物姿态：%r" % (structured,)
    assert attention.get("attend") is False, attention


def test_person_lying_beside_car_keeps_lying(event_db):
    """「躺在汽车旁」：汽车是参照物，真人躺卧必须保留并触发兜底。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，躺在汽车旁"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], \
        "真人躺卧因出现汽车而丢失：%r" % (structured,)
    assert attention.get("attend") is True, attention
    assert "posture:躺" in (attention.get("enforced_by") or []), attention


def test_person_lying_beside_car_keeps_car_in_objects(event_db):
    """参照物汽车仍要留在通用对象文本里。"""
    structured, _att = _run_and_read(
        event_db, _policy_text("人 1 个，躺在汽车旁"))
    objects_text = structured.get("objects_text") or ""
    assert "汽车" in objects_text, objects_text


# ======================= 二、p40 已通过场景的回归（保留）


@pytest.mark.parametrize("objects_line", [
    "纸箱 1 个，静止",
    "狗 1 只，趴卧",
    "包裹 2 个，平躺",
])
def test_non_person_still_yields_no_people(event_db, objects_line):
    structured, attention = _run_and_read(
        event_db, _policy_text(objects_line))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured
    assert attention.get("attend") is False, attention


def test_real_person_lying_still_escalates(event_db):
    """真人的躺卧兜底不得因本轮主体识别收紧而失效。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，躺卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], structured
    assert attention.get("attend") is True, attention
    assert "posture:躺" in (attention.get("enforced_by") or []), attention


def test_separated_mixed_scene_keeps_person_only(event_db):
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，站着；狗 1 只，趴卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], structured
    assert attention.get("attend") is False, attention


def test_objects_line_and_person_line_both_present(event_db):
    """「人：」行优先用于人物分析，对象行仍保留。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("汽车 1 辆", person_line="1 个，躺着"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], structured
    assert attention.get("attend") is True, attention
    assert "汽车" in (structured.get("objects_text") or "")


def test_empty_model_text_not_persisted(event_db):
    """空模型输出被产品拒绝，不落库（p40 实测行为）。"""
    from scam.event_store import EventStore
    from scam.understanding_worker import UnderstandingWorker

    provider = _StubProvider("")
    worker = UnderstandingWorker(event_db, provider=provider,
                                 model_ref="stub/model",
                                 structured_prompt=True, policy=POLICY)
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    with pytest.raises(ValueError) as excinfo:
        worker._understand({"event_id": "ev1", "frames": [frame],
                            "object_facts": (), "evidence_refs": [],
                            "stage": "onset"})
    assert "empty_description" in str(excinfo.value)
    store = EventStore(event_db)
    try:
        count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions WHERE event_id=?",
            ("ev1",)).fetchone()[0]
    finally:
        store.close()
    assert count == 0, "空描述不得落库"


# ================== 三、主体识别单元级（补充边界，不替代上线路径）


@pytest.mark.parametrize("clause,expected", [
    ("人 1 个", True),
    ("人员 2 名", True),
    ("男子 1 个", True),
    ("有人经过", True),
    ("人形立牌 1 个", False),
    ("人偶 1 个", False),
    ("模特 1 个", False),
    ("纸箱 1 个", False),
    ("狗 1 只", False),
])
def test_person_subject_detection(clause, expected):
    """主体识别：带「人」字的物品不算人，明确人物名词才算。"""
    from scam.semantic_policy import _is_person_subject
    assert _is_person_subject(clause) is expected, clause


def test_bare_person_char_alone_is_not_person():
    """孤立的「人」字不单独判人——必须带量词/谓词。"""
    from scam.semantic_policy import _is_person_subject
    assert _is_person_subject("人形 1 个") is False
    assert _is_person_subject("人") is False
