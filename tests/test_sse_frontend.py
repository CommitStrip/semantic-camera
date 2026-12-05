"""前端 SSE 订阅：订阅、退避重连、心跳忽略、按 id+版本去重。

旧单文件页面的内联脚本已退场，等价约束落在模块化前端（js/store.js 管连接，
js/api.js 只做 REST 读取）：

- 订阅：EventSource 打开 ``/api/stream``，重复调用复用同一条连接；
- 退避：断线按 5s→10s→30s 重连，旧界面的 3 秒轮询兜底不再需要；
- 心跳：hello/ping 只是保活，不进业务；
- 去重：每条消息按事件身份+类型+版本记入 ``seen``，重连补发不重复渲染；
  hello 帧的 ``boot_id`` 变了说明后端换了进程，必须清空去重表并全量重拉，
  否则新进程从 1 开始的序号会把新事件当成重复。
"""

from __future__ import annotations

from tests.ui_assets import read_ui_js


def _store():
    return read_ui_js("store.js")


def test_page_subscribes_to_stream():
    """SSE 连接只由状态层建立，接口层不建流。"""
    store = _store()
    api = read_ui_js("api.js")
    assert "from './api.js'" in store
    assert "function streamUrl()" in store
    assert "const base = '/api/stream';" in store
    # 重连要带上次的序号；后端据此补发错过的消息。
    assert "last_event_id=" in store
    assert "new EventSource(streamUrl())" in store
    # 重复调用必须复用同一条连接，避免每次进入页面都新建。
    assert "if (stream) return stream;" in store
    assert "EventSource" not in api


def test_stream_reconnects_with_backoff():
    """断线不再靠 3 秒轮询，而是 5/10/30 秒退避重连。"""
    store = _store()
    assert "const RECONNECT_DELAYS = [5000, 10000, 30000];" in store
    assert ("const delay = RECONNECT_DELAYS[Math.min(reconnectAttempt, "
            "RECONNECT_DELAYS.length - 1)];") in store
    assert "reconnectTimer = setTimeout(() => {" in store
    assert "connectStream();" in store


def test_page_ignores_heartbeat_messages():
    """hello/ping 只保活，不能当业务消息渲染。"""
    store = _store()
    assert "if (!type || type === 'ping') return;" in store
    # hello 单独处理：只读取 boot_id 判断后端是否换了进程。
    assert "if (type === 'hello')" in store
    assert "resetForNewBoot(payload.boot_id || null)" in store


def test_stream_dedups_by_event_identity_and_version():
    """重连补发与实时推送重复到达时，按事件身份+类型+版本去重。"""
    store = _store()
    assert "const seen = new Set();" in store
    assert "function alreadySeen(key)" in store
    assert "function dedupeKey(payload)" in store
    assert "identity}:${type}:" in store
    assert "const key = dedupeKey(payload);" in store
    assert "if (alreadySeen(key)) return;" in store
    # 后端重启后序号从 1 重来：boot_id 变了必须清空去重表并全量重拉，
    # 否则新事件会被旧序号当成重复吞掉。
    assert "if (previous !== null)" in store
    assert "seen.clear();" in store
    assert "state.lastEventId = null;" in store
    # 重连带 Last-Event-ID：记下后端给的事件 id，补发的内容据此去重。
    assert "if (event.lastEventId) state.lastEventId = event.lastEventId;" in store
