"""GET /api/ui/events/<id>/links（解法②「合成/拆开」最小只读查询面）端点测试。

与 test_analyze_endpoints.py 同口径：进程内最小 _Handler 直驱
WorkbenchHandler，不经网络栈。数据库用 tmp_path 下真实 EventStore
（真实建表与查询），link 经 EventStore.add_event_link 登记。
"""

import io
import json
from types import SimpleNamespace

from scam.event_store import EventStore
from scam.server import WorkbenchHandler, WorkbenchState


class _Handler(WorkbenchHandler):
    """绕过网络栈的最小 Handler 驱动（与既有测试同口径）。"""

    def __init__(self, method, path, obj=None, state=None, headers=None):
        self.command = method
        self.path = path
        payload = json.dumps(obj).encode() if obj is not None else b""
        self.headers = {"Content-Length": str(len(payload))}
        self.headers.update(headers or {})
        self.rfile = io.BytesIO(payload)
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
        return SimpleNamespace(state=self._state)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def body_json(self):
        raw = self.wfile.getvalue()
        start = raw.find(b"{")
        return json.loads(raw[start:]) if start >= 0 else {}


def _get(state, path):
    handler = _Handler("GET", path, None, state)
    handler.do_GET()
    return handler.body_json(), handler.status


def _insert_event(store, event_id, camera_id, run_id, *, state="closed",
                  end_reason="quiesce_gap", t_start=1764633600.0,
                  t_last=1764633650.0):
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, end_reason, opened_by_observation, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, run_id, t_start, t_last, state, end_reason,
         "change", t_start, t_last))
    store.conn.commit()


def _seed_split_pair(store):
    """种一对被静默间隔拆开的事件（A 闭合 quiesce_gap，B 开放）+ 一条关联。"""
    _insert_event(store, "ev-a", "cam-1", "run-1", state="closed",
                  end_reason="quiesce_gap", t_start=1764633600.0,
                  t_last=1764633650.0)
    _insert_event(store, "ev-b", "cam-1", "run-1", state="open",
                  end_reason=None, t_start=1764633660.0,
                  t_last=1764633700.0)
    assert store.add_event_link(
        "ev-a", "ev-b", "quiesce_split", "静默间隔 10.0s 拆分") is True


def test_links_lists_and_describes_from_both_sides(tmp_path):
    """有 link：双向各查一次，links 结构如实，described 两端事件基本字段齐。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    try:
        _seed_split_pair(store)
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = db

        for queried in ("ev-a", "ev-b"):
            payload, status = _get(
                state, "/api/ui/events/%s/links" % queried)
            assert status == 200
            assert payload["event_id"] == queried
            assert len(payload["links"]) == 1
            link = payload["links"][0]
            assert link["kind"] == "quiesce_split"
            assert link["reason"] == "静默间隔 10.0s 拆分"
            assert link["a_event_id"] == "ev-a"
            assert link["b_event_id"] == "ev-b"
            assert len(payload["described"]) == 1
            desc = payload["described"][0]
            assert desc["linked"] is True
            assert desc["kind"] == "quiesce_split"
            assert desc["a"]["event_id"] == "ev-a"
            assert desc["b"]["event_id"] == "ev-b"
            # 两端事件基本字段如实（不伪造）：闭合端带 end_reason，开放端 state=open
            assert desc["a"]["state"] == "closed"
            assert desc["a"]["end_reason"] == "quiesce_gap"
            assert desc["a"]["t_start"] == 1764633600.0
            assert desc["b"]["state"] == "open"
            assert desc["b"]["t_start"] == 1764633660.0
    finally:
        store.close()


def test_links_event_without_links_returns_empty(tmp_path):
    """事件存在但无任何关联：links/described 如实空列表，不伪造。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    try:
        _insert_event(store, "ev-solo", "cam-1", "run-1")
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = db
        payload, status = _get(state, "/api/ui/events/ev-solo/links")
        assert status == 200
        assert payload == {"event_id": "ev-solo",
                           "links": [], "described": []}
    finally:
        store.close()


def test_links_unknown_event_returns_404(tmp_path):
    """库已接线但事件不存在：404，不假装空关联。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    try:
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = db
        payload, status = _get(state, "/api/ui/events/ev-missing/links")
        assert status == 404
        assert payload == {"error": "event not found"}
    finally:
        store.close()


def test_links_without_convergence_db_returns_empty(tmp_path):
    """未接线 convergence_db：如实空列表（200），不伪造关联。"""
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    payload, status = _get(state, "/api/ui/events/ev-a/links")
    assert status == 200
    assert payload == {"event_id": "ev-a", "links": [], "described": []}


def test_links_store_failure_reports_empty(tmp_path):
    """store 异常（库文件不可用）：如实空列表 200，不伪造、不 500 假象。"""
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    bad_db = tmp_path / "garbage.db"
    bad_db.write_bytes(b"this is not a sqlite database" * 8)
    state.convergence_db = str(bad_db)
    payload, status = _get(state, "/api/ui/events/ev-a/links")
    assert status == 200
    assert payload["links"] == []
    assert payload["described"] == []


def test_links_multiple_links_listed_in_order(tmp_path):
    """一个事件参与多条关联：按登记顺序全列，described 一一对应。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    try:
        _insert_event(store, "ev-a", "cam-1", "run-1")
        _insert_event(store, "ev-b", "cam-1", "run-1", t_start=1764633660.0,
                      t_last=1764633700.0)
        _insert_event(store, "ev-c", "cam-1", "run-1", t_start=1764633720.0,
                      t_last=1764633760.0)
        assert store.add_event_link("ev-a", "ev-b", "quiesce_split",
                                    "gap 10.0s") is True
        assert store.add_event_link("ev-c", "ev-a", "quiesce_split",
                                    "gap 20.0s") is True
        state = WorkbenchState(str(tmp_path / "workbench.db"),
                               config_path=str(tmp_path / "cameras.json"))
        state.convergence_db = db
        payload, status = _get(state, "/api/ui/events/ev-a/links")
        assert status == 200
        assert [l["a_event_id"] for l in payload["links"]] == ["ev-a", "ev-c"]
        assert [l["b_event_id"] for l in payload["links"]] == ["ev-b", "ev-a"]
        assert len(payload["described"]) == 2
        assert payload["described"][0]["b"]["event_id"] == "ev-b"
        assert payload["described"][1]["a"]["event_id"] == "ev-c"
    finally:
        store.close()
