"""SSE 总线：有界、不阻塞、真实推送。"""

from __future__ import annotations

import queue
import threading
import time

from scam.convergence_bus import ConvergenceBus


def test_publish_reaches_subscriber():
    bus = ConvergenceBus()
    subscriber = bus.subscribe()
    bus.publish("event_opened", event_id="e1")
    payload = subscriber.get(timeout=1.0)
    assert payload["type"] == "event_opened"
    assert payload["event_id"] == "e1"
    assert "t" in payload


def test_multiple_subscribers_all_receive():
    bus = ConvergenceBus()
    first, second = bus.subscribe(), bus.subscribe()
    bus.publish("event_closed", event_id="e1")
    assert first.get(timeout=1.0)["type"] == "event_closed"
    assert second.get(timeout=1.0)["type"] == "event_closed"


def test_unsubscribe_stops_delivery():
    bus = ConvergenceBus()
    subscriber = bus.subscribe()
    bus.unsubscribe(subscriber)
    bus.publish("event_opened", event_id="e1")
    assert subscriber.empty()
    assert bus.subscriber_count() == 0


def test_slow_subscriber_never_blocks_publisher():
    """队列满时必须丢最旧并立即返回，绝不阻塞事件写入。"""
    bus = ConvergenceBus(max_queue=2)
    subscriber = bus.subscribe()
    started = time.monotonic()
    for index in range(200):
        bus.publish("event_updated", event_id="e%d" % index)
    elapsed = time.monotonic() - started
    assert elapsed < 1.0, "发布方被慢订阅者阻塞"
    assert subscriber.qsize() <= 2
    assert bus.status()["dropped"] > 0


def test_publish_without_subscribers_is_noop():
    bus = ConvergenceBus()
    bus.publish("event_opened", event_id="e1")
    assert bus.published == 1


def test_status_reports_counts():
    bus = ConvergenceBus(max_queue=4)
    bus.subscribe()
    bus.publish("event_opened", event_id="e1")
    status = bus.status()
    assert status["subscribers"] == 1
    assert status["published"] == 1
    assert status["max_queue"] == 4


def test_concurrent_publish_is_safe():
    bus = ConvergenceBus()
    subscriber = bus.subscribe()
    errors = []

    def worker(index):
        try:
            for n in range(50):
                bus.publish("event_updated", event_id="e%d-%d" % (index, n))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert bus.status()["published"] == 200
