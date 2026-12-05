"""设备列表失败：回归（先红后绿）。

实证事实（本轮捕获，非推测）：
- 真实栈: server.py 中 sqlite3.connect(self.db_path) -> OperationalError；
- 线程: Thread-5 (process_request_thread)；
- 主运行时自己也打印"事件库不可用 OperationalError"；
- main() 原用 WorkbenchState(default_db()) 构造，另把 event_db 挂到
  state.convergence_db，两者是不同文件；隔离环境下 default_db() 的
  父目录不存在，sqlite 无法创建/打开。

本轮锁定：
1. 运行时库路径与工作台读取路径必须一致（根因）；
2. _conn() 失败必须变成可识别异常，接口给出明确、脱敏的错误响应；
3. cameras() 保持 list 契约（既有调用依赖），错误由 cameras_result() 暴露。
"""

from __future__ import annotations

import json

import pytest


def test_conn_raises_dedicated_exception(tmp_path):
    """库打不开时抛专门异常，而不是裸 sqlite 错误穿透到 HTTP 层。"""
    from scam.server import WorkbenchDbUnavailable, WorkbenchState
    missing = tmp_path / "no" / "such" / "dir" / "events-v3.db"
    state = WorkbenchState(str(missing))
    with pytest.raises(WorkbenchDbUnavailable) as info:
        state._conn()
    assert "OperationalError" in str(info.value)


def test_cameras_keeps_list_contract(tmp_path):
    """cameras() 仍返回列表：既有 5 处调用依赖它，不改成 dict。"""
    from scam.server import WorkbenchState
    missing = tmp_path / "no" / "dir" / "events-v3.db"
    state = WorkbenchState(str(missing))
    assert state.cameras() == []


def test_cameras_result_reports_error(tmp_path):
    """错误状态由 cameras_result() 暴露，不伪装成空列表。"""
    from scam.server import WorkbenchState
    missing = tmp_path / "no" / "dir" / "events-v3.db"
    state = WorkbenchState(str(missing))
    result = state.cameras_result()
    assert result["ok"] is False
    assert result["error"] == "db_unavailable"
    assert result["cameras"] == []


def test_cameras_result_ok_when_db_readable(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = tmp_path / "events-v3.db"
    EventStore(str(db)).close()
    state = WorkbenchState(str(db))
    result = state.cameras_result()
    assert result["ok"] is True
    assert result["error"] is None


def test_error_is_redacted(tmp_path):
    """错误响应不得包含绝对路径（脱敏要求）。"""
    from scam.server import WorkbenchState
    missing = tmp_path / "no" / "dir" / "events-v3.db"
    state = WorkbenchState(str(missing))
    text = json.dumps(state.cameras_result(), ensure_ascii=False)
    assert str(tmp_path) not in text
    assert "unable to open" not in text.lower()


def test_workbench_state_uses_runtime_event_db():
    """根因：工作台读的库必须与运行时写的库一致（不再用 default_db()）。"""
    import inspect
    from scam import win11_convergence as wc
    src = inspect.getsource(wc.main)
    assert "WorkbenchState(event_db" in src, (
        "工作台仍用 default_db() 构造，与运行时事件库不一致")