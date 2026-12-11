"""解法④ 事件详情透出 reread 块（补读段/回看证据）端点测试。

与 test_analyze_endpoints / test_ui_contract 同口径：进程内最小 _Handler
直驱 WorkbenchHandler，不经网络栈。数据库用 tmp_path 下真实 EventStore
（真实建表与查询），事件 payload reread 块经 json.dumps 写入 events.payload
（或经 EventStore.merge_event_payload 真实写路径），再 GET /api/ui/events/<id>
断言透出语义：payload 缺失 / 无 reread 键 / 解析失败 / 非 JSON 对象 →
reread 如实 None，不伪造、不崩。

跑法：python -m pytest tests/test_event_detail_reread.py -q
"""

import io
import json
from types import SimpleNamespace

import pytest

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


@pytest.fixture()
def wired(tmp_path):
    """真 EventStore（convergence 库）+ 真 WorkbenchState 接线。"""
    db = str(tmp_path / "convergence.db")
    store = EventStore(db)
    state = WorkbenchState(str(tmp_path / "workbench.db"),
                           config_path=str(tmp_path / "cameras.json"))
    state.convergence_db = db
    return {"state": state, "store": store, "db": db, "tmp": tmp_path}


def _insert_run(store, run_id, camera_id, *, mode="live", source_ref=None):
    store.conn.execute(
        "INSERT INTO runs (run_id, camera_id, mode, source_ref, time_kind,"
        " state, started_at, frames, payload) VALUES (?,?,?,?,?,?,?,?,?)",
        (run_id, camera_id, mode, source_ref, "host_receive", "completed",
         1764633600.0, 3, "{}"))
    store.conn.commit()


def _insert_event(store, event_id, camera_id, run_id, *, payload=None):
    """种事件；payload 原样写入 events.payload（None 即 NULL）。"""
    store.conn.execute(
        "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
        " state, opened_by_observation, created_at, updated_at, payload)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (event_id, camera_id, run_id, 1764633600.0, 1764633700.0,
         "closed", "change", 1764633600.0, 1764633700.0, payload))
    store.conn.commit()


# 与 nvr_runtime._reread_store_frames 落账形态一致（解法④字段全集）
_COMPLETED_REREAD = {
    "trigger": "state_changed_without_process",
    "first_state": "present",
    "latest_state": "absent",
    "middle_count": 0,
    "source_path": "/movies/clip.mp4",
    "status": "completed",
    "seconds": [3.0, 5.0, 7.0],
    "saved_evidence": [
        {"evidence_id": "evd-1", "second": 3.0},
        {"evidence_id": "evd-2", "second": 5.0},
    ],
    "unsaved_seconds": [7.0],
    "unconfirmed": "状态前后不同且未拍到过程；谁/什么造成变化仍未确认",
    "note": "第一版启发式，真实素材未测",
}


def test_event_detail_exposes_full_reread_block(wired):
    """payload reread 块字段全集合：GET /api/ui/events/<id> 如实透出。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"reread": _COMPLETED_REREAD},
                                     ensure_ascii=False))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    reread = payload.get("reread")
    assert isinstance(reread, dict)
    for key, expected in _COMPLETED_REREAD.items():
        assert reread[key] == expected, key
    # 其余详情合同不受影响
    assert payload["event_id"] == "ev-1"
    assert payload["camera"] == "cam-1"


def test_event_detail_reread_via_merge_event_payload(wired):
    """真实写路径：EventStore.merge_event_payload 只补 reread 键、
    不覆盖 payload 其它键；详情透出该块。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"keep_me": 1}, ensure_ascii=False))
    assert store.merge_event_payload("ev-1", {"reread": _COMPLETED_REREAD})
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload["reread"] == _COMPLETED_REREAD
    # merge 语义（写侧）：payload 原有键保留
    raw = json.loads(store.conn.execute(
        "SELECT payload FROM events WHERE event_id='ev-1'"
    ).fetchone()[0])
    assert raw["keep_me"] == 1 and raw["reread"]["status"] == "completed"


def test_event_detail_reread_skipped_block(wired):
    """skipped 块（预算/无源片等跳过落账）同样如实透出。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    skipped = {
        "trigger": "state_changed_without_process",
        "first_state": "present",
        "latest_state": "absent",
        "middle_count": 0,
        "source_path": None,
        "status": "skipped",
        "reason": "no_source_clip",
        "unconfirmed": "状态前后不同且未拍到过程；谁/什么造成变化仍未确认",
        "note": "第一版启发式，真实素材未测",
    }
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"reread": skipped}, ensure_ascii=False))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload["reread"] == skipped


def test_event_detail_payload_without_reread_is_none(wired):
    """payload 有其它键但无 reread 键 → reread 如实 None（键在值为 null）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"other": 1}))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("reread") is None


def test_event_detail_null_payload_reread_is_none(wired):
    """events.payload 为 NULL（老事件常态）→ reread 如实 None。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload=None)
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("reread") is None


def test_event_detail_bad_payload_reread_is_none_without_crash(wired):
    """坏 payload（非法 JSON）→ 如实 None，不崩（200 正常响应）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload="{not json")
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("reread") is None


def test_event_detail_non_object_payload_reread_is_none(wired):
    """payload 是合法 JSON 但不是对象（数组/字符串）→ reread 如实 None，
    不因 .get 崩溃。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload="[1, 2]")
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("reread") is None
    _insert_event(store, "ev-2", "cam-1", "run-1", payload='"just a string"')
    payload2, status2 = _get(wired["state"], "/api/ui/events/ev-2")
    assert status2 == 200
    assert payload2.get("reread") is None


def test_event_detail_reread_none_value_keeps_none(wired):
    """payload 显式 reread=null → 如实 None（不把 null 伪造成块）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"reread": None}))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("reread") is None


def test_event_detail_404_for_unknown_event(wired):
    """事件不存在：404（既有合同不回归）。"""
    payload, status = _get(wired["state"], "/api/ui/events/missing")
    assert status == 404
