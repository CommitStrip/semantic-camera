"""win11_autostart.py —— Win11 当前用户登录自启开关（HKCU Run 注册表）。

不要求管理员权限，不触碰安装器脚本；提供 registry 注入以便单测隔离。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "SemanticCamera"
USER_ENTRY_EXE = "语义摄像头.exe"
MACOS_LAUNCH_AGENT_LABEL = "com.semantic-camera.agent"
MACOS_APP_EXECUTABLE = "SemanticCamera"


def is_supported() -> bool:
    return sys.platform in ("win32", "darwin")


def launch_command() -> str:
    """构造当前运行形态的自启命令行。"""
    if sys.platform == "darwin":
        app_path = os.environ.get("SEMANTIC_CAMERA_APP_PATH", "").strip()
        if app_path and Path(app_path).is_file():
            return f'"{app_path}"'
        if getattr(sys, "frozen", False):
            # SemanticCamera.app/Contents/Resources/backend/semantic-camera-backend
            # -> SemanticCamera.app/Contents/MacOS/SemanticCamera
            for parent in Path(sys.executable).resolve().parents:
                if parent.name == "Contents":
                    app_exec = parent / "MacOS" / MACOS_APP_EXECUTABLE
                    if app_exec.is_file():
                        return f'"{app_exec}"'
                    break
            return f'"{sys.executable}"'
    if getattr(sys, "frozen", False):
        install_dir = os.environ.get("SEMANTIC_CAMERA_INSTALL_DIR", "").strip()
        if install_dir:
            candidate = Path(install_dir) / USER_ENTRY_EXE
            if candidate.is_file():
                return f'"{candidate}"'
        sibling = Path(sys.executable).resolve().parent.parent / USER_ENTRY_EXE
        if sibling.is_file():
            return f'"{sibling}"'
        return f'"{sys.executable}"'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(candidate):
            exe = candidate
    module = "scam.macos" if sys.platform == "darwin" else "scam.win11"
    return f'"{exe}" -m {module}'


class _MacLaunchAgentBackend:
    """macOS 当前用户登录自启（~/Library/LaunchAgents/*.plist）。"""

    def __init__(self, agents_dir: Path | None = None,
                 label: str = MACOS_LAUNCH_AGENT_LABEL):
        self._dir = Path(agents_dir) if agents_dir is not None else (
            Path.home() / "Library" / "LaunchAgents"
        )
        self._label = label

    @property
    def plist_path(self) -> Path:
        return self._dir / f"{self._label}.plist"

    def get_value(self, _name: str):
        import plistlib
        import shlex
        path = self.plist_path
        if not path.is_file():
            return None
        try:
            with path.open("rb") as fh:
                data = plistlib.load(fh)
            args = data.get("ProgramArguments")
            if isinstance(args, list) and args:
                return shlex.join(str(a) for a in args)
        except (OSError, ValueError):
            return None
        return None

    def set_value(self, _name: str, value: str) -> None:
        import plistlib
        import shlex
        args = shlex.split(str(value))
        if not args:
            raise ValueError("empty launch command")
        self._dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "Label": self._label,
            "ProgramArguments": args,
            "RunAtLoad": True,
            "KeepAlive": False,
        }
        from .platform import write_bytes_atomic
        write_bytes_atomic(self.plist_path, plistlib.dumps(payload))

    def delete_value(self, _name: str) -> None:
        try:
            self.plist_path.unlink()
        except FileNotFoundError:
            pass


class _WinRegistryBackend:
    def get_value(self, name: str):
        import winreg
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ
            ) as key:
                value, _kind = winreg.QueryValueEx(key, name)
                return value
        except FileNotFoundError:
            return None

    def set_value(self, name: str, value: str) -> None:
        import winreg
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))

    def delete_value(self, name: str) -> None:
        import winreg
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass


def _backend(registry=None):
    if registry is not None:
        return registry
    if not is_supported():
        return None
    if sys.platform == "darwin":
        return _MacLaunchAgentBackend()
    return _WinRegistryBackend()


def is_enabled(*, registry=None) -> bool:
    backend = _backend(registry)
    if backend is None:
        return False
    try:
        value = backend.get_value(VALUE_NAME)
        return isinstance(value, str) and bool(value.strip())
    except OSError:
        return False


def set_enabled(enabled: bool, *, command: str | None = None, registry=None) -> dict:
    backend = _backend(registry)
    if backend is None:
        return {"ok": False, "reason": "unsupported", "enabled": False}
    try:
        if enabled:
            cmd = str(command or launch_command()).strip()
            backend.set_value(VALUE_NAME, cmd)
            return {"ok": True, "enabled": True}
        backend.delete_value(VALUE_NAME)
        return {"ok": True, "enabled": False}
    except OSError as exc:
        return {"ok": False, "reason": type(exc).__name__,
                "enabled": is_enabled(registry=registry)}
