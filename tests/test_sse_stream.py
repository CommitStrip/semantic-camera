"""SSE 端点：连接可建立、事件可推送、断开可退出。"""

from __future__ import annotations

import json
import threading
import time
import urllib.request

import pytest

from scam.convergence_bus import ConvergenceBus
from scam.server import WorkbenchServer, WorkbenchState


@pytest.fixture()
def served(tmp_path):
    bus = ConvergenceBus()
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0, bus=bus)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, bus
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _read_events(url, count, timeout=8.0):
    """读 SSE 流直到收到 count 条 data 行或超时。"""
    received = []
    deadline = time.monotonic() + timeout
    with urllib.request.urlopen(url, timeout=timeout) as response:
        assert response.headers.get("Content-Type") == "text/event-stream"
        for raw in response:
            if time.monotonic() > deadline:
                break
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:"):
                received.append(json.loads(line[len("data:"):].strip()))
                if len(received) >= count:
                    break
    return received


def test_stream_sends_hello(served):
    server, _bus = served
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    events = _read_events(base + "/api/stream", 1)
    assert events and events[0]["type"] == "hello"


def test_stream_pushes_published_event(served):
    server, bus = served
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    publisher = threading.Timer(
        0.4, lambda: bus.publish("event_opened", event_id="e1"))
    publisher.start()
    events = _read_events(base + "/api/stream", 2)
    types = [item["type"] for item in events]
    assert "hello" in types
    assert "event_opened" in types


def test_stream_subscriber_cleaned_up(served):
    server, bus = served
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    _read_events(base + "/api/stream", 1)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and bus.subscriber_count() > 0:
        time.sleep(0.05)
    assert bus.subscriber_count() == 0, "客户端断开后订阅必须被清理"


def test_stream_unavailable_without_bus(tmp_path):
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    server.bus = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        with urllib.request.urlopen(base + "/api/stream", timeout=5) as response:
            status = response.status
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "code", None)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert status == 503
