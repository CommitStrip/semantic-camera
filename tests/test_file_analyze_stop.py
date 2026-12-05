"""P2：混合模式下文件分析线程必须纳入停机管理。

原缺陷：文件分析在守护线程里跑，停机只发信号不等它，可能在分析结果
写完之前就报告正常退出。

修复：runtime.register_aux_thread() 登记；stop() 有界等待；超时未退出
则进入 threads_alive，调用方据此返回异常退出码。
"""

from __future__ import annotations

import threading
import time

import pytest


class _FakeRuntime:
    """只保留登记/等待相关行为的最小替身。"""

    def __init__(self, *, stop_timeout=0.3):
        self._aux_threads = []
        self.aux_stop_timeout_s = stop_timeout
        self.stop_event = threading.Event()

    def register_aux_thread(self, thread, *, timeout_s=None):
        if timeout_s is not None:
            self.aux_stop_timeout_s = float(timeout_s)
        if thread not in self._aux_threads:
            self._aux_threads.append(thread)
        return thread

    def wait_aux(self):
        for worker in list(self._aux_threads):
            worker.join(timeout=float(self.aux_stop_timeout_s))
        return [t.name for t in self._aux_threads if t.is_alive()]


def test_register_aux_thread_is_idempotent():
    """同一条线程重复登记只保留一份。"""
    runtime = _FakeRuntime()
    worker = threading.Thread(target=lambda: None, name="w")
    runtime.register_aux_thread(worker)
    runtime.register_aux_thread(worker)
    assert len(runtime._aux_threads) == 1


def test_register_accepts_custom_timeout():
    runtime = _FakeRuntime()
    worker = threading.Thread(target=lambda: None, name="w")
    runtime.register_aux_thread(worker, timeout_s=1.5)
    assert runtime.aux_stop_timeout_s == 1.5


def test_finished_thread_not_reported_alive():
    """正常收尾：结果写完再报告停止，不列存活线程。"""
    runtime = _FakeRuntime()
    written = []

    def analyze():
        time.sleep(0.1)
        written.append("最后一条结果")

    worker = threading.Thread(target=analyze, name="convergence-file-analyze")
    worker.start()
    runtime.register_aux_thread(worker)
    alive = runtime.wait_aux()
    assert written == ["最后一条结果"], "结果必须在报告停止前写完"
    assert alive == [], alive
    assert not worker.is_alive()


def test_hung_thread_reported_alive():
    """超时：仍存活的线程必须出现在停止结果里。"""
    runtime = _FakeRuntime(stop_timeout=0.2)
    release = threading.Event()

    def analyze():
        release.wait(5.0)

    worker = threading.Thread(target=analyze, name="convergence-file-analyze")
    worker.start()
    try:
        runtime.register_aux_thread(worker)
        started = time.monotonic()
        alive = runtime.wait_aux()
        elapsed = time.monotonic() - started
        assert alive == ["convergence-file-analyze"], alive
        assert elapsed < 1.0, "等待必须有界，实际 %.2fs" % elapsed
    finally:
        release.set()
        worker.join(timeout=2.0)


def test_runtime_registers_real_api():
    """真实 runtime 具备登记接口与超时属性（接口契约）。"""
    from scam.win11_convergence import ConvergenceRuntime

    assert hasattr(ConvergenceRuntime, "register_aux_thread")
    source = getattr(ConvergenceRuntime, "register_aux_thread")
    assert callable(source)


def test_file_analyze_thread_is_registered_in_source():
    """文件分析线程创建处必须调用 register_aux_thread。"""
    import inspect

    from scam import win11_convergence
    src = inspect.getsource(win11_convergence.main)
    assert "convergence-file-analyze" in src
    assert "register_aux_thread" in src, "文件分析线程未登记到 runtime"
    assert "analyze_thread.start()" in src


def test_stop_waits_for_aux_threads_in_source():
    """stop() 必须对辅助线程做有界等待，并把存活者并入 alive。"""
    import inspect

    from scam.win11_convergence import ConvergenceRuntime
    src = inspect.getsource(ConvergenceRuntime.stop)
    assert "_aux_threads" in src
    assert "aux_stop_timeout_s" in src
    assert "is_alive()" in src