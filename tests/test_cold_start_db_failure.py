"""P2：数据库不可用时冷启动，不得把故障显示成"正在加载模型"。

原缺陷（本轮复现）：断库后重新打开事件页，事件接口已返回
available:false + convergence_unavailable，但等 40 秒页面仍显示
"正在启动"，没有故障说明和重试按钮。

根因：/api/ready 在库打不开时返回 ready=false + stage='waiting_database'，
前端 probeReady 一律判成 'starting'，于是永远停在进度条。
"""

from __future__ import annotations

import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_ready_payload_marks_waiting_database(tmp_path):
    """后端必须区分"库不可用"与"正在初始化"。"""
    from scam.ui_api import ready_payload
    from scam.server import WorkbenchState

    missing = tmp_path / "no" / "such" / "e.db"
    state = WorkbenchState(str(missing))
    state.convergence_db = str(missing)
    payload = ready_payload(state)
    assert payload["ready"] is False
    assert payload["database"] is False
    assert payload["stage"] == "waiting_database"


def test_ready_payload_ready_when_db_ok(tmp_path):
    """库可用且运行时未标记 starting：直接 ready，不带 stage。"""
    from scam.event_store import EventStore
    from scam.ui_api import ready_payload
    from scam.server import WorkbenchState

    db = str(tmp_path / "e.db")
    EventStore(db).close()
    state = WorkbenchState(db)
    state.convergence_db = db
    payload = ready_payload(state)
    assert payload["database"] is True
    assert payload["ready"] is True
    assert "stage" not in payload, "就绪时不应带 stage"


def test_ready_payload_loading_while_starting(tmp_path):
    """库可用但正在启动 = loading（不是 waiting_database）。"""
    from scam.event_store import EventStore
    from scam.ui_api import ready_payload
    from scam.server import WorkbenchState

    db = str(tmp_path / "s.db")
    EventStore(db).close()
    state = WorkbenchState(db)
    state.convergence_db = db
    state.starting = True
    payload = ready_payload(state)
    assert payload["ready"] is False
    assert payload["stage"] == "loading"


def test_probe_ready_maps_waiting_database_to_unavailable():
    """前端必须把 waiting_database 映射成 unavailable，而不是 starting。"""
    src = open(os.path.join(ROOT, "scam", "ui", "js", "store.js"),
               encoding="utf-8").read()
    i = src.index("export async function probeReady()")
    body = src[i:i + 900]
    assert "waiting_database" in body, "未识别 waiting_database"
    assert "unavailable" in body, "应映射成 unavailable 状态"


def test_main_renders_unavailable_page_with_retry():
    """启动页要有明确原因 + 重试入口。"""
    src = open(os.path.join(ROOT, "scam", "ui", "js", "main.js"),
               encoding="utf-8").read()
    assert "state.ready === 'unavailable'" in src, "未处理 unavailable 状态"
    i = src.index("function statePage(")
    body = src[i:i + 1400]
    assert "dbUnavailable" in body, "缺少数据库故障文案"
    assert "retry-connect" in body, "缺少重试入口"


def test_recovered_db_becomes_ready(tmp_path):
    """恢复后 ready_payload 应回到 ready 口径（库可读 + 非 starting）。"""
    from scam.event_store import EventStore
    from scam.ui_api import ready_payload
    from scam.server import WorkbenchState

    missing = tmp_path / "no" / "e.db"
    state = WorkbenchState(str(missing))
    state.convergence_db = str(missing)
    assert ready_payload(state)["stage"] == "waiting_database"

    db = str(tmp_path / "good.db")
    EventStore(db).close()
    state.convergence_db = db
    payload = ready_payload(state)
    assert payload["database"] is True
    assert payload["ready"] is True