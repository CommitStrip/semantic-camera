"""P0-3：健康检查必须反映收敛运行时的相机，而不是“状态未知”。"""

from __future__ import annotations

import threading
import urllib.request
import json

import numpy as np

from scam.server import WorkbenchServer, WorkbenchState


class FakeRuntime:
    def __init__(self, rows):
        self._rows = rows

    def snapshot(self):
        return {"cameras": self._rows}


def _serve(tmp_path, runtime):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.runtime = runtime
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _health(server):
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    with urllib.request.urlopen(base + "/api/health", timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def test_health_lists_runtime_cameras(tmp_path):
    runtime = FakeRuntime([{"camera": "cam1", "online": True,
                            "has_frame": True}])
    server, thread = _serve(tmp_path, runtime)
    try:
        payload = _health(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert payload["count"] == 1
    assert payload["cameras"][0]["id"] == "cam1"
    assert payload["cameras"][0]["online"] is True


def test_health_excludes_offline_cameras(tmp_path):
    """离线相机不得进入基线 cameras 列表（旧语义只表示正在出图）。"""
    runtime = FakeRuntime([{"camera": "cam1", "online": False,
                            "has_frame": False}])
    server, thread = _serve(tmp_path, runtime)
    try:
        payload = _health(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert payload["cameras"] == []
    assert payload["count"] == 0


def test_health_without_runtime_keeps_empty_shape(tmp_path):
    server, thread = _serve(tmp_path, None)
    try:
        payload = _health(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert payload["cameras"] == []
    assert payload["count"] == 0


def test_health_survives_snapshot_error(tmp_path):
    class Broken:
        def snapshot(self):
            raise RuntimeError("boom")

    server, thread = _serve(tmp_path, Broken())
    try:
        payload = _health(server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert payload["cameras"] == []
