"""桌面后端 stdout 只能是协议：人类可读输出必须落日志。

真实缺陷（首启即撞）：外壳把后端 stdout 当 JSONL 协议流读，而 stdout 同时承载
print/cv2 告警——一次正常的"相机连不上"启动失败被报成"后端通信异常或非正常退出"。
这些测试锁住三件事：协议流隔离、日志落盘、启动失败以固定码上报且用户主动停止
不算失败。
"""

import json
import os
import sys

from scam import win11_desktop as desktop


class _RecordingBridge:
    instances = []

    def __init__(self, *args, **kwargs):
        self.emitted = []
        _RecordingBridge.instances.append(self)

    def hook(self, event, **_fields):
        # 真实桥把 http_ready 翻译成 navigate+ready；测试桩保持同样的可判别性
        self.emitted.append("ready" if event == "http_ready" else event)

    def watch_stdin(self, *_args, **_kwargs):
        return None

    def emit_navigate(self, *_args, **_kwargs):
        return None

    def _emit(self, event, **fields):
        self.emitted.append(event)


class _Edition:
    def __init__(self, config):
        self._config = config

    def default_config(self):
        return self._config


def _patch_shell(monkeypatch, config):
    import scam.editions as editions
    monkeypatch.setattr(editions, "WIN11_WORKSTATION", _Edition(str(config)))
    _RecordingBridge.instances = []
    monkeypatch.setattr(desktop, "DesktopBackendBridge",
                        lambda *a, **k: _RecordingBridge(*a, **k))


def test_human_output_never_reaches_protocol_stream(tmp_path):
    read_fd, write_fd = os.pipe()
    saved = (os.dup(1), os.dup(2))
    saved_streams = (sys.stdout, sys.stderr)
    try:
        os.dup2(write_fd, 1)
        isolated = desktop.isolate_backend_streams(log_dir=tmp_path)
        assert isolated is not None
        protocol, _previous = isolated
        print("人类可读：相机连不上，请看日志")
        protocol.write(json.dumps({"event": "failed",
                                   "code": "startup_failed"}) + "\n")
        protocol.flush()
        protocol.close()
    finally:
        sys.stdout, sys.stderr = saved_streams
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        for fd in saved:
            os.close(fd)
        os.close(write_fd)

    chunks = []
    while True:
        chunk = os.read(read_fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(read_fd)

    protocol_text = b"".join(chunks).decode("utf-8")
    assert "startup_failed" in protocol_text
    assert "人类可读" not in protocol_text

    log_text = (tmp_path / desktop.LOG_FILE_NAME).read_text(encoding="utf-8")
    assert "人类可读" in log_text
    assert "startup_failed" not in log_text


def test_log_file_rotates_instead_of_growing_forever(tmp_path):
    path = tmp_path / desktop.LOG_FILE_NAME
    path.write_text("x" * 64, encoding="utf-8")
    desktop._rotate_log(path, limit=8)
    assert not path.exists()
    assert (tmp_path / (desktop.LOG_FILE_NAME + ".1")).is_file()


def test_desktop_main_does_not_isolate_injected_test_streams(
        tmp_path, monkeypatch):
    config = tmp_path / "cameras.json"
    config.write_text("{}", encoding="utf-8")
    _patch_shell(monkeypatch, config)

    def explode(*_args, **_kwargs):
        raise AssertionError("注入 stdin 时不得改动进程 stdout")

    monkeypatch.setattr(desktop, "isolate_backend_streams", explode)

    code = desktop.desktop_main(["--config", str(config)], edition="win11",
                                runtime_main=lambda *_a, **_k: 0,
                                setup_runner=lambda *_a, **_k: True,
                                stdin=None)
    assert code == 0


def test_startup_failure_emits_fixed_code(tmp_path, monkeypatch):
    config = tmp_path / "cameras.json"
    config.write_text("{}", encoding="utf-8")
    _patch_shell(monkeypatch, config)

    code = desktop.desktop_main(["--config", str(config)], edition="win11",
                                runtime_main=lambda *_a, **_k: 2,
                                setup_runner=lambda *_a, **_k: True,
                                stdin=None)
    assert code == 2
    bridge = _RecordingBridge.instances[-1]
    assert "failed" in bridge.emitted


def test_user_requested_stop_is_not_reported_as_failure(tmp_path, monkeypatch):
    config = tmp_path / "cameras.json"
    config.write_text("{}", encoding="utf-8")
    _patch_shell(monkeypatch, config)

    def runtime_main(_argv, **kwargs):
        kwargs["stop_event"].set()
        return 3

    code = desktop.desktop_main(["--config", str(config)], edition="win11",
                                runtime_main=runtime_main,
                                setup_runner=lambda *_a, **_k: True,
                                stdin=None)
    assert code == 3
    bridge = _RecordingBridge.instances[-1]
    assert "failed" not in bridge.emitted


def test_ready_then_nonzero_exit_is_not_a_startup_failure(tmp_path, monkeypatch):
    config = tmp_path / "cameras.json"
    config.write_text("{}", encoding="utf-8")
    _patch_shell(monkeypatch, config)

    def runtime_main(_argv, **kwargs):
        kwargs["lifecycle_hook"]("http_ready", host="127.0.0.1", port=8600)
        return 1

    code = desktop.desktop_main(["--config", str(config)], edition="win11",
                                runtime_main=runtime_main,
                                setup_runner=lambda *_a, **_k: True,
                                stdin=None)
    assert code == 1
    bridge = _RecordingBridge.instances[-1]
    assert "failed" not in bridge.emitted
