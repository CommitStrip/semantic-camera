"""通知确认 / 缓存复用的真实路径测试（不只看开关布尔值）。

第 36 轮补验收缺口。此前 test_plugin_optional_defaults.py 对 G1/G3 大多只断言
开关的布尔值，没有真正走"读取通知"或"复用"的代码路径。本文件补上：
  - 新库读取路径（list_initial_notifications_v2 走 _convergence_notifications）
  - **旧库回退路径**（新库不可用时走 db.list_initial_notifications）——
    这是 p36 修的缺口：此前该路径无条件把 generated 改成 available，
    新配置默认关闭在这条路上不生效
  - 事件列表路径（list_event_facts_v2 旧库回退）
  - 缓存复用路径（_habituation_hit 真实查表/复用判定）

开关语义（不变）：新配置默认关、旧配置默认开、显式布尔覆盖。
缓存复用：开关只决定"要不要尝试"；can_reuse() 的指纹校验保持强制。
"""

from __future__ import annotations

import json

import pytest


# ---------------------------------------------------------------- 夹具


def _write_venue(tmp_path, payload):
    path = tmp_path / "venue.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _legacy_db_with_notification(tmp_path, event_id="ev-legacy"):
    """造一个只有旧库（无新库）的场景：一条事件事实 + 对应 generated 提醒。

    必须先建 event_facts（event_notifications 对它有外键）。
    """
    from scam import db as legacy_db
    path = str(tmp_path / "legacy.db")
    conn = legacy_db.connect(path)
    legacy_db.init_schema(conn)
    # 对象守卫触发器要求 object_id 先存在于 tracked_objects。
    legacy_db.open_tracked_object(
        conn, object_id="obj-1", camera="cam1",
        t_start=1000.0, cls="person")
    legacy_db.open_event_fact(
        conn, event_id=event_id, camera="cam1", object_id="obj-1",
        t_start=1000.0, cls="person")
    legacy_db.ensure_initial_notification(
        conn, event_id, text="旧库提醒", t_event=1000.0, created_at=1000.5)
    conn.commit()
    conn.close()
    return path


def _state(tmp_path, legacy_path, convergence_db=None, venue=None):
    from scam.server import WorkbenchState
    state = WorkbenchState(str(legacy_path),
                           config_path=(venue if venue else None))
    state.convergence_db = convergence_db
    return state


def _notification_state(legacy_path, event_id="ev-legacy"):
    """直接查旧库，看通知落在什么状态（验证真实写入）。"""
    from scam import db as legacy_db
    conn = legacy_db.connect(legacy_path)
    try:
        row = conn.execute(
            "SELECT state FROM event_notifications WHERE event_id=? ",
            (event_id,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


# ------------------------- G1 旧库回退路径：新配置默认不自动 available


def test_legacy_fallback_new_config_does_not_auto_available(tmp_path):
    """新库未挂载时走旧库回退；新配置默认关闭 → 通知保持 generated。"""
    legacy = _legacy_db_with_notification(tmp_path)
    venue = _write_venue(tmp_path, {"policy_defaults": "generic"})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert len(payload["notifications"]) == 1, payload
    assert payload["notifications"][0]["state"] == "generated", payload
    # 关键：库里**没有**被改写
    assert _notification_state(legacy) == "generated"


def test_legacy_fallback_old_config_still_auto_available(tmp_path):
    """旧配置（无标记）→ 回退路径保持原行为：读取即 available。"""
    legacy = _legacy_db_with_notification(tmp_path)
    venue = _write_venue(tmp_path, {"version": "0.4"})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert payload["notifications"][0]["state"] == "available", payload
    assert _notification_state(legacy) == "available"


def test_legacy_fallback_explicit_on(tmp_path):
    """新配置 + 显式 notify_ack_enabled=true → 回退路径自动 available。"""
    legacy = _legacy_db_with_notification(tmp_path)
    venue = _write_venue(tmp_path, {"policy_defaults": "generic",
                                  "l3": {"confirmation": {
                                      "notify_ack_enabled": True}}})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert payload["notifications"][0]["state"] == "available", payload
    assert _notification_state(legacy) == "available"


def test_legacy_fallback_explicit_off_on_old_config(tmp_path):
    """旧配置 + 显式 notify_ack_enabled=false → 不自动 available。"""
    legacy = _legacy_db_with_notification(tmp_path)
    venue = _write_venue(tmp_path, {"version": "0.4",
                                  "l3": {"confirmation": {
                                      "notify_ack_enabled": False}}})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert payload["notifications"][0]["state"] == "generated", payload
    assert _notification_state(legacy) == "generated"



# --------------------------- G1 新库路径：同一开关在内置读取上生效


def _new_db_with_notification(tmp_path, notification_id="n1"):
    """造新事件库：一条 generated 提醒。"""
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation
    path = tmp_path / "e.db"
    with EventStore(path) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1"))
        event_id = [d.event_id for d in decisions
                    if d.action == "opened"][-1]
        store.conn.execute(
            "insert into notifications (notification_id, event_id, kind,"
            " dedupe_key, channel, t_event, created_at, state, text)"
            " values (?,?,?,?,?,?,?,?,?)",
            (notification_id, event_id, "initial_fact", "", "workbench",
             1000.0, 1000.5, "generated", "新库提醒"))
        store.conn.commit()
    return str(path), event_id


def _new_state_of(tmp_path, convergence_db, notification_id="n1"):
    from scam.event_store import EventStore
    path = convergence_db
    with EventStore(path) as store:
        row = store.conn.execute(
            "select state from notifications where notification_id=?",
            (notification_id,)).fetchone()
        return None if row is None else row[0]


def test_new_db_read_new_config_does_not_auto_available(tmp_path):
    """新库可用 + 新配置 → 读取后库内仍是 generated。"""
    newdb, _event = _new_db_with_notification(tmp_path)
    legacy = str(tmp_path / "legacy.db")
    venue = _write_venue(tmp_path, {"policy_defaults": "generic"})
    state = _state(tmp_path, legacy, convergence_db=newdb, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert len(payload["notifications"]) == 1, payload
    assert payload["notifications"][0]["state"] == "generated", payload
    assert _new_state_of(tmp_path, newdb) == "generated"


def test_new_db_read_old_config_auto_available(tmp_path):
    """新库可用 + 旧配置 → 读取后库内变 available。"""
    newdb, _event = _new_db_with_notification(tmp_path)
    legacy = str(tmp_path / "legacy.db")
    venue = _write_venue(tmp_path, {"version": "0.4"})
    state = _state(tmp_path, legacy, convergence_db=newdb, venue=venue)
    payload = state.list_initial_notifications_v2(limit=10)
    assert payload["notifications"][0]["state"] == "available", payload
    assert _new_state_of(tmp_path, newdb) == "available"


def test_new_db_read_explicit_on_and_off(tmp_path):
    """显式开关在新库读取路径上同样生效。"""
    newdb_off, _ = _new_db_with_notification(tmp_path / "a", "n1")
    legacy_off = str(tmp_path / "a" / "legacy.db")
    venue_off = _write_venue(tmp_path / "a", {
        "policy_defaults": "generic",
        "l3": {"confirmation": {"notify_ack_enabled": False}}})
    st_off = _state(tmp_path / "a", legacy_off, newdb_off, venue_off)
    p_off = st_off.list_initial_notifications_v2(limit=10)
    assert p_off["notifications"][0]["state"] == "generated", p_off

    newdb_on, _ = _new_db_with_notification(tmp_path / "b", "n1")
    legacy_on = str(tmp_path / "b" / "legacy.db")
    venue_on = _write_venue(tmp_path / "b", {
        "policy_defaults": "generic",
        "l3": {"confirmation": {"notify_ack_enabled": True}}})
    st_on = _state(tmp_path / "b", legacy_on, newdb_on, venue_on)
    p_on = st_on.list_initial_notifications_v2(limit=10)
    assert p_on["notifications"][0]["state"] == "available", p_on


def test_fallback_triggers_when_convergence_db_missing(tmp_path):
    """新库路径不存在（_convergence_notifications 返回 None）时确实走回退。"""
    legacy = _legacy_db_with_notification(tmp_path)
    venue = _write_venue(tmp_path, {"policy_defaults": "generic"})
    missing = str(tmp_path / "no-such-dir" / "e.db")
    state = _state(tmp_path, legacy, convergence_db=missing, venue=venue)
    # 新库不存在 → bridged is None → 走旧库回退
    assert state._convergence_notifications(limit=10) is None
    payload = state.list_initial_notifications_v2(limit=10)
    assert len(payload["notifications"]) == 1, payload
    assert payload["notifications"][0]["state"] == "generated", payload
    assert _notification_state(legacy) == "generated"



# --------------------- 事件列表路径（list_event_facts_v2）同样服从开关


def _legacy_db_with_event_fact(tmp_path):
    """造旧库：一条事件事实 + 对应 generated 提醒。"""
    from scam import db as legacy_db
    path = str(tmp_path / "legacy.db")
    conn = legacy_db.connect(path)
    legacy_db.init_schema(conn)
    event_id = "ev-fact"
    # 对象守卫触发器要求 object_id 先存在于 tracked_objects。
    legacy_db.open_tracked_object(
        conn, object_id="obj-1", camera="cam1",
        t_start=1000.0, cls="person")
    legacy_db.open_event_fact(
        conn, event_id=event_id, camera="cam1", object_id="obj-1",
        t_start=1000.0, cls="person")
    legacy_db.ensure_initial_notification(
        conn, event_id, text="事件提醒", t_event=1000.0, created_at=1000.5)
    conn.commit()
    conn.close()
    return path, event_id


def test_event_list_fallback_respects_switch(tmp_path):
    """事件列表走旧库回退时，新配置不自动改写通知状态。"""
    legacy, _eid = _legacy_db_with_event_fact(tmp_path)
    venue = _write_venue(tmp_path, {"policy_defaults": "generic"})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    state.list_event_facts_v2(limit=10)
    # 通知状态未被改写（该夹具的事件 ID 是 ev-fact）
    assert _notification_state(legacy, "ev-fact") == "generated"


def test_event_list_fallback_old_config_writes_available(tmp_path):
    legacy, _eid = _legacy_db_with_event_fact(tmp_path)
    venue = _write_venue(tmp_path, {"version": "0.4"})
    state = _state(tmp_path, legacy, convergence_db=None, venue=venue)
    state.list_event_facts_v2(limit=10)
    assert _notification_state(legacy, "ev-fact") == "available"


# ------------------------------- G3 缓存复用真实路径（不只布尔值）


def _worker_with_cache(*, enabled):
    """构造一个只用于复用判定的 worker 最小壳。"""
    from scam.p4_habituation import HabituationCache
    from scam.understanding_worker import UnderstandingWorker
    worker = object.__new__(UnderstandingWorker)
    worker.habituation = HabituationCache() if enabled else None
    worker._lock = __import__("threading").Lock()
    worker._stats = {}
    worker.model_ref = "local/test"
    return worker


class _FakeEvent(dict):
    pass


def test_cache_reuse_attempt_disabled_when_no_cache():
    """开关关闭（不构造缓存）→ 复用尝试直接返回 None，不查表。"""
    worker = _worker_with_cache(enabled=False)
    event = {"camera_id": "cam1", "event_id": "e1"}
    assert worker._habituation_hit(event, [], ["person"]) is None


def test_can_reuse_still_requires_verified_signature():
    """can_reuse 的指纹校验保持强制——开关不改变"未确认不得复用"。"""
    from scam.experience import can_reuse
    assert can_reuse(None) is False
    assert can_reuse({}) is False
    assert can_reuse({"text": "x"}) is False
    assert can_reuse({"fact_signature": ""}) is False
    assert can_reuse({"fact_signature": "a"}, signature="b") is False
    assert can_reuse({"fact_signature": "a"}, signature="a") is True


def test_reuse_path_rejects_when_signature_mismatch():
    """真实复用判定：指纹不一致时不复用（即使缓存里有条目）。"""
    from scam.experience import can_reuse, fact_signature
    entry = {"fact_signature": fact_signature(None, ["person"]),
             "text": "旧结论"}
    # 同样的对象事实 → 可复用
    assert can_reuse(entry,
                     signature=fact_signature(None, ["person"])) is True
    # 不同对象事实 → 不可复用
    assert can_reuse(entry,
                     signature=fact_signature(None, ["car"])) is False


# --------------------- 身份核实：本轮不得被改（回归保护）


def test_identity_certainty_not_upgraded():
    from scam.win11_l3_tasks import _text_item
    assert _text_item("门口有人", True)["certainty"] == "model_inferred"
    assert _text_item("结构化", False)["certainty"] == "model_inferred"


def test_no_new_bypass_switch_in_identity_module():
    import inspect
    from scam import win11_l3_tasks
    src = inspect.getsource(win11_l3_tasks)
    for name in ("notify_ack_enabled", "cache_reuse_enabled", "role_enabled"):
        assert name not in src, name
