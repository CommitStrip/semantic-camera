"""推理子进程隔离回归：请求/结果绑定、有界队列、崩溃与重启语义。

背景：当前本地重模型（InternVL）在**主服务进程内的专属线程**里加载与推理
（win11_l3_backend 的 ThreadPoolExecutor(max_workers=1)）。模型卡死或崩溃会
拖住主服务，且无法强杀。本轮把它移到独立子进程。

本文件先锁定**必须成立的行为**（实现前应红），再驱动实现
（scam/infer_process.py）：
1. 请求/结果按 (run, camera, event, stage) 严格绑定，不串结果。
2. 重启后旧运行的结果被拒绝，不发布。
3. 队列有界 + 明确背压（不静默丢已接受任务）。
4. 崩溃/超时/加载失败如实上报，不转成成功。
5. 重启次数有界，不无限重启。
6. 停止后不留孤儿进程。
"""

from __future__ import annotations

import os
import sys

import pytest


def _mod():
    from scam import infer_process
    return infer_process


# ---- 一、模块与协议存在 ----

def test_module_exposes_required_surface():
    m = _mod()
    for name in ("InferProcessClient", "InferRequest", "InferResult",
                 "IsolationError", "MAX_RESTARTS"):
        assert hasattr(m, name), name


def test_spawn_uses_windows_spawn_and_has_main_guard():
    """必须用 spawn 启动（Windows 兼容）且入口有 __main__ 保护。"""
    m = _mod()
    src = open(m.__file__, encoding="utf-8").read()
    assert "spawn" in src, "Windows 下必须用 spawn 上下文"
    assert 'if __name__ == "__main__"' in src, "必须有入口保护防递归启动"


# ---- 二、请求标识绑定 ----

def test_request_identity_roundtrip():
    m = _mod()
    req = m.InferRequest(run_id="run-1", camera_id="cam-1",
                         event_id="evt-1", stage="onset",
                         prompt="p", frames=[b"x"], frames_meta=[{}],
                         request_seq=7)
    payload = req.to_wire()
    back = m.InferRequest.from_wire(payload)
    assert (back.run_id, back.camera_id, back.event_id, back.stage) == (
        "run-1", "cam-1", "evt-1", "onset")
    assert back.request_seq == 7


def test_result_rejects_mismatched_identity():
    """结果的身份必须与请求一致；不一致即污染，必须拒绝。"""
    m = _mod()
    req = m.InferRequest(run_id="run-1", camera_id="cam-1",
                         event_id="evt-1", stage="onset",
                         prompt="p", frames=[b"x"], frames_meta=[{}],
                         request_seq=1)
    res = m.InferResult(run_id="run-2", camera_id="cam-1",
                        event_id="evt-1", stage="onset",
                        request_seq=1, ok=True, text="t", usage=None,
                        error=None)
    with pytest.raises(m.IsolationError):
        m.check_result_identity(req, res)


def test_result_rejects_stale_run_after_restart():
    """重启后旧 run 的迟到结果必须被拒（不能发布）。"""
    m = _mod()
    req = m.InferRequest(run_id="run-new", camera_id="cam-1",
                         event_id="evt-1", stage="onset",
                         prompt="p", frames=[b"x"], frames_meta=[{}],
                         request_seq=1)
    stale = m.InferResult(run_id="run-old", camera_id="cam-1",
                          event_id="evt-1", stage="onset",
                          request_seq=1, ok=True, text="old", usage=None,
                          error=None)
    with pytest.raises(m.IsolationError):
        m.check_result_identity(req, stale)


# ---- 三、有界队列与背压 ----

def test_queue_is_bounded_and_reports_backpressure():
    m = _mod()
    client = m.InferProcessClient(max_queue=2, autostart=False)
    try:
        assert client.max_queue == 2
        # 未启动时提交不应谎称成功
        outcome = client.submit(_req(m, seq=1))
        assert outcome["accepted"] is False
        assert outcome["reason"] in ("not_started", "backpressure")
    finally:
        client.close()


def _req(m, seq=1, run="run-1", cam="cam-1", evt="evt-1", stage="onset"):
    return m.InferRequest(run_id=run, camera_id=cam, event_id=evt,
                          stage=stage, prompt="p", frames=[b"x"],
                          frames_meta=[{}], request_seq=seq)


# ---- 四、重启次数有界 ----

def test_restart_is_bounded():
    m = _mod()
    client = m.InferProcessClient(max_restarts=2, autostart=False)
    try:
        for _ in range(2):
            client.note_worker_death("test")
        outcome = client.note_worker_death("test")
        assert outcome["restart"] is False
        assert outcome["reason"] == "restart_limit_reached"
    finally:
        client.close()


# ---- 五、失败不转成成功 ----

def test_failure_result_is_never_ok():
    m = _mod()
    res = m.InferResult.failure(
        request=_req(m), code="worker_crashed", detail="exit=-1")
    assert res.ok is False
    assert res.error["code"] == "worker_crashed"
    assert not res.text