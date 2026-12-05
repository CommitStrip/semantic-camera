"""关闭顺序：必须先把待闭合事件的理解投递出去，再关理解队列。"""

from __future__ import annotations

import sqlite3
import time

import numpy as np

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _runtime_with_open_event(tmp_path):
    """构造一个带开放事件的 runtime（不启动线程）。"""
    from scam.win11_convergence import ConvergenceRuntime

    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "e.db"),
        adapter_factory=lambda camera: None)
    projector = EventProjector(runtime.store)
    projector.observe(Observation.build(
        camera_id="cam1", run_id="r1", kind="motion",
        observed_at=1000.0, frame_id="f1"))
    assert runtime.store.list_open_events(), "构造失败：没有开放事件"
    return runtime


def test_shutdown_closes_events_before_understanding_queue(tmp_path):
    """关闭时，仍开放的事件必须在理解队列关闭**之前**被处理。

    实测：长时间事件在停机时才闭合，若先关理解队列，这些事件
    永远拿不到描述与裁图（真实素材上裁图从 3 条掉到 0 条）。
    """
    runtime = _runtime_with_open_event(tmp_path)
    submitted = []

    class _Spy:
        def submit(self, *args, **kwargs):
            submitted.append(args)
            return True

        def close(self):
            submitted.append(("closed",))

    runtime.understanding = _Spy()
    runtime.frames.ring("cam1").push(np.zeros((360, 640, 3), np.uint8), 1001.0)
    runtime.stop()

    actions = [item[0] if item and isinstance(item[0], str) else "submit"
               for item in submitted]
    assert "closed" in actions, "理解队列没有被关闭"
    # 关闭动作必须是最后一步
    assert actions[-1] == "closed", (
        "理解队列在事件闭合前就被关闭了：%s" % (actions,))
    assert len(actions) >= 2, "停机时没有为待闭合事件投递理解"


def test_stop_closes_all_open_events(tmp_path):
    """停机必须闭合全部开放事件（用独立连接复核，stop 后主连接已关）。"""
    db_path = tmp_path / "e.db"
    runtime = _runtime_with_open_event(tmp_path)
    runtime.understanding = type("_Q", (), {
        "submit": lambda *a, **k: True, "close": lambda *a, **k: None})()
    runtime.stop()
    conn = sqlite3.connect(str(db_path))
    try:
        open_count = conn.execute(
            "SELECT COUNT(*) FROM events WHERE state='open'").fetchone()[0]
    finally:
        conn.close()
    assert open_count == 0, "停机后仍有开放事件"
