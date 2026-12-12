"""解法②桌面延伸 事件详情透出按段拆问块端点测试。

与 test_event_detail_reread.py 同口径：进程内最小 _Handler 直驱
WorkbenchHandler，不经网络栈。数据库用 tmp_path 下真实 EventStore，事件
payload 按段拆问块（understanding_worker 落账形态）经 json.dumps 写入
events.payload（或经 EventStore.merge_event_payload 真实写路径），再
GET /api/ui/events/<id> 断言透出语义：

- segment_questions：payload 缺失 / 无键 / 解析失败 / 非 JSON 对象 /
  非 list → 如实 None，不伪造、不崩；条目非 dict 剔除；
- segment_questions_meta：skipped_segments / total_segments /
  unlabeled_frames 三键取自 payload 独立计数键，缺失给 None 不编。

跑法：python -m pytest tests/test_event_detail_segment_questions.py -q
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


# 与 understanding_worker._run_segment_followups 落账形态一致（解法②
# 字段全集：segment_index / frame_count / t_range / status / answer /
# answer_truncated / model_ref）
_SEGMENT_QUESTIONS = [
    {
        "segment_index": 0,
        "frame_count": 3,
        "t_range": [1000, 4000],
        "status": "answered",
        "answer": "有人从左侧进入后在货架前停留",
        "answer_truncated": False,
        "model_ref": "model-a",
    },
    {
        "segment_index": 1,
        "frame_count": 2,
        "t_range": None,
        "status": "error:TimeoutError",
        "answer": None,
        "answer_truncated": False,
        "model_ref": None,
    },
    {
        "segment_index": 2,
        "frame_count": 1,
        "t_range": [9000, 9500],
        "status": "skipped_budget",
        "answer": None,
        "answer_truncated": False,
        "model_ref": None,
    },
]

_SEGMENT_META = {
    "skipped_segments": 1,
    "total_segments": 4,
    "unlabeled_frames": 2,
}


def test_event_detail_exposes_full_segment_questions_block(wired):
    """payload 按段拆问块字段全集合：GET /api/ui/events/<id> 如实透出。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(
        store, "ev-1", "cam-1", "run-1",
        payload=json.dumps(
            {
                "segment_questions": _SEGMENT_QUESTIONS,
                "segment_questions_skipped_segments":
                    _SEGMENT_META["skipped_segments"],
                "segment_questions_total_segments":
                    _SEGMENT_META["total_segments"],
                "segment_questions_unlabeled_frames":
                    _SEGMENT_META["unlabeled_frames"],
            },
            ensure_ascii=False,
        ),
    )
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload["segment_questions"] == _SEGMENT_QUESTIONS
    assert payload["segment_questions_meta"] == _SEGMENT_META
    # 其余详情合同不受影响
    assert payload["event_id"] == "ev-1"
    assert payload["camera"] == "cam-1"


def test_event_detail_segment_questions_via_merge_event_payload(wired):
    """真实写路径：EventStore.merge_event_payload 只补按段拆问键、不覆盖
    payload 其它键；详情透出该块与 meta 三键。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"keep_me": 1}, ensure_ascii=False))
    assert store.merge_event_payload("ev-1", {
        "segment_questions": _SEGMENT_QUESTIONS,
        "segment_questions_skipped_segments": 1,
        "segment_questions_total_segments": 4,
        "segment_questions_unlabeled_frames": 2,
    })
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload["segment_questions"] == _SEGMENT_QUESTIONS
    assert payload["segment_questions_meta"] == _SEGMENT_META
    # merge 语义（写侧）：payload 原有键保留
    raw = json.loads(store.conn.execute(
        "SELECT payload FROM events WHERE event_id='ev-1'"
    ).fetchone()[0])
    assert raw["keep_me"] == 1
    assert raw["segment_questions_total_segments"] == 4


def test_event_detail_segment_questions_drops_non_dict_rows(wired):
    """条目非 dict（字符串/数字）剔除，dict 条目保留；不崩、不整块丢弃。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    mixed = [_SEGMENT_QUESTIONS[0], "junk", 42, _SEGMENT_QUESTIONS[2]]
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"segment_questions": mixed},
                                     ensure_ascii=False))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload["segment_questions"] == [
        _SEGMENT_QUESTIONS[0],
        _SEGMENT_QUESTIONS[2],
    ]


def test_event_detail_segment_questions_non_list_is_none(wired):
    """segment_questions 非 list（dict/字符串）→ 如实 None；meta 三键
    独立取值，仍如实透出。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(
        store, "ev-1", "cam-1", "run-1",
        payload=json.dumps(
            {
                "segment_questions": {"not": "a list"},
                "segment_questions_total_segments": 3,
            },
            ensure_ascii=False,
        ),
    )
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None
    assert payload["segment_questions_meta"] == {
        "skipped_segments": None,
        "total_segments": 3,
        "unlabeled_frames": None,
    }


def test_event_detail_payload_without_segment_questions_is_none(wired):
    """payload 有其它键但无按段拆问键 → 如实 None + meta 三键全 None。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"other": 1}))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None
    assert payload["segment_questions_meta"] == {
        "skipped_segments": None,
        "total_segments": None,
        "unlabeled_frames": None,
    }


def test_event_detail_null_payload_segment_questions_is_none(wired):
    """events.payload 为 NULL（老事件常态）→ 两键如实 None。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload=None)
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None
    assert payload["segment_questions_meta"] == {
        "skipped_segments": None,
        "total_segments": None,
        "unlabeled_frames": None,
    }


def test_event_detail_bad_payload_segment_questions_is_none_without_crash(wired):
    """坏 payload（非法 JSON）→ 如实 None，不崩（200 正常响应）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload="{not json")
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None
    assert payload["segment_questions_meta"] == {
        "skipped_segments": None,
        "total_segments": None,
        "unlabeled_frames": None,
    }


def test_event_detail_non_object_payload_segment_questions_is_none(wired):
    """payload 是合法 JSON 但不是对象（数组/字符串）→ 如实 None，不崩。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1", payload="[1, 2]")
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None
    _insert_event(store, "ev-2", "cam-1", "run-1", payload='"just a string"')
    payload2, status2 = _get(wired["state"], "/api/ui/events/ev-2")
    assert status2 == 200
    assert payload2.get("segment_questions") is None


def test_event_detail_segment_questions_null_value_keeps_none(wired):
    """payload 显式 segment_questions=null → 如实 None（不把 null 伪造成块）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"segment_questions": None}))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") is None


def test_event_detail_segment_questions_empty_list_stays_empty_list(wired):
    """payload 显式空 list → 如实透出空 list（不伪造、不吞）；展示端按
    「无块整节隐藏」处理（桌面合同，见 test_linux_desktop.py）。"""
    store = wired["store"]
    _insert_run(store, "run-1", "cam-1")
    _insert_event(store, "ev-1", "cam-1", "run-1",
                  payload=json.dumps({"segment_questions": []}))
    payload, status = _get(wired["state"], "/api/ui/events/ev-1")
    assert status == 200
    assert payload.get("segment_questions") == []


def test_event_detail_404_for_unknown_event(wired):
    """事件不存在：404（既有合同不回归）。"""
    payload, status = _get(wired["state"], "/api/ui/events/missing")
    assert status == 404
