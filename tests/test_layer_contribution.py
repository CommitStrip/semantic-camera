"""分层贡献统计：只报可核对的事实，样本不足时不给结论。"""

import json

from scam.event_store import EventStore
from scam.layer_contribution import MIN_SAMPLE, collect, render_text


def _store(tmp_path):
    return EventStore(str(tmp_path / "events.db"))


def _event(store, event_id, camera="cam1"):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, state, t_start,"
        " t_last, t_end, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,'closed',1.0,2.0,2.0,'obs-1',1.0,2.0)",
        (event_id, camera, "run1"))
    store.conn.commit()


def _desc(store, event_id, version, text, payload, model_ref=None,
          source="vlm"):
    store.add_description("desc:%s:v%d" % (event_id, version), event_id,
                          version, source, text, "low",
                          model_ref=model_ref,
                          payload=payload)


def _layers(l2_used, l2_status="ok", relations=1):
    """新版分层记录（描述 payload 的 layers 字段）。"""
    return {"l1": {"frames": 2},
            "l2": {"status": l2_status, "used": l2_used,
                   "relations": [{}] * relations},
            "l3_calls": 1}


def test_missing_db_is_reported_not_faked(tmp_path):
    report = collect(str(tmp_path / "nope.db"))
    assert report["available"] is False
    assert report["reason"] == "db_missing"
    assert "不可用" in render_text(report)


def test_l1_share_when_facts_reach_final_description(tmp_path):
    store = _store(tmp_path)
    try:
        for index in range(3):
            event_id = "e%d" % index
            _event(store, event_id)
            _desc(store, event_id, 1, "有人经过",
                  {"object_facts": ["person"]})
    finally:
        store.close()
    report = collect(str(tmp_path / "events.db"))
    assert report["layers"]["L1"]["in_final"] == 3
    assert report["layers"]["L1"]["share"] == 1.0
    assert report["layers"]["L2"]["share"] == 0.0


def test_not_attempted_is_distinct_from_attempted_failed(tmp_path):
    """没跑过 L2 与"跑了但失败"必须分开：前者是 0，后者是失败原因计数。"""
    store = _store(tmp_path)
    try:
        _event(store, "e1")
        _desc(store, "e1", 1, "有人经过", {"object_facts": ["person"]})
        _event(store, "e2")
        _desc(store, "e2", 1, "有人经过", {
            "object_facts": ["person"],
            "layers": _layers(False, "skipped_unavailable")})
    finally:
        store.close()
    report = collect(str(tmp_path / "events.db"))
    l2 = report["layers"]["L2"]
    assert l2["attempted"] == 1
    assert l2["succeeded"] == 0
    assert l2["skipped"] == 1
    assert l2["failure_details"] == {"skipped_unavailable": 1}


def test_narrative_and_final_record_counted(tmp_path):
    store = _store(tmp_path)
    try:
        _event(store, "e1")
        _desc(store, "e1", 1, "有人经过", {"object_facts": ["person"]})
        _desc(store, "e1", 2, "有人经过，随后离开",
              {"layer": "narrative"})
        _event(store, "e2")
        _desc(store, "e2", 1, "有人", {"object_facts": ["person"]})
        _desc(store, "e2", 2, "一个人提着包从画面右侧走入",
              {"stage": "final", "layer": "l4"}, model_ref="local-fusion")
    finally:
        store.close()
    report = collect(str(tmp_path / "events.db"))
    # e1 的最终条（v2）本身就是叙事；e2 的最终条是 L4 整理结果。
    assert report["layers"]["L3"]["in_final"] == 1
    assert report["layers"]["L3"]["share"] == 0.5
    assert report["layers"]["L4"]["in_final"] == 1
    assert report["layers"]["L4"]["longer_than_v1"] == 1


def test_small_sample_refuses_to_conclude(tmp_path):
    store = _store(tmp_path)
    try:
        _event(store, "e1")
        _desc(store, "e1", 1, "有人", {"object_facts": ["person"]})
    finally:
        store.close()
    report = collect(str(tmp_path / "events.db"))
    assert MIN_SAMPLE > 1
    assert any(w.startswith("sample_small") for w in report["warnings"])
    assert "样本不足" in render_text(report)


def test_report_is_json_serialisable(tmp_path):
    store = _store(tmp_path)
    try:
        _event(store, "e1")
        _desc(store, "e1", 1, "有人", {"object_facts": ["person"]})
    finally:
        store.close()
    report = collect(str(tmp_path / "events.db"))
    assert json.dumps(report, ensure_ascii=False)


def test_l2_counts_only_when_it_reaches_the_final_record(tmp_path):
    """L2 成功且经 L4 整理进最终记录才计入；成功但最终条是另一版则不计。"""
    store = _store(tmp_path)
    try:
        _event(store, "e1")
        _desc(store, "e1", 1, "有人", {"object_facts": ["person"]})
        _desc(store, "e1", 2, "一个人提着包走入",
              {"stage": "final", "layer": "l4",
               "layers": _layers(True)}, model_ref="local-fusion")
        _event(store, "e2")
        _desc(store, "e2", 1, "有人", {
            "object_facts": ["person"], "layers": _layers(True)})
    finally:
        store.close()
    l2 = collect(str(tmp_path / "events.db"))["layers"]["L2"]
    assert l2["succeeded"] == 2
    assert l2["in_final"] == 1
    assert l2["share"] == 0.5
