"""P2-2 复核：向导跳转必须用绑定成功后发布的实际地址，不是启动前的猜测。

第 37 轮回归：上一版只做了启动前试探绑定，但向导打开到工作台真正绑定
之间隔着用户填表的整段时间，期间候选端口被占时工作台仍会顺延。
本轮：watcher 每轮重读 runtime.json（绑定成功后由 bind_workbench 发布），
并校验 pid 只认本次实例。"""

from __future__ import annotations

import json
import socket
import threading
import time


READY_BODY = b'{"ready": true}'
READY_RESP = (b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
              + ('Content-Length: %d\r\n' % len(READY_BODY)).encode()
              + b'Connection: close\r\n\r\n' + READY_BODY)


def _serve_ready(sock):
    while True:
        try:
            conn, _ = sock.accept()
        except OSError:
            return
        try:
            conn.recv(4096)
            conn.sendall(READY_RESP)
        except OSError:
            pass
        finally:
            conn.close()


def _listen(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(4)
    threading.Thread(target=_serve_ready, args=(sock,), daemon=True).start()
    return sock


def _write_runtime(root, pid, port):
    import os
    os.makedirs(str(root) + "/storage", exist_ok=True)
    with open(str(root) + "/storage/runtime.json", "w",
            encoding="utf-8") as fh:
        json.dump({"pid": pid, "host": "127.0.0.1", "port": port}, fh)


def _state(tmp_path, *, runtime_root=None, expected_pid=None):
    from scam.setup_wizard import SetupState
    return SetupState(str(tmp_path / "cfg.json"), "tok",
                      handoff_url="http://127.0.0.1:8600/",
                      handoff_seconds=3.0,
                      runtime_root=runtime_root, expected_pid=expected_pid)


def test_published_url_from_runtime_file(tmp_path):
    """绑定成功后发布的 runtime.json 能被读成实际地址。"""
    from scam.setup_wizard import _published_workbench_url
    _write_runtime(tmp_path, 4242, 8611)
    state = _state(tmp_path, runtime_root=tmp_path, expected_pid=4242)
    url, pid = _published_workbench_url(state)
    assert url == "http://127.0.0.1:8611/"
    assert pid == 4242


def test_other_pid_rejected(tmp_path):
    """runtime.json 属于别的进程（端口占用者）时不得采用。"""
    from scam.setup_wizard import _published_workbench_url
    _write_runtime(tmp_path, 9999, 8600)
    state = _state(tmp_path, runtime_root=tmp_path, expected_pid=4242)
    assert _published_workbench_url(state) == (None, None)


def test_missing_runtime_returns_none(tmp_path):
    """工作台未启动（无 runtime.json）时返回 None。"""
    from scam.setup_wizard import _published_workbench_url
    state = _state(tmp_path, runtime_root=tmp_path, expected_pid=4242)
    assert _published_workbench_url(state) == (None, None)


def test_watcher_uses_published_url_over_guess(tmp_path):
    """保存后端口被占、工作台顺延：浏览器最终打开实际监听端口。"""
    from scam import setup_wizard

    occupier = _listen(8600)                # 占用方，且 ready=true
    actual = _listen(8611)                  # 本次工作台实际绑定
    state = _state(tmp_path, runtime_root=tmp_path, expected_pid=4242)
    try:
        watcher = threading.Thread(
            target=setup_wizard._handoff_watcher, args=(state,), daemon=True)
        watcher.start()
        time.sleep(0.6)                      # 保存后工作台才绑定并发布
        _write_runtime(tmp_path, 4242, 8611)
        watcher.join(timeout=10.0)
        assert state.handoff_ready.is_set(), "应当等到本次实例就绪"
        assert state.handoff_url == "http://127.0.0.1:8611/", \
            state.handoff_url
    finally:
        occupier.close(); actual.close()


def test_watcher_never_jumps_to_occupier_on_failure(tmp_path):
    """工作台启动失败（不发布 runtime.json）：不跳到占用方。"""
    from scam import setup_wizard

    occupier = _listen(8600)                # 占用方 ready=true
    state = _state(tmp_path, runtime_root=tmp_path, expected_pid=4242)
    try:
        watcher = threading.Thread(
            target=setup_wizard._handoff_watcher, args=(state,), daemon=True)
        watcher.start()
        watcher.join(timeout=10.0)
        assert not state.handoff_ready.is_set(), "工作台未启动，不得置就绪"
        assert state.handoff_url == "http://127.0.0.1:8600/"
    finally:
        occupier.close()