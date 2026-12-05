"""场所事实：带来源与时效，检索注入而不是全量塞进提示词。"""

from __future__ import annotations

import time

import pytest

from scam.event_store import EventStore
from scam.venue_facts import add, as_memories, delete, list_facts


def _db(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    return db


def test_add_and_list(tmp_path):
    db = _db(tmp_path)
    add(str(db), key="家里有只黑猫", value="常在沙发上，不是入侵者",
        camera_id="cam1", source="owner")
    facts = list_facts(str(db), camera_id="cam1")
    assert len(facts) == 1
    assert facts[0]["key"] == "家里有只黑猫"
    assert facts[0]["source"] == "owner"


def test_rejects_empty_or_oversized(tmp_path):
    db = _db(tmp_path)
    with pytest.raises(ValueError):
        add(str(db), key="  ", value="x")
    with pytest.raises(ValueError):
        add(str(db), key="k", value="")
    with pytest.raises(ValueError):
        add(str(db), key="k" * 200, value="v")


def test_expired_facts_are_hidden_but_retrievable(tmp_path):
    """过期事实默认不再注入，但仍可查出来供人核对。"""
    db = _db(tmp_path)
    past = time.time() - 2 * 86400      # 两天前创建、保留一天 → 已过期
    add(str(db), key="临时施工", value="今天有工人在", ttl_days=1, now=past)
    assert list_facts(str(db), camera_id="cam1") == []
    assert len(list_facts(str(db), camera_id="cam1",
                          include_expired=True)) == 1


def test_camera_scoping_includes_global_facts(tmp_path):
    db = _db(tmp_path)
    add(str(db), key="全局", value="整栋楼都适用")
    add(str(db), key="专属", value="仅 cam1", camera_id="cam1")
    add(str(db), key="别处", value="仅 cam2", camera_id="cam2")
    keys = {fact["key"] for fact in list_facts(str(db), camera_id="cam1")}
    assert keys == {"全局", "专属"}


def test_delete_reports_truthfully(tmp_path):
    db = _db(tmp_path)
    fact_id = add(str(db), key="k", value="v")
    assert delete(str(db), fact_id) is True
    assert delete(str(db), fact_id) is False


def test_as_memories_dedupes_by_key(tmp_path):
    db = _db(tmp_path)
    add(str(db), key="后门", value="22 点锁")
    time.sleep(0.01)
    add(str(db), key="后门", value="23 点锁")
    memories = as_memories(str(db), camera_id="cam1")
    assert len(memories) == 1
    assert "23 点锁" in memories[0]["text"]      # 新值优先，不并列


def test_as_memories_caps_limit(tmp_path):
    db = _db(tmp_path)
    for index in range(8):
        add(str(db), key="k%d" % index, value="v%d" % index)
    assert len(as_memories(str(db), limit=3)) == 3


def test_missing_db_is_safe(tmp_path):
    assert list_facts(str(tmp_path / "nope.db")) == []
    assert as_memories(str(tmp_path / "nope.db")) == []
    assert delete(str(tmp_path / "nope.db"), "x") is False


# -- 生产路径：事实真的进了提示词 -------------------------------------
def test_worker_injects_venue_facts_into_prompt(tmp_path):
    """事实层必须真的被检索并写进提示词，而不只是存在库里。"""
    import time as _time

    import numpy as np

    from scam.event_projector import EventProjector
    from scam.observation import Observation
    from scam.understanding_worker import UnderstandingWorker
    from scam.venue_facts import add

    db = tmp_path / "events.db"
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
    add(str(db), key="家里有只黑猫", value="常在沙发上，不是入侵者",
        camera_id="cam1")
    prompts = []

    class P:
        def understand_frames(self, prompt, frames, meta=None):
            prompts.append(prompt)
            return {"text": "描述：一只黑猫在沙发上\n人：无\n关系：无\n"
                            "关注：否\n等级：提示\n类别：其他\n"
                            "依据：猫在沙发上\n不确定：无"}

    worker = UnderstandingWorker(str(db), P(), model_ref="m",
                                 policy={"role": "nanny",
                                         "facts_db": str(db)})
    worker.start()
    try:
        worker.submit(event_id, np.zeros((360, 640, 3), np.uint8))
        deadline = _time.monotonic() + 8
        while _time.monotonic() < deadline:
            if worker.status().get("ok") or worker.status().get("failed"):
                break
            _time.sleep(0.02)
    finally:
        worker.close()
    assert prompts, "没有产生模型调用"
    assert "家里有只黑猫" in prompts[0]
    assert "[记忆·owner]" in prompts[0]
