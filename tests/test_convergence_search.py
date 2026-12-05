"""按描述检索事件：语义描述要能参与"拿特征找人"，而不只是展示。"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _seed(tmp_path):
    """三个事件：两个提到白色上衣，一个提到黑色车辆。"""
    db = tmp_path / "events.db"
    ids = []
    with EventStore(str(db)) as store:
        # 时间拉开到合并窗口之外：否则同一相机的多次观察会被并成一个事件，
        # 检索用例就变成在测合并而不是在测检索。
        for index, text in enumerate((
                "一名穿白色上衣的男子走过门口",
                "一名穿白色上衣、背着灰色背包的男子停留",
                "一辆黑色车辆停在路边")):
            decisions = EventProjector(store).observe(Observation.build(
                camera_id="cam1" if index < 2 else "cam2",
                run_id="r%d" % index, kind="motion",
                observed_at=1000.0 + index * 600, frame_id="f%d" % index))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            store.add_description(
                "desc:%s:v1" % event_id, event_id, 1, "vlm", text, "low",
                model_ref="fake", t_created=1000.0 + index * 600)
            ids.append(event_id)
    return db, ids


def _state(tmp_path, db):
    from scam.server import WorkbenchState
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    return state


def test_single_term_matches(tmp_path):
    db, ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("白色")
    assert payload["available"] is True
    assert payload["matched"] == 2
    assert {row["event_id"] for row in payload["events"]} == set(ids[:2])


def test_multi_term_requires_all(tmp_path):
    """多词按 AND：'白色 背包' 只命中同时具备两者的那条。"""
    db, ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("白色 背包")
    assert payload["matched"] == 1
    assert payload["events"][0]["event_id"] == ids[1]


def test_camera_filter(tmp_path):
    db, _ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("黑色", camera="cam1")
    assert payload["matched"] == 0
    payload = state.search_convergence_events("黑色", camera="cam2")
    assert payload["matched"] == 1


def test_empty_query_is_rejected_not_wildcarded(tmp_path):
    """空查询不能变成"全部命中"。"""
    db, _ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("   ")
    assert payload["matched"] == 0
    assert payload["reason"] == "empty_query"


def test_no_match(tmp_path):
    db, _ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("红色雨伞")
    assert payload["matched"] == 0
    assert payload["events"] == []


def test_result_carries_descriptions_and_frame(tmp_path):
    db, ids = _seed(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("白色 背包")
    row = payload["events"][0]
    assert row["camera"] == "cam1"
    assert row["descriptions"], "命中事件必须带上匹配到的描述原文"
    assert row["descriptions"][0]["text"].startswith("一名穿白色上衣")
    assert "frame_evidence_id" in row


def test_unavailable_without_convergence_db(tmp_path):
    from scam.server import WorkbenchState
    state = WorkbenchState(str(tmp_path / "old.db"))
    payload = state.search_convergence_events("白色")
    assert payload["available"] is False


def _serve(tmp_path, db):
    from scam.server import WorkbenchServer
    state = _state(tmp_path, db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, "http://%s:%d" % server.server_address[:2]


def test_http_search_endpoint(tmp_path):
    db, _ids = _seed(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        import urllib.parse
        url = base + "/api/convergence/search?q=" + urllib.parse.quote("白色 上衣")
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert payload["matched"] == 2
    finally:
        server.shutdown()
        server.server_close()


def test_http_rejects_bad_limit(tmp_path):
    db, _ids = _seed(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(base + "/api/convergence/search?q=x&limit=abc",
                                   timeout=15)
        assert excinfo.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_global_search_box_targets_events_page():
    """检索入口仍在：旧页面控件退场，改为顶栏全局搜索框 + 事件页 q 参数。

    旧界面退场，等价约束落在 ``js/components/search-box.js`` /
    ``js/components/topbar.js`` / ``js/pages/events.js``：
    回车把关键词 ``q`` 交给事件路由，事件页再原样传给 ``/api/ui/events``。
    """
    from tests.ui_assets import all_ui_text, read_ui_js

    search = read_ui_js("components/search-box.js")
    topbar = read_ui_js("components/topbar.js")
    events = read_ui_js("pages/events.js")
    api = read_ui_js("api.js")

    # 顶栏渲染全局搜索框；回车把 q 交给事件页路由。
    assert "import { searchBox } from './search-box.js';" in topbar
    assert "searchBox({ placeholder, value: opts.searchValue || ''," in topbar
    assert "navigate(buildQuery({ q: text }, '#/events'))" in search
    # 事件页把 q 原样传给统一事件投影接口。
    assert "q: filters.q || undefined" in events
    assert "api.uiEvents(queryFor(filters, cursor))" in events
    assert "uiEvents: (params) => request(`/api/ui/events${query(params)}`)" in api
    # 旧单文件页面的检索控件不再出现在任何界面文件里。
    ui = all_ui_text()
    assert 'id="semantic-search"' not in ui
    assert 'id="search-q"' not in ui


# -- 结构化筛选：人数/姿态 -------------------------------------------
def _seed_structured(tmp_path):
    """两个事件：一个躺着 1 人，一个站着 2 人。"""
    db = tmp_path / "events.db"
    ids = []
    cases = [
        ("一个人躺在地板上", {"people_count": 1, "postures": ["躺"],
                                       "posture": "躺", "relations": "无"}),
        ("两个人站在门口交谈", {"people_count": 2, "postures": ["站"],
                                "posture": None, "relations": "面对面"}),
    ]
    with EventStore(str(db)) as store:
        for index, (text, structured) in enumerate(cases):
            decisions = EventProjector(store).observe(Observation.build(
                camera_id="cam1", run_id="r%d" % index, kind="motion",
                observed_at=1000.0 + index * 600, frame_id="f%d" % index))
            event_id = [d.event_id for d in decisions
                        if d.action == "opened"][-1]
            store.add_description(
                "desc:%s:v1" % event_id, event_id, 1, "vlm", text, "low",
                model_ref="m", t_created=1000.0 + index * 600,
                payload={"structured": structured})
            ids.append(event_id)
    return db, ids


def test_search_filters_by_posture(tmp_path):
    db, ids = _seed_structured(tmp_path)
    state = _state(tmp_path, db)
    # 先确认不加筛选时两条都命中，再验证姿态筛选真的起作用
    assert state.search_convergence_events("人")["matched"] == 2
    payload = state.search_convergence_events("人", posture="躺")
    assert payload["matched"] == 1
    assert payload["events"][0]["event_id"] == ids[0]
    assert payload["events"][0]["structured"]["postures"] == ["躺"]


def test_search_filters_by_people_min(tmp_path):
    db, ids = _seed_structured(tmp_path)
    state = _state(tmp_path, db)
    payload = state.search_convergence_events("人", people_min=2)
    assert payload["matched"] == 1
    assert payload["events"][0]["event_id"] == ids[1]


def test_events_list_carries_structured(tmp_path):
    db, ids = _seed_structured(tmp_path)
    state = _state(tmp_path, db)
    payload = state.convergence_events(limit=10)
    assert payload["available"] is True
    by_id = {row["event_id"]: row for row in payload["events"]}
    assert by_id[ids[0]]["structured"]["posture"] == "躺"
    assert by_id[ids[1]]["structured"]["people_count"] == 2


def test_http_search_accepts_posture_and_rejects_bad_people(tmp_path):
    import urllib.error
    import urllib.parse
    db, ids = _seed_structured(tmp_path)
    server, base = _serve(tmp_path, db)
    try:
        url = (base + "/api/convergence/search?q=" + urllib.parse.quote("人")
               + "&posture=" + urllib.parse.quote("躺"))
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert payload["matched"] == 1
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(base + "/api/convergence/search?q=x&people_min=abc",
                                   timeout=15)
        assert excinfo.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_structured_filters_are_backend_only():
    """旧页面的人数/姿态筛选控件退场；它们只作为检索接口参数存在。

    接口行为已由 ``test_search_filters_by_posture`` /
    ``test_search_filters_by_people_min`` /
    ``test_http_search_accepts_posture_and_rejects_bad_people`` 覆盖；
    新事件页只保留日期/摄像头/类别/确认状态 + 关键词 q。
    """
    from tests.ui_assets import all_ui_text, read_ui_js

    events = read_ui_js("pages/events.js")
    for legacy in ("posture", "people_min", "structuredChips"):
        assert legacy not in events, "结构化筛选不应再作为事件页的主筛选"
    ui = all_ui_text()
    assert 'id="search-posture"' not in ui
    assert 'id="search-people"' not in ui
    assert "structuredChips" not in ui
    # 事件页保留的仍是通用筛选 + 关键词。
    assert "q: filters.q || undefined" in events
    assert "camera: filters.camera || undefined" in events
    assert "category: filters.category || undefined" in events
