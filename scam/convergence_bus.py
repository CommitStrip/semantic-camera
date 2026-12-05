"""convergence_bus.py —— 收敛主链的进程内事件总线（P0-4 SSE 数据源）。

边界：
- 只做**通知**，不承载真值：订阅者收到通知后仍去事件库读最新状态；
- 有界：每个订阅者队列满时丢弃最旧事件，绝不阻塞写入方；
- 线程安全；订阅者异常不影响发布方。

事件类型（与前端增量刷新对应）：
- `event_opened`  新事件建立
- `event_closed`  事件闭合
- `description_added` 新增描述版本
"""

from __future__ import annotations

import collections
import queue
import threading
import time

#: 单订阅者队列上限：慢客户端不会拖住发布方。
SUBSCRIBER_QUEUE = 64

#: 重连补发缓冲：只保留最近这么多条带序号的推送。
REPLAY_HISTORY = 256


class ConvergenceBus:
    """有界、线程安全、绝不阻塞发布方的通知总线。

    每条推送都带单调递增的 ``seq``（断线重连时前端带 ``Last-Event-ID``，
    服务端按序号补发，前端再按 id + 版本去重）。补发缓冲有界：
    客户端离线太久时如实少补（而不是无限占内存）。
    """

    def __init__(self, max_queue=SUBSCRIBER_QUEUE, history=REPLAY_HISTORY):
        self.max_queue = int(max_queue)
        self._subscribers = set()
        self._lock = threading.Lock()
        self._seq = 0
        self._history = collections.deque(maxlen=max(1, int(history)))
        self.published = 0
        self.dropped = 0

    def subscribe(self):
        """返回一个新订阅队列；调用方负责 unsubscribe。"""
        subscriber = queue.Queue(maxsize=self.max_queue)
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber):
        with self._lock:
            self._subscribers.discard(subscriber)

    def subscriber_count(self):
        with self._lock:
            return len(self._subscribers)

    def last_seq(self):
        """当前最新序号（前端初次连接时用作起点）。"""
        with self._lock:
            return self._seq

    def replay_since(self, last_id):
        """返回序号大于 ``last_id`` 的已推送副本；非法入参返回空列表。"""
        try:
            since = int(last_id)
        except (TypeError, ValueError):
            return []
        with self._lock:
            return [dict(item) for item in self._history
                    if int(item.get("seq") or 0) > since]

    def publish(self, event_type, **fields):
        """发布通知；订阅者队列满时丢最旧，永不阻塞。"""
        payload = {"type": event_type, "t": time.time()}
        payload.update(fields)
        with self._lock:
            self._seq += 1
            payload["seq"] = self._seq
            payload["id"] = self._seq
            self._history.append(dict(payload))
            subscribers = list(self._subscribers)
        self.published += 1
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(payload)
            except queue.Full:
                # 丢最旧再放最新：宁可少推一次，也不阻塞事件写入。
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(payload)
                except (queue.Empty, queue.Full):
                    pass
                self.dropped += 1
        return payload

    def status(self):
        with self._lock:
            return {"subscribers": len(self._subscribers),
                    "published": self.published, "dropped": self.dropped,
                    "max_queue": self.max_queue, "last_seq": self._seq,
                    "history": len(self._history)}
