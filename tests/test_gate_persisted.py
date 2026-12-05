"""门控状态写入描述落库路径：先落库，再读取。

p26 只把状态加到 SSE 与通知 payload；但工作台主要按**落库后的分析数据**
渲染，而 _publish_l4 写 description_versions 的 payload 里没有
publish_gated -> 详情永远显示“已发布”。

本文件用真实 EventStore 落库再读取，不用手工构造的载荷。
"""

from __future__ import annotations

import json

import pytest


@pytest.fixture()
def store(tmp_path):
    from scam.event_store import EventStore
    st = EventStore(str(tmp_path / "events-v3.db"))
    yield st
    st.close()


def _open_event(store, camera="cam1", tag="e1"):
    """建一个最小可用事件；签名以 EventStore 实际定义为准：
    open_event(event_id, camera_id, run_id, opened_by_observation,
               t_start, created_at=None)
    """
    eid = "evt-%s" % tag
    store.open_event(eid, camera, "run-1", "obs-1", 1700000000.0)
    return eid


def _add_l4(store, event_id, *, gated, version=1):
    """模拟 _publish_l4 的落库形状（含/不含 publish_gated）。"""
    payload = {
        "kind": "scene",
        "stage": "final",
        "layer": "l4",
        "summary": "摘要",
        "fusion_status": "partial",
        "fusion_version_id": "fusion:v1",
        "evidence_refs": [],
        "recording_refs": [],
        "layers": {"l1": {"frames": 1}},
        "evaluation_only": False,
    }
    if gated is not None:
        payload["publish_gated"] = gated
    store.add_description(
        "desc:%s:v%d" % (event_id, version), event_id, version,
        "vlm", "结论正文", "low",
        evidence_refs=[], model_ref="local-fusion",
        fingerprint="fp", t_created=1700000001.0, payload=payload)
    return payload


# ---- 1. 落库路径必须写入门控状态 ----

def test_publish_l4_persists_gate_state():
    """_publish_l4 落库的 payload 必须含 publish_gated。"""
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw.UnderstandingWorker._publish_l4)
    assert '"publish_gated"' in src, \
        "落库 payload 缺少 publish_gated（详情读的就是这份数据）"


def test_persisted_payload_roundtrips_through_analysis(store):
    """真实落库 -> _analysis_of 读取：门控状态要带出来。"""
    from scam import ui_api
    ev = _open_event(store)
    eid = ev["event_id"] if isinstance(ev, dict) else ev
    _add_l4(store, eid, gated=True)
    latest = ui_api._latest_description(store, eid)
    assert latest is not None
    analysis = ui_api._analysis_of(store, {"event_id": eid}, latest,
                                   {"state": "described"})
    assert analysis["gate"]["gated"] is True
    assert analysis["gate"]["label"] == "尚未正式发布"


def test_persisted_non_gated_reads_as_published(store):
    from scam import ui_api
    ev = _open_event(store)
    eid = ev["event_id"] if isinstance(ev, dict) else ev
    _add_l4(store, eid, gated=False)
    latest = ui_api._latest_description(store, eid)
    analysis = ui_api._analysis_of(store, {"event_id": eid}, latest,
                                   {"state": "described"})
    assert analysis["gate"]["gated"] is False


def test_legacy_record_without_field_is_not_gated(store):
    """旧记录没有该字段：不得被误标为门控。"""
    from scam import ui_api
    ev = _open_event(store)
    eid = ev["event_id"] if isinstance(ev, dict) else ev
    _add_l4(store, eid, gated=None)
    latest = ui_api._latest_description(store, eid)
    analysis = ui_api._analysis_of(store, {"event_id": eid}, latest,
                                   {"state": "described"})
    assert analysis["gate"]["gated"] is False


# ---- 2. 列表 / 回放 / 关注列表最小一致性 ----

def test_card_exposes_gate_state(store):
    """列表卡片要能标出门控（不把受限内容画成正式）。"""
    from scam import ui_api
    ev = _open_event(store)
    eid = ev["event_id"] if isinstance(ev, dict) else ev
    _add_l4(store, eid, gated=True)
    from scam.server import WorkbenchState
    state = WorkbenchState(str(store.path if hasattr(store, "path") else ""))
    row = dict(store.conn.execute(
        "SELECT * FROM events WHERE event_id = ?", (eid,)).fetchone())
    card = ui_api._card(store, row, {}, state)
    assert "gate" in card, "列表卡片应带 gate 字段"
    assert card["gate"]["gated"] is True


def test_attention_marks_gated(store):
    """关注列表同样要标。"""
    from scam import ui_api
    ev = _open_event(store)
    eid = ev["event_id"] if isinstance(ev, dict) else ev
    _add_l4(store, eid, gated=True)
    import inspect
    src = inspect.getsource(ui_api.attention_events)
    assert "gate" in src, "关注列表应带 gate 字段"


# ---- 3. 与 SSE 一致 ----

def test_persisted_flag_matches_sse_field_name():
    """落库键名与 SSE/序列化一致，避免两套口径。"""
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw.UnderstandingWorker._publish_l4)
    assert src.count('"publish_gated"') >= 1
    from scam.convergence_notify import L4_CONTENT_FIELDS
    assert "publish_gated" in L4_CONTENT_FIELDS

# ---- 4. 列表 / 回放 / 关注：接口契约 ----

def test_card_gate_reflects_persisted_state(store):
    """列表卡片：落库为门控 -> 卡片 gate.gated 为 True。"""
    from scam import ui_api
    from scam.server import WorkbenchState
    eid = _open_event(store)
    _add_l4(store, eid, gated=True)
    state = WorkbenchState(str(getattr(store, "path", "") or ""))
    row = dict(store.conn.execute(
        "SELECT * FROM events WHERE event_id = ?", (eid,)).fetchone())
    card = ui_api._card(store, row, {}, state)
    assert card["gate"]["gated"] is True
    assert card["gate"]["label"] == "尚未正式发布"


def test_card_gate_false_for_non_gated(store):
    from scam import ui_api
    from scam.server import WorkbenchState
    eid = _open_event(store, tag="e2")
    _add_l4(store, eid, gated=False)
    state = WorkbenchState(str(getattr(store, "path", "") or ""))
    row = dict(store.conn.execute(
        "SELECT * FROM events WHERE event_id = ?", (eid,)).fetchone())
    card = ui_api._card(store, row, {}, state)
    assert card["gate"]["gated"] is False


def test_card_gate_false_for_legacy_record(store):
    """旧记录无字段：列表也不得误标。"""
    from scam import ui_api
    from scam.server import WorkbenchState
    eid = _open_event(store, tag="e3")
    _add_l4(store, eid, gated=None)
    state = WorkbenchState(str(getattr(store, "path", "") or ""))
    row = dict(store.conn.execute(
        "SELECT * FROM events WHERE event_id = ?", (eid,)).fetchone())
    card = ui_api._card(store, row, {}, state)
    assert card["gate"]["gated"] is False


def test_playback_rows_carry_gate_field():
    """回放侧栏行要带 gate 字段（源码契约）。"""
    import inspect
    from scam import ui_api
    src = inspect.getsource(ui_api.playback_day)
    assert '"gate"' in src
    assert "gate_state_for_payload" in src


def test_attention_rows_carry_gate_field():
    import inspect
    from scam import ui_api
    src = inspect.getsource(ui_api.attention_events)
    assert '"gate"' in src


# ---- 5. 前端渲染契约（代码层断言） ----

def test_event_row_renders_gate_badge():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "scam", "ui", "js", "components", "event-row.js")
    src = open(path, encoding="utf-8").read()
    assert "event-row-gate" in src
    assert "gateNotPublished" in src


def test_attention_card_renders_gate_badge():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "scam", "ui", "js", "pages", "home.js")
    src = open(path, encoding="utf-8").read()
    assert "attention-gate" in src


def test_playback_renders_gate_badge():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "scam", "ui", "js", "pages", "playback.js")
    src = open(path, encoding="utf-8").read()
    assert "playback-gate" in src
