"""win11_toast.py —— Win11 原生系统通知（零第三方依赖，WinRT Toast）。"""

from __future__ import annotations

import base64
import shutil
import subprocess
import sys
import threading
from xml.sax.saxutils import escape as _xml_escape


def is_supported() -> bool:
    return sys.platform == "win32"


def _clean_text(text: str, *, limit: int) -> str:
    raw = " ".join(str(text or "").split())[:limit]
    return _xml_escape(raw, {'"': "&quot;", "'": "&apos;"})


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
               runner=None) -> dict:
    """非阻塞发送一条 Windows 11 原生系统通知。"""
    if runner is None and not is_supported():
        return {"ok": False, "reason": "unsupported"}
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
