"""win11_toast.py —— Win11 原生系统通知（零第三方依赖，WinRT Toast）。"""

from __future__ import annotations

import base64
import shutil
import subprocess
import sys
import threading
from xml.sax.saxutils import escape as _xml_escape


def is_supported() -> bool:
    return sys.platform in ("win32", "darwin")


def _clean_plain(text: str, *, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _clean_text(text: str, *, limit: int) -> str:
    raw = _clean_plain(text, limit=limit)
    return _xml_escape(raw, {'"': "&quot;", "'": "&apos;"})


def build_macos_toast_cmd(title: str, message: str) -> list[str]:
    """构造 macOS 原生通知命令（通过 argv 传参，避免 AppleScript 注入）。"""
    safe_title = _clean_plain(title, limit=80) or "语义摄像头"
    safe_body = _clean_plain(message, limit=220)
    exe = shutil.which("osascript") or "/usr/bin/osascript"
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    return [exe, "-e", script, "--", safe_title, safe_body]


def build_toast_script(title: str, message: str,
                       *, app_id: str = "SemanticCamera") -> str:
    safe_title = _clean_text(title, limit=80)
    safe_body = _clean_text(message, limit=220)
    safe_app = _clean_text(app_id, limit=64) or "SemanticCamera"
    return "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null",
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null",
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument",
        (f"$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\">"
         f"<text>{safe_title}</text><text>{safe_body}</text>"
         f"</binding></visual></toast>')"),
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)",
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{safe_app}').Show($toast)",
    ])


def _default_runner(cmd: list[str]) -> None:
    kwargs = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    subprocess.Popen(cmd, **kwargs)  # noqa: S603


def send_toast(title: str, message: str, *, app_id: str = "SemanticCamera",
               runner=None, platform: str | None = None) -> dict:
    """非阻塞发送一条系统原生通知（Windows 11 WinRT Toast / macOS osascript）。"""
    if runner is None and not is_supported():
        return {"ok": False, "reason": "unsupported"}
    target_platform = platform or (sys.platform if runner is None else "win32")
    if target_platform == "darwin":
        cmd = build_macos_toast_cmd(title, message)
    else:
        exe = shutil.which("powershell") or "powershell.exe"
        script = build_toast_script(title, message, app_id=app_id)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        cmd = [
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle", "Hidden",
            "-EncodedCommand", encoded,
        ]
    run = runner or _default_runner
    if runner is not None:
        try:
            run(cmd)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": type(exc).__name__}

    def _fire():
        try:
            run(cmd)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_fire, name="win11-toast", daemon=True).start()
    return {"ok": True}
