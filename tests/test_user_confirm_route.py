# -*- coding: utf-8 -*-
"""POST /api/notifications/user-confirm 的四条分支回归（Win11 工作台）。

被测生产实现：scam/server.py 的 ``/api/notifications/user-confirm`` 路由。
本文件只覆盖该路由的**分支选择与响应合同**，不碰任何生产代码：

1. 已挂载收敛库（``state.convergence_db``）→ ``EventStore.confirm_notification``：
   首次 ``first_user_confirmation=true``、重复 ``false``、未知 id 404。
2. 未挂载收敛库 → 旧库 ``db.confirm_notification_by_user`` 兜底。
3. 新库已挂载但该 id 只在旧库 → 回落旧库并写旧库。
4. 新库文件损坏/打不开 → 降级为"未挂载"，走旧库（不得 500）。

外加：12 并发请求恰好 1 个 ``first_user_confirmation: true``（实现用
``BEGIN IMMEDIATE`` 把"先读后写"放进同一把写锁）。

全部为合成数据；进程内驱动 Handler（零网络监听），不宣称真实 RTSP /
端到端时延 / 长稳。
"""

from __future__ import annotations

import io
import json
import sqlite3
import threading

import pytest

from scam.db import (connect, ensure_initial_notification, init_schema,
                     open_event_fact, open_tracked_object)
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchHandler, WorkbenchState

CONFIRM_PATH = "/api/notifications/user-confirm"

#: 收敛库里的提醒 id（生产由投影器/语义更新写入，这里直接种一行）。
NEW_NID = "n1"
#: 旧库里的提醒 id（ensure_initial_notification 的固定命名规则）。
LEGACY_NID = "notif:e1:initial_fact"


# ---------------------------------------------------------------- 驱动

class _Handler(WorkbenchHandler):
    """进程内最小 Handler 驱动（与 tests/test_event_api.py 同口径，零网络）。"""

    def __init__(self, method, path, obj=None, state=None):
        self.command = method
        self.path = path
        self.headers = {"Content-Length": str(len(json.dumps(obj)) if obj else 0)}
        self.rfile = io.BytesIO(json.dumps(obj).encode() if obj else b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
        from types import SimpleNamespace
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


def _post(state, path, obj):
    handler = _Handler("POST", path, obj, state)
    handler.do_POST()
    return handler.status, handler.body_json()


def _confirm(state, notification_id):
    """POST /user-confirm，返回 (status, body)。"""
    return _post(state, CONFIRM_PATH, {"notification_id": notification_id})


def _assert_ok_shape(body):
    """成功响应体必须恰为 {"ok": True, "first_user_confirmation": bool}。"""
    assert set(body) == {"ok", "first_user_confirmation"}, body
    assert body["ok"] is True
    assert isinstance(body["first_user_confirmation"], bool), body


# ---------------------------------------------------------------- 建库

def _seed_convergence_db(tmp_path, notification_id=NEW_NID, name="events-v3.db"):
    """建收敛事件库并种一条 initial_fact 提醒；返回库路径。"""
    path = tmp_path / name
    with EventStore(path) as store:
        event_id = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=1000.0, frame_id="f1"))[0].event_id
        assert store.add_notification(
            notification_id, event_id, "initial_fact", "检测到变化",
            dedupe_key="initial", t_event=1000.0, created_at=1000.1) is True
    return str(path)


def _seed_legacy_db(tmp_path, name="legacy.db"):
    """建旧库（event_facts / event_notifications）并种一条 initial_fact 提醒。"""
    path = str(tmp_path / name)
    conn = connect(path)
    init_schema(conn)
    open_tracked_object(conn, object_id="cam1:r:track:1", camera="cam1",
                        t_start=1000.0, cls="person")
    assert open_event_fact(conn, event_id="e1", camera="cam1",
                           object_id="cam1:r:track:1", t_start=1000.0,
                           cls="person") is True
    assert ensure_initial_notification(
        conn, event_id="e1", text="cam1 画面中出现 person",
        t_event=1000.0, created_at=1000.1) is True
    conn.close()
    return path


def _state(tmp_path, convergence_db=None, legacy_db=None):
    """构造 WorkbenchState；默认不挂载收敛库（= 纯旧库部署）。"""
    state = WorkbenchState(legacy_db or str(tmp_path / "legacy.db"))
    if convergence_db is not None:
        state.convergence_db = convergence_db
    return state


def _legacy_row(legacy_db, notification_id=LEGACY_NID):
    """读旧库提醒的确认列；表/行不存在时返回 None。"""
    conn = sqlite3.connect(legacy_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT user_confirmed_at, acknowledged_at, state"
            " FROM event_notifications WHERE notification_id=?",
            (notification_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _new_row(convergence_db, notification_id=NEW_NID):
    with EventStore(convergence_db) as store:
        return store.conn.execute(
            "SELECT user_confirmed_at, acknowledged_at, state"
            " FROM notifications WHERE notification_id=?",
            (notification_id,)).fetchone()


# ================================================================
# 分支 1：新库已挂载 → EventStore.confirm_notification
# ================================================================

def test_new_db_first_then_repeat_then_unknown(tmp_path):
    """新库路径：首次 True、重复 False、未知 id 404；响应体形状固定。"""
    conv = _seed_convergence_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv)

    status, body = _confirm(state, NEW_NID)
    assert status == 200
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is True, "首次确认必须是 True"

    row = _new_row(conv)
    assert row["user_confirmed_at"] is not None, "首次确认必须落库"
    first_at = row["user_confirmed_at"]

    status, body = _confirm(state, NEW_NID)
    assert status == 200
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is False, "重复确认必须是 False"
    assert _new_row(conv)["user_confirmed_at"] == first_at, \
        "重复确认不得覆盖首次确认时间"

    status, body = _confirm(state, "notif:unknown")
    assert status == 404, "未知 id 不得谎报成功"
    assert "first_user_confirmation" not in body


def test_new_db_unknown_id_does_not_500_on_missing_legacy_table(tmp_path):
    """新库已挂载且查无此行时，旧库可能根本没有 event_notifications 表：
    必须按"查无此提醒"给 404，不能变成 500（代码注释的显式取舍）。"""
    conv = _seed_convergence_db(tmp_path)
    # 旧库路径指向一个**从未初始化**的文件：连表都不存在。
    legacy = str(tmp_path / "bare-legacy.db")
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, NEW_NID)
    assert status == 200 and body["first_user_confirmation"] is True

    status, body = _confirm(state, "notif:unknown")
    assert status == 404, "缺表不得变成 500"


def test_new_db_hit_does_not_write_legacy_db(tmp_path):
    """新库命中时不得再写旧库（两条路径互斥，不是"两边都写一遍"）。"""
    conv = _seed_convergence_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, NEW_NID)
    assert status == 200 and body["first_user_confirmation"] is True
    assert _new_row(conv)["user_confirmed_at"] is not None
    assert _legacy_row(legacy)["user_confirmed_at"] is None, \
        "新库命中时旧库必须保持未确认"


# ================================================================
# 分支 2：未挂载收敛库 → 旧库兜底
# ================================================================

def test_legacy_fallback_when_convergence_not_mounted(tmp_path):
    """未挂载收敛库的部署：行为与改造前一致（旧库首次 True / 重复 False / 未知 404）。"""
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, legacy_db=legacy)
    assert getattr(state, "convergence_db", "missing") is None, \
        "夹具前提：收敛库未挂载"

    status, body = _confirm(state, LEGACY_NID)
    assert status == 200
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is True
    first_at = _legacy_row(legacy)["user_confirmed_at"]
    assert first_at is not None

    status, body = _confirm(state, LEGACY_NID)
    assert status == 200
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is False
    assert _legacy_row(legacy)["user_confirmed_at"] == first_at, \
        "旧库重复确认同样不覆盖首次时间"

    status, body = _confirm(state, "notif:unknown")
    assert status == 404


# ================================================================
# 分支 3：新库已挂载，但该 id 只在旧库 → 回落并写旧库
# ================================================================

def test_id_only_in_legacy_falls_back_and_writes_legacy(tmp_path):
    """新库已挂载时，只存在于旧库的提醒不能被 404 掉：回落旧库并真正写入。"""
    conv = _seed_convergence_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, LEGACY_NID)
    assert status == 200, "新库查无此行必须回落旧库，不能 404"
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is True
    assert _legacy_row(legacy)["user_confirmed_at"] is not None, \
        "回落路径必须真的写旧库"

    # 重复确认：新库仍查无此行 → 再次回落旧库，此时旧库已确认 → False。
    status, body = _confirm(state, LEGACY_NID)
    assert status == 200
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is False

    # 同一次状态里，新库提醒仍走新库且不受影响。
    status, body = _confirm(state, NEW_NID)
    assert status == 200 and body["first_user_confirmation"] is True


def test_id_missing_in_both_dbs_is_404(tmp_path):
    """新库与旧库都没有该 id：404（不得回落成 200）。"""
    conv = _seed_convergence_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, "notif:nowhere")
    assert status == 404
    assert "first_user_confirmation" not in body


# ================================================================
# 分支 4：新库文件损坏/打不开 → 降级为未挂载，走旧库
# ================================================================

def _corrupt_db(tmp_path, name="broken-v3.db"):
    path = tmp_path / name
    path.write_bytes(b"definitely not a database" * 64)
    return str(path)


def test_corrupt_convergence_db_degrades_to_legacy(tmp_path):
    """新库打不开时按"未挂载"处理：旧库部署的确认行为不能被新库故障带崩。"""
    conv = _corrupt_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, LEGACY_NID)
    assert status == 200, "损坏的新库不得把请求变成 500"
    _assert_ok_shape(body)
    assert body["first_user_confirmation"] is True
    assert _legacy_row(legacy)["user_confirmed_at"] is not None

    status, body = _confirm(state, LEGACY_NID)
    assert status == 200 and body["first_user_confirmation"] is False


def test_corrupt_convergence_db_without_legacy_row_is_404(tmp_path):
    """损坏的新库 + 旧库也没有该行：404 而不是 500/503。"""
    conv = _corrupt_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, "notif:nowhere")
    assert status == 404


# ================================================================
# 入参校验（四条分支之前的门）
# ================================================================

@pytest.mark.parametrize("bad", ["", "a/b"])
def test_invalid_notification_id_is_400(tmp_path, bad):
    """空 id 与含路径分隔符的 id 一律 400，且不落任何库。"""
    conv = _seed_convergence_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    status, body = _confirm(state, bad)
    assert status == 400
    assert "first_user_confirmation" not in body
    assert _new_row(conv)["user_confirmed_at"] is None
    assert _legacy_row(legacy)["user_confirmed_at"] is None


def test_non_string_notification_id_is_400(tmp_path):
    conv = _seed_convergence_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv)
    status, body = _post(state, CONFIRM_PATH, {"notification_id": 123})
    assert status == 400


# ================================================================
# 并发：12 个请求恰好 1 个首次
# ================================================================

def test_twelve_concurrent_confirmations_yield_exactly_one_first(tmp_path):
    """12 并发确认同一提醒：恰好 1 个 first_user_confirmation=True。

    实现把"读 user_confirmed_at + 写"放进同一个 BEGIN IMMEDIATE 写事务，
    否则并发两次都会读到 NULL、各自把自己当首次。
    """
    conv = _seed_convergence_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv)

    workers = 12
    barrier = threading.Barrier(workers)
    results = [None] * workers
    errors = [None] * workers

    def worker(index):
        try:
            barrier.wait(timeout=30)
            results[index] = _confirm(state, NEW_NID)
        except BaseException as exc:          # noqa: BLE001 —— 失败要可见
            errors[index] = exc

    threads = [threading.Thread(target=worker, args=(i,))
               for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=90)

    assert not any(t.is_alive() for t in threads), "并发请求未在时限内结束"
    assert [repr(e) for e in errors if e is not None] == [], "并发请求抛错"
    assert all(r is not None for r in results), "有请求没有返回"

    statuses = [status for status, _body in results]
    bodies = [body for _status, body in results]
    assert statuses == [200] * workers, "全部必须是 200：%r" % (statuses,)
    for body in bodies:
        _assert_ok_shape(body)

    flags = [body["first_user_confirmation"] for body in bodies]
    assert sum(flags) == 1, "恰好 1 个首次，实际 %d 个：%r" % (sum(flags), flags)
    assert _new_row(conv)["user_confirmed_at"] is not None


# ================================================================
# 分支 4 的相邻契约：新库已打开但事务中途失败 → 503，不静默回落
# ================================================================

def test_new_db_mid_transaction_failure_is_503_not_silent_fallback(
        tmp_path, monkeypatch):
    """新库能打开、但读/写中途炸掉时：如实 503，且**不**把这次确认偷偷
    记到旧库上——回落只发生在"新库查无此行"，不发生在"新库出错"。

    用 monkeypatch 注入故障，不改生产文件。
    """
    conv = _seed_convergence_db(tmp_path)
    legacy = _seed_legacy_db(tmp_path)
    state = _state(tmp_path, convergence_db=conv, legacy_db=legacy)

    def boom(self, notification_id, *, now=None):
        raise sqlite3.OperationalError("injected failure")

    monkeypatch.setattr(EventStore, "confirm_notification", boom)

    status, body = _confirm(state, NEW_NID)
    assert status == 503, "新库事务失败必须是可识别的 503"
    assert body.get("error") == "notifications unavailable"
    assert "first_user_confirmation" not in body
    assert _legacy_row(legacy)["user_confirmed_at"] is None, \
        "新库出错不得静默改写旧库"
    assert _new_row(conv)["user_confirmed_at"] is None, "失败必须回滚"
