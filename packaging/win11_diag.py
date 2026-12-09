"""--diag：发行包运行时环境诊断（只读+临时写入探测，不写用户数据）。"""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
from ctypes import wintypes


def _integrity_level():
    try:
        advapi32 = ctypes.windll.advapi32
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetCurrentProcess()
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
            return "open_token_failed:%d" % ctypes.GetLastError()
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 25, buf, size,
                                            ctypes.byref(size)):
            return "get_token_failed:%d" % ctypes.GetLastError()
        return "0x%X" % ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
    except Exception as exc:  # noqa: BLE001
        return "error:" + type(exc).__name__


def _probe(label, directory):
    try:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, ".diag-write-probe")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.unlink(path)
        return {"target": label, "dir": directory, "write": True}
    except Exception as exc:  # noqa: BLE001
        return {"target": label, "dir": directory, "write": False,
                "error": type(exc).__name__,
                "winerror": getattr(exc, "winerror", None)}


def run_diag(argv):
    import json

    home = os.path.expanduser("~")
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    # tempfile.gettempdir() 在没有可用临时目录时**直接抛异常**，
    # 而诊断工具的目的是"报出问题"，不是"因为问题而崩溃"。
    # 这里包一层：拿不到就如实记下，继续输出其余诊断。
    temp_error = None
    try:
        temp = tempfile.gettempdir()
    except Exception as exc:  # noqa: BLE001
        temp = ""
        temp_error = type(exc).__name__ + ": " + str(exc)[:200]
    payload = {
        "schema": "scam.diag/v1",
        "executable": sys.executable,
        "meipass": getattr(sys, "_MEIPASS", None),
        "cwd": os.getcwd(),
        "user": os.environ.get("USERNAME"),
        "integrity": _integrity_level(),
        "env_localappdata": os.environ.get("LOCALAPPDATA"),
        "temp_error": temp_error,
        "probes": [
            _probe("exe_dir", exe_dir),
            _probe("temp", temp),
            _probe("home", home),
            _probe("home_subdir", os.path.join(home, "semantic-camera-diag")),
        ],
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0
