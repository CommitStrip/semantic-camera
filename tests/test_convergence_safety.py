"""收敛安全与生命周期底座测试：回环强制、监督失败、停止可打断。

全部合成对象/端口 0，不访问真实相机、模型或外网。
"""

from __future__ import annotations

import threading
import time

import pytest

from scam.server import WorkbenchServer, WorkbenchState


def test_workbench_rejects_non_loopback_bind(tmp_path):
    state = WorkbenchState(str(tmp_path / "workbench.db"))
    with pytest.raises(OSError, match="只允许绑定回环"):
        WorkbenchServer(state, host="0.0.0.0", port=0)
    with pytest.raises(OSError, match="只允许绑定回环"):
        WorkbenchServer(state, host="192.168.1.10", port=0)


def test_workbench_accepts_loopback_and_can_bind(tmp_path):
    state = WorkbenchState(str(tmp_path / "workbench.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_source_backoff_is_interruptible(monkeypatch):
    from scam.source import _Cv2Source

    stop = threading.Event()
    stop.set()
    src = _Cv2Source("missing.mp4", stop_event=stop)
    started = time.monotonic()
    ok, frame, ts = src.read()
    elapsed = time.monotonic() - started
    assert (ok, frame, ts) == (False, None, None)
    assert elapsed < 1.0, "停止后不得再等满重连退避窗"
