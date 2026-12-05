"""通用对象与人物字段隔离：走真实 worker 路径 + 隔离库落库读取。

第 40 轮。p39 把 people_text 直接等于 objects_text，于是通用对象文本进入
宽松的人物抽取器，造成三类污染：
  1. 「纸箱 1 个」被人数正则数成 **1 人**；
  2. 「狗 1 只趴卧」让姿态抽取得出"躺"，**错误触发人物高危姿态兜底**；
  3. 「对象：」与「人：」同时存在时，明确的人物行被通用对象行覆盖。

修复后语义：
  objects_text —— 通用对象（人/车/动物/货物…），**完整保留**，不做人物解析；
  people_text  —— 只含人物主体的子句，**只有它**进人物抽取；
  两者都有时「人：」优先；只有「对象：」时按人物主体词切子句，切不出就留空。

**本文件不 mock 待修的两个环节**：parse_output 与 extract_people 都是真实实现，
走 UnderstandingWorker._understand → 落库 → 重新读取的完整路径。
"""

from __future__ import annotations

import json

import numpy as np
import pytest


# ---------------------------------------------------------------- 夹具


class _StubProvider:
    """固定返回一段模型文本，不调用真实模型（外部依赖，可替换）。"""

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


def _policy_text(objects_line, *, person_line=None,
                 description="画面里有对象"):
    """按当前输出契约拼一段合成模型输出。"""
    text = ("描述：" + description + "\n"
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


def _run_worker(db, model_text):
    """真实 worker 路径：_understand 会解析→抽取→落库。返回 provider 以便断言调用次数。"""
    from scam.understanding_worker import UnderstandingWorker
    provider = _StubProvider(model_text)
    worker = UnderstandingWorker(db, provider=provider,
                                 model_ref="stub/model",
                                 structured_prompt=True, policy=POLICY)
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    worker._understand({"event_id": "ev1", "frames": [frame],
                        "object_facts": (), "evidence_refs": [],
                        "stage": "onset"})
    return provider


def _read_latest_structured(db):
    """从隔离库读回最新描述的结构化载荷（验证持久化与读取，而非只看内存）。"""
    from scam.event_store import EventStore
    store = EventStore(db)
    try:
        row = store.conn.execute(
            "SELECT payload FROM description_versions"
            " WHERE event_id=? ORDER BY rowid DESC LIMIT 1",
            ("ev1",)).fetchone()
    finally:
        store.close()
    assert row is not None and row[0], "未落库任何描述版本"
    return json.loads(row[0]).get("structured") or {}


def _one_case(db, model_text):
    _run_worker(db, model_text)
    return _read_latest_structured(db)



# ========================= 一、纯非人物对象（含易误判词）


@pytest.mark.parametrize("objects_line", [
    "纸箱 1 个，静止",
    "狗 1 只，趴卧",
    "包裹 2 个，平躺",
    "汽车 1 辆，静止",
])
def test_non_person_objects_do_not_produce_people(event_db, objects_line):
    """纯非人物对象不得产生人数，也不得产生姿态。"""
    structured = _one_case(event_db, _policy_text(objects_line))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured


def test_cardboard_box_with_counter_word_is_not_one_person(event_db):
    """「个」是最容易误判的量词——纸箱 1 个不等于 1 个人。"""
    structured = _one_case(event_db, _policy_text("纸箱 1 个，静止"))
    assert structured["people_count"] is None, \
        "纸箱 1 个被数成了人：%r" % (structured,)


def test_dog_lying_does_not_produce_person_posture(event_db):
    """「趴/卧」是人物高危姿态词，动物的趴卧不得计入人物姿态。"""
    structured = _one_case(event_db, _policy_text("狗 1 只，趴卧"))
    assert structured["postures"] == [], \
        "狗的趴卧污染了人物姿态：%r" % (structured,)
    assert structured.get("posture") is None, structured


def test_non_person_does_not_trigger_high_risk_attention(event_db):
    """动物趴卧不得触发人物高危姿态关注兜底（attend 仍为否）。"""
    from scam.semantic_policy import enforce
    _run_worker(event_db, _policy_text("狗 1 只，趴卧"))
    structured = _read_latest_structured(event_db)
    parsed = {"attend": False, "level": "quiet", "category": "秩序",
              "basis": "可见", "unknown": "无", "problems": []}
    guarded = enforce(parsed, structured, "generic")
    assert guarded["attend"] is False, guarded
    assert "posture:躺" not in (guarded.get("enforced_by") or []), guarded


# ============================ 二、人物与动物/物品混合


def test_mixed_person_and_dog_people_from_person_only(event_db):
    """混合场景：人数与姿态只来自人物主体。"""
    structured = _one_case(
        event_db, _policy_text("人 1 个，站着；狗 1 只，趴卧"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["站"], \
        "狗的趴卧混进了人物姿态：%r" % (structured,)


def test_mixed_person_and_box_ignores_box_state(event_db):
    """物品的平躺不得污染人物姿态。"""
    structured = _one_case(
        event_db, _policy_text("人 1 个，站着；纸箱 1 个，平躺"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["站"], structured


def test_mixed_keeps_full_objects_text(event_db):
    """人物字段干净不能以丢信息为代价：通用对象文本必须完整保留。"""
    structured = _one_case(
        event_db, _policy_text("人 1 个，站着；狗 1 只，趴卧"))
    objects_text = structured.get("objects_text") or ""
    assert "人" in objects_text and "狗" in objects_text, objects_text


# ====================== 三、只有新「对象：」格式且明确有人物


def test_new_format_with_explicit_person_still_works(event_db):
    """新格式里明确提到人物时，人物抽取必须有效（不得一律清空）。"""
    structured = _one_case(event_db, _policy_text("人 1 个，站着"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["站"], structured


def test_new_format_person_lying_triggers_high_risk_attention(event_db):
    """新格式下真人的躺卧必须仍触发高危兜底（这是必须保住的语义）。"""
    from scam.semantic_policy import enforce
    _run_worker(event_db, _policy_text("人 1 个，躺卧"))
    structured = _read_latest_structured(event_db)
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["躺"], structured
    parsed = {"attend": False, "level": "quiet", "category": "秩序",
              "basis": "可见", "unknown": "无", "problems": []}
    guarded = enforce(parsed, structured, "generic")
    assert guarded["attend"] is True, guarded
    assert "posture:躺" in (guarded.get("enforced_by") or []), guarded



# ============================== 四、旧「人：」格式兼容


def test_legacy_person_line_normal_scene(event_db):
    """旧格式「人：」的正常人物分析必须继续有效。"""
    structured = _one_case(event_db, _policy_text("无", person_line="1 个，站着"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["站"], structured
    assert structured.get("people_source") == "人", structured


def test_legacy_person_line_lying_still_escalates(event_db):
    """旧格式人物躺卧的高危兜底不得因本轮隔离而失效。"""
    from scam.semantic_policy import enforce
    _run_worker(event_db, _policy_text("无", person_line="1 个，躺卧"))
    structured = _read_latest_structured(event_db)
    assert structured["postures"] == ["躺"], structured
    parsed = {"attend": False, "level": "quiet", "category": "秩序",
              "basis": "可见", "unknown": "无", "problems": []}
    guarded = enforce(parsed, structured, "generic")
    assert guarded["attend"] is True, guarded


# ========================== 五、「对象：」与「人：」同时存在


def test_explicit_person_line_wins_over_objects_line(event_db):
    """两行同时存在时，明确的人物行不得被通用对象行覆盖。"""
    structured = _one_case(
        event_db, _policy_text("汽车 1 辆", person_line="1 个，躺着"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["躺"], structured
    assert structured.get("people_source") == "人", structured


def test_objects_text_keeps_non_person_when_person_line_present(event_db):
    """人物行优先的同时，通用对象行仍要完整保留。"""
    structured = _one_case(
        event_db, _policy_text("汽车 1 辆，静止", person_line="1 个，站着"))
    objects_text = structured.get("objects_text") or ""
    assert "汽车" in objects_text, objects_text
    assert structured["people_count"] == 1


# ==================== 六、空对象行回退与空输入


def test_empty_objects_line_falls_back_to_person_line(event_db):
    """对象行为空时，人物行仍要被采用（不得因对象行为空而丢人）。"""
    structured = _one_case(event_db, _policy_text("无", person_line="1 个，站着"))
    assert structured["people_count"] == 1, structured
    assert structured["postures"] == ["站"], structured


def test_empty_objects_and_no_person_line_yields_unknown(event_db):
    """对象行为空且无人物行：人物信息保留未知，不编造。"""
    structured = _one_case(event_db, _policy_text("无"))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured


def test_empty_model_text_is_rejected_without_persisting(event_db):
    """空模型输出：产品**拒绝**它（empty_description），不写库、不编造人物。

    实测行为（不是预期）：worker 在 _understand 里对空描述抛 ValueError，
    因此不会产生任何描述版本。这是既有设计——宁可失败也不写入空描述。
    本用例把真实行为固定下来，不为了"看起来更好"去改产品。
    """
    from scam.event_store import EventStore
    with pytest.raises(ValueError) as excinfo:
        _run_worker(event_db, "")
    assert "empty_description" in str(excinfo.value), excinfo.value
    store = EventStore(event_db)
    try:
        count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions WHERE event_id=?",
            ("ev1",)).fetchone()[0]
    finally:
        store.close()
    assert count == 0, "空描述不得落库"


# =============== 七、通用对象文本在落库与读取后仍完整


@pytest.mark.parametrize("objects_line", [
    "纸箱 1 个，静止",
    "狗 1 只，趴卧",
    "汽车 1 辆，静止；包裹 2 个，平躺",
])
def test_objects_text_round_trips_through_storage(event_db, objects_line):
    """通用对象文本必须原样落库并可读回——不能用丢信息换人物字段干净。"""
    _run_worker(event_db, _policy_text(objects_line))
    structured = _read_latest_structured(event_db)
    got = structured.get("objects_text") or ""
    assert got.strip(), "通用对象文本丢失"
    # 原文本里的关键对象词都应还在
    for token in objects_line.replace("，", "；").split("；"):
        head = token.strip().split(" ")[0]
        if head:
            assert head in got, (head, got)
