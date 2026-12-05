"""明确非人物主体优先于参照物放行（第 42 轮回归）。

p41 引入了参照物放行规则（含「旁/附近」+ 动作词 → 视为人物主体的延续描述），
但它没有区分「非人物词在做动作」与「非人物词只是地点参照」，于是：

  `人 1 个站着；狗 1 只趴卧在汽车旁`
    「狗 1 只趴卧在汽车旁」同时含参照词「旁」和动作词「趴卧」→ 被放行吸收
    → 狗的趴卧变成人物躺姿，并触发人物高危姿态兜底 ❌

修复：吸收判断有**先后**——
  ① 明确的新非人物主体（非人物词出现在动作词之前）→ 立刻结束吸收；
  ② 无非人物主体词 → 人物的状态描述；
  ③ 有非人物词但只是参照物 → 放行（保住「躺在汽车旁」的真人躺卧）。

**关注结果直接读生产落库值**：worker 把 enforce() 后的 attention 写进描述 payload，
这里从隔离库读，不重新调用 enforce() 代替验证。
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
    """真实 worker → 落库 → 读回 (structured, attention)。

    attention 是 worker 写入的生产结果，不从 structured 重算。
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


# ===================== 一、本轮修复点：明确非人物主体优先


def test_dog_lying_beside_car_does_not_pollute_person(event_db):
    """「狗 1 只趴卧在汽车旁」同时含参照词与动作词，不得吸收到人物。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个站着；狗 1 只趴卧在汽车旁"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], \
        "狗的趴卧污染了人物姿态：%r" % (structured,)
    assert attention.get("attend") is False, attention
    assert "posture:躺" not in (attention.get("enforced_by") or []), attention


def test_dog_lying_beside_car_keeps_all_objects(event_db):
    """修复不得以丢信息为代价：狗与汽车都留在通用对象文本里。"""
    structured, _att = _run_and_read(
        event_db, _policy_text("人 1 个站着；狗 1 只趴卧在汽车旁"))
    objects_text = structured.get("objects_text") or ""
    assert "狗" in objects_text, objects_text
    assert "汽车" in objects_text, objects_text


def test_animal_action_after_reference_not_absorbed(event_db):
    """「狗在汽车旁；趴卧」：后续动物动作不接回前一个人物。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个站着；狗 1 只在汽车旁；趴卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], structured
    assert attention.get("attend") is False, attention


def test_person_lying_beside_car_still_escalates(event_db):
    """参照物放行必须保住：「人 1 个，躺在汽车旁」的真人躺卧与高危兜底。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，躺在汽车旁"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], structured
    assert attention.get("attend") is True, attention
    assert "posture:躺" in (attention.get("enforced_by") or []), attention


def test_person_lying_beside_car_keeps_car_object(event_db):
    structured, _att = _run_and_read(
        event_db, _policy_text("人 1 个，躺在汽车旁"))
    assert "汽车" in (structured.get("objects_text") or "")



# ============= 二、p40 / p41 代表场景回归（不弱化断言）


def test_conjunction_mixed_still_isolated(event_db):
    """p41 同句隔离：「人 1 个站着和狗 1 只趴卧」。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个站着和狗 1 只趴卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], structured
    assert attention.get("attend") is False, attention


def test_human_shaped_board_still_not_person(event_db):
    """p41 立牌识别：「人形立牌 1 个，平躺」不算人。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("人形立牌 1 个，平躺"))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured
    assert attention.get("attend") is False, attention
    assert "人形立牌" in (structured.get("objects_text") or "")


@pytest.mark.parametrize("objects_line", [
    "纸箱 1 个，静止",
    "狗 1 只，趴卧",
    "包裹 2 个，平躺",
])
def test_p40_non_person_scenes_unchanged(event_db, objects_line):
    structured, attention = _run_and_read(
        event_db, _policy_text(objects_line))
    assert structured.get("people_count") is None, structured
    assert structured.get("postures") == [], structured
    assert attention.get("attend") is False, attention


def test_p40_real_person_lying_unchanged(event_db):
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，躺卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], structured
    assert attention.get("attend") is True, attention


def test_p40_separated_mixed_unchanged(event_db):
    structured, attention = _run_and_read(
        event_db, _policy_text("人 1 个，站着；狗 1 只，趴卧"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["站"], structured
    assert attention.get("attend") is False, attention


def test_p40_person_line_priority_unchanged(event_db):
    """旧「人：」行继续优先用于人物分析。"""
    structured, attention = _run_and_read(
        event_db, _policy_text("汽车 1 辆", person_line="1 个，躺着"))
    assert structured.get("people_count") == 1, structured
    assert structured.get("postures") == ["躺"], structured
    assert attention.get("attend") is True, attention
    assert "汽车" in (structured.get("objects_text") or "")


# ==================== 三、判断优先级：单元级定位（辅助，不替代）


@pytest.mark.parametrize("clause,expect_actor", [
    ("狗 1 只趴卧在汽车旁", True),   # 狗在动作词之前 → 主体
    ("狗 1 只在汽车旁", True),       # 有非人物词无动作 → 保守当主体
    ("躺在汽车旁", False),           # 动作在前、汽车在后 → 参照
    ("站着在门旁", False),           # 同上
])
def test_non_person_actor_detection(clause, expect_actor):
    """主体识别优先于参照物放行：按"非人物词是否在动作词之前"判断。"""
    from scam.semantic_policy import _non_person_is_actor
    assert _non_person_is_actor(clause) is expect_actor, clause


def test_reference_only_still_true_for_person_clause():
    """参照物放行规则本身未被删除——「躺在汽车旁」仍满足它。"""
    from scam.semantic_policy import _is_reference_only
    assert _is_reference_only("躺在汽车旁") is True
    # 但狗的趴卧同时满足参照词+动作词，靠 _non_person_is_actor 挡在前面
    assert _is_reference_only("狗 1 只趴卧在汽车旁") is True
