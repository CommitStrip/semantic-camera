"""文件收尾排空超时的诚实记账（解法③登记项「排空是否总能在 600 秒内完成」
的机制面）。

- _drain_detection：队列有未完成任务 + 超时极短 → 如实返回 False；
  队列无该相机/已完成 → True；
- _finish_media 超时路径：media_results 里出现 detection_drain_timed_out
  标记 + _errors 记账（事件照常按已落库观察收尾，不重开、不补拍——
  完整 finish 流程的编排由既有收尾测试覆盖，本文件只锁超时记账面）。
"""

import queue as queue_mod

from scam.nvr_runtime import ConvergenceRuntime

CAM = "cam-drain"


def _runtime(tmp_path):
    runtime = ConvergenceRuntime(
        [{"id": CAM, "source": "合成"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=None,
        media_runs={CAM: {"run_id": "r1", "anchor": 1000.0,
                          "time_kind": "media_attested", "path": "合成"}},
        event_materials=None)
    return runtime


def test_drain_detection_busy_queue_times_out_honestly(tmp_path):
    """队列有未完成任务 + 超时极短 → False（不假装排空完成）。"""
    runtime = _runtime(tmp_path)
    try:
        state = {"queue": queue_mod.Queue()}
        state["queue"].put("未完成的检测任务")
        runtime._detection_queues[CAM] = state
        assert runtime._drain_detection(CAM, timeout_s=0.05) is False
        # 同一队列清空（任务完成）→ True
        state["queue"].get()
        state["queue"].task_done()
        assert runtime._drain_detection(CAM, timeout_s=0.05) is True
    finally:
        runtime.store.close()


def test_drain_detection_unknown_camera_is_trivially_done(tmp_path):
    """没有检测队列的相机（无检测投递）→ 排空平凡成立 True。"""
    runtime = _runtime(tmp_path)
    try:
        assert runtime._detection_queues.get(CAM) is None
        assert runtime._drain_detection(CAM, timeout_s=0.05) is True
    finally:
        runtime.store.close()


def test_finish_media_records_drain_timeout_flag(tmp_path):
    """排空超时经真实 _finish_media 路径：media_results 出
    detection_drain_timed_out 标记 + _errors 记账（state=interrupted，
    事件不重开不补拍）。stop_event 已置→排空即时退出，无需等 600s。"""
    runtime = _runtime(tmp_path)
    try:
        runtime.store.begin_run("r1", CAM, mode="analyze",
                                time_kind="media_attested",
                                media_anchor=1000.0, start_trusted=True,
                                start_source="container", source_ref="合成")
        state = {"queue": queue_mod.Queue()}
        state["queue"].put("未完成的检测任务")
        runtime._detection_queues[CAM] = state
        runtime.stop_event.set()  # 排空循环即时退出（不等 600s）
        media = {"run_id": "r1", "anchor": 1000.0,
                 "time_kind": "media_attested", "path": "合成"}
        runtime._finish_media(CAM, media, frames=4, last_media_now=1002.0,
                              completed=False)
        result = runtime.media_results[CAM]
        assert result["state"] == "interrupted"
        assert result["detection_drain_timed_out"] is True
        stages = [e.get("stage") for e in runtime._errors]
        assert "detection-drain-timeout" in stages
        # 事件账：无重开/无新事件（本场景本无事件）
        n = runtime.store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        assert n == 0
    finally:
        runtime.store.close()
