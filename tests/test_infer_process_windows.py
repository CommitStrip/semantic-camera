"""真实 Windows 子进程集成验证：不用 mock 替代进程与管道。

用**假 provider**（进程内可构造的确定性后端）跑真实 spawn 子进程，
覆盖：正常启动/推理/停止、重复启停、并发配对、加载失败、推理异常、
超时、工作进程被强杀、重启有界、退出时仍有任务。

注意：假 provider 只替代"模型"，**进程、管道、序列化、身份绑定都是真的**。
"""

from __future__ import annotations

import os
import sys
import time

import pytest

def _import():
    from scam import infer_process
    return infer_process


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows 子进程集成验证")


def _req(m, seq_hint=0, *, run="run-1", evt="evt-1", stage="onset",
         prompt="describe", n_frames=1):
    return m.InferRequest(run_id=run, camera_id="cam-1", event_id=evt,
                          stage=stage, prompt=prompt,
                          frames=[b"FRAME"] * n_frames,
                          frames_meta=[{"position": i}
                                       for i in range(n_frames)],
                          request_seq=seq_hint)


@pytest.fixture
def client_factory(tmp_path, monkeypatch):
    """构造指向"假 provider"的客户端配置，保证不加载真模型。"""
    from scam import infer_process

    def make(**kwargs):
        cfg = {"model_path": str(tmp_path), "provider_kind": "fake"}
        cfg.update(kwargs.pop("config", {}))
        return infer_process.InferProcessClient(config=cfg, **kwargs)
    return make


def _make(tmp_path, **overrides):
    """直接构造客户端（不依赖 fixture，便于单独调用）。"""
    from scam import infer_process
    config = {"model_path": str(tmp_path), "provider_kind": "fake"}
    config.update(overrides.pop("config", {}))
    return infer_process.InferProcessClient(config=config, **overrides)


# ---- 1. 正常启动 / 推理 / 停止 ----

def test_start_infer_stop(tmp_path):
    m = _import()
    client = _make(tmp_path, call_timeout_s=30)
    try:
        status = client.status()
        assert status["state"] == "ready"
        assert status["alive"] is True
        assert status["pid"] != os.getpid(), "必须是独立进程"
        req = _req(m, 0, prompt="hello")
        result = client.infer(req, timeout_s=30)
        assert result.ok is True
        assert result.text.startswith("fake:hello")
        assert result.worker_pid == status["pid"]
        assert result.usage and result.usage["source"] == "provider"
    finally:
        client.close()
    assert client.status()["alive"] is False


def test_repeated_start_stop(tmp_path):
    """重复启停：每次都能起来、都能推理、都不留进程。"""
    for _ in range(3):
        client = _make(tmp_path, call_timeout_s=30)
        try:
            assert client.status()["state"] == "ready"
            result = client.infer(_req(_import(), 0, prompt="x"))
            assert result.ok is True
        finally:
            client.close()
        assert client.status()["alive"] is False


# ---- 2. 并发结果与 usage 对应正确 ----

def test_concurrent_requests_keep_identity(tmp_path):
    """并发提交：每个结果绑回自己的身份与 usage。"""
    import threading
    m = _import()
    client = _make(tmp_path, max_queue=16, call_timeout_s=60,
                   config={"fake_echo_prompt": True})
    results = {}
    errors = []

    def worker(n):
        req = _req(m, 0, run="run-%d" % n, evt="evt-%d" % n,
                   prompt="p%d" % n)
        try:
            res = client.infer(req, timeout_s=60)
            results[n] = res
        except Exception as exc:  # noqa: BLE001
            errors.append((n, type(exc).__name__))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert not errors, errors
        for n in range(6):
            res = results[n]
            assert res.ok is True
            assert res.run_id == "run-%d" % n, "结果串了运行"
            assert res.event_id == "evt-%d" % n, "结果串了事件"
            assert res.text == "echo:p%d" % n, "结果串了 prompt/usage"
            assert res.usage["input_tokens"] == 10
    finally:
        client.close()


# ---- 3. 失败场景：加载失败 / 推理异常 / 超时 / 被强杀 ----

def test_load_failure_is_reported_not_hidden(tmp_path):
    m = _import()
    with pytest.raises(m.IsolationError) as info:
        _make(tmp_path, config={"fake_fail_load": True})
    assert info.value.code in ("model_unavailable", "load_failed")


def test_inference_exception_is_failure_not_success(tmp_path):
    m = _import()
    client = _make(tmp_path, call_timeout_s=30,
                   config={"fake_raise": True})
    try:
        result = client.infer(_req(m, 0))
        assert result.ok is False
        assert result.error["code"] in ("empty_text", "infer_failed")
        assert result.text == ""
    finally:
        client.close()


def test_timeout_returns_failure_not_hang(tmp_path):
    m = _import()
    client = _make(tmp_path, call_timeout_s=60,
                   config={"fake_sleep_s": 5})
    try:
        started = time.monotonic()
        result = client.infer(_req(m, 0), timeout_s=0.5)
        elapsed = time.monotonic() - started
        assert result.ok is False
        assert result.error["code"] == "timeout"
        assert elapsed < 3.0, "超时后必须尽快返回"
    finally:
        client.close(drain_timeout_s=0.5)


def test_killed_worker_reports_failure(tmp_path):
    """强杀工作进程：等待中的请求必须得到失败，不能假装成功。"""
    import threading
    m = _import()
    client = _make(tmp_path, call_timeout_s=60,
                   config={"fake_sleep_s": 3})
    holder = {}

    def run():
        holder["result"] = client.infer(_req(m, 0), timeout_s=30)

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.5)
    process = client._process
    assert process is not None and process.is_alive()
    process.kill()
    thread.join(timeout=30)
    try:
        result = holder.get("result")
        assert result is not None, "等待必须返回"
        assert result.ok is False
        assert result.error["code"] in ("worker_crashed", "timeout",
                                        "empty_text", "infer_failed")
        assert client.status()["alive"] is False
    finally:
        client.close()


# ---- 4. 重启后旧结果被拒绝 ----

def test_restart_rejects_stale_run_results(tmp_path):
    """重启后，旧运行请求的迟到结果不能被当作本次结果。"""
    m = _import()
    client = _make(tmp_path, call_timeout_s=60,
                   config={"fake_sleep_s": 2})
    old_req = _req(m, 0, run="run-old", evt="evt-old")
    # 旧请求在途时强杀并重启
    client.submit(old_req)
    time.sleep(0.3)
    outcome = client.note_worker_death("test kill")
    assert outcome["restart"] is True
    try:
        # 新运行的请求照常工作
        new_result = client.infer(_req(m, 0, run="run-new", evt="evt-new"),
                                  timeout_s=60)
        assert new_result.ok is True
        assert new_result.run_id == "run-new"
        # 旧运行的请求必须有明确结局（失败），且不会是 run-new 的成功结果
        stale = client.wait(old_req, timeout_s=3)
        assert stale.run_id == "run-old"
        assert stale.ok is False, "旧运行的结果不能变成成功"
    finally:
        client.close()


# ---- 5. 队列上限与退出时仍有任务 ----

def test_backpressure_when_queue_full(tmp_path):
    """队列满时明确背压，不静默丢弃已接受任务。"""
    m = _import()
    client = _make(tmp_path, max_queue=2, call_timeout_s=60,
                   config={"fake_sleep_s": 1})
    try:
        first = client.submit(_req(m, 0, run="a"))
        second = client.submit(_req(m, 0, run="b"))
        third = client.submit(_req(m, 0, run="c"))
        assert first["accepted"] is True
        assert second["accepted"] is True
        assert third["accepted"] is False
        assert third["reason"] == "backpressure"
        # 已接受的两个必须能拿到结果（不是被静默丢掉）
        r1 = client.wait(_req(m, first["request_seq"], run="a"),
                         timeout_s=30)
        assert r1.ok is True
    finally:
        client.close(drain_timeout_s=0.5)


def test_close_reports_unfinished_tasks(tmp_path):
    """退出时仍有任务：如实报告，不假装都完成了。"""
    m = _import()
    client = _make(tmp_path, call_timeout_s=60,
                   config={"fake_sleep_s": 3})
    client.submit(_req(m, 0, run="slow"))
    time.sleep(0.3)
    outcome = client.close(drain_timeout_s=0.2)
    assert isinstance(outcome["unfinished"], list)
    assert any(item["run_id"] == "slow"
               for item in outcome["unfinished"]), (
        "未完成的任务必须被报告，不能静默丢弃")


# ---- 6. 重启次数有界 ----

def test_restart_limit_enforced(tmp_path):
    client = _make(tmp_path, max_restarts=2, call_timeout_s=30)
    try:
        assert client.note_worker_death("x")["restart"] is True
        assert client.note_worker_death("x")["restart"] is True
        third = client.note_worker_death("x")
        assert third["restart"] is False
        assert third["reason"] == "restart_limit_reached"
        assert client.status()["restart_refused"] is True
    finally:
        client.close()


# ---- 7. 不留孤儿进程 ----

def test_close_leaves_no_child_process(tmp_path):
    import psutil
    client = _make(tmp_path, call_timeout_s=30)
    pid = client.status()["pid"]
    assert pid and pid != os.getpid()
    assert psutil.pid_exists(pid)
    client.close()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and psutil.pid_exists(pid):
        time.sleep(0.1)
    assert not psutil.pid_exists(pid), "停止后不得留下子进程"