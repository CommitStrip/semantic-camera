"""收敛安全与生命周期底座测试：回环强制、监督失败、停止可打断。

全部合成对象/端口 0，不访问真实相机、模型或外网。
"""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest

from scam import nvr
from scam.server import WorkbenchServer, WorkbenchState


class _FastStop:
    """首轮不停止，次轮停止——用于有界验证监督循环。"""

    def __init__(self):
        self.calls = 0
        self._set = False

    def wait(self, timeout=None):
        self.calls += 1
        return self._set

    def set(self):
        self._set = True

    def is_set(self):
        return self._set


class _DeadThread:
    def __init__(self):
        self.joined = False

    def is_alive(self):
        return False


def test_all_camera_threads_dead_makes_runtime_fail():
    stop = _FastStop()
    dead = [_DeadThread(), _DeadThread()]
    failures = nvr._supervise_camera_threads(dead, stop)
    assert failures == [0, 1]
    assert stop.is_set(), "全部相机死亡必须置停止，不能继续冒充值守"


def test_partial_camera_death_keeps_runtime_alive():
    stop = _FastStop()

    class Alive:
        def is_alive(self):
            return True

    class ScriptedStop(_FastStop):
        def wait(self, timeout=None):
            self.calls += 1
            if self.calls >= 2:
                self.set()
            return self.is_set()

    stop = ScriptedStop()
    failures = nvr._supervise_camera_threads([_DeadThread(), Alive()], stop)
    assert failures == []
    assert stop.is_set(), "正常停止路径应由外部停止信号结束"


def test_workbench_rejects_non_loopback_bind(tmp_path):
    state = WorkbenchState(str(tmp_path / "workbench.db"))
    with pytest.raises(OSError, match="只允许绑定回环"):
        WorkbenchServer(state, host="0.0.0.0", port=0)
    with pytest.raises(OSError, match="只允许绑定回环"):
        WorkbenchServer(state, host="192.168.1.10", port=0)


def test_workbench_accepts_loopback_and_can_bind(tmp_path):
    state = WorkbenchState(str(tmp_path / "workbench.db"))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_camera_source_receives_stop_event(monkeypatch, tmp_path):
    captured = {}
    source_instance = []

    class Source:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)
            self.stop_event = None
            source_instance.append(self)

        def open(self):
            return True

        def close(self):
            pass

    stop = threading.Event()
    stop.set()                        # 预置停机：构建后立即退出
    monkeypatch.setattr(nvr, "CameraSource", Source)
    state = SimpleNamespace(monitors={}, runtime=None)
    nvr._run_camera({"id": "cam", "source": "clip.mp4",
                     "source_kind": "file", "detector": {}},
                    [], str(tmp_path / "e.db"), stop, state)
    assert source_instance[0].stop_event is stop, \
        "生产相机源必须收到 stop_event，退避等待才能被停机打断"


def test_source_backoff_is_interruptible(monkeypatch):
    from scam.source import _Cv2Source

    stop = threading.Event()
    stop.set()
    src = _Cv2Source("missing.mp4", stop_event=stop)
    started = time.monotonic()
    ok, frame, ts = src.read()
    elapsed = time.monotonic() - started
    assert (ok, frame, ts) == (False, None, None)
    assert elapsed < 1.0, "停止后不得再等满重连退避窗"
