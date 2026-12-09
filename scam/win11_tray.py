"""win11_tray.py —— Win11 系统托盘图标与菜单（打开工作台 / 重启分析服务 / 退出）。"""

from __future__ import annotations

import os
import sys
import threading
import webbrowser


def should_enable_tray(*, has_server: bool, seconds=None) -> bool:
    """判断当前运行环境是否应该拉起 Win11 系统托盘图标。"""
    if sys.platform != "win32":
        return False
    if not has_server or seconds is not None:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if os.environ.get("SCAM_NO_TRAY") == "1":
        return False
    return True


def make_tray_image(size: int = 64):
    """生成清晰的 RGBA 托盘图标（无需外部 .ico 文件依赖）。"""
    from PIL import Image, ImageDraw

    side = max(16, int(size))
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, side // 16)
    draw.ellipse(
        (pad, pad, side - pad - 1, side - pad - 1),
        fill=(37, 99, 235, 255),
    )
    ring = max(6, side // 4)
    draw.ellipse(
        (ring, ring, side - ring - 1, side - ring - 1),
        outline=(255, 255, 255, 240),
        width=max(2, side // 14),
    )
    dot = max(10, int(round(side * 0.39)))
    draw.ellipse(
        (dot, dot, side - dot - 1, side - dot - 1),
        fill=(125, 211, 252, 255),
    )
    return img


class Win11Tray:
    """Win11 任务栏托盘图标：支持打开工作台、重启分析服务、安全退出。"""

    def __init__(self, url: str, *, on_restart=None, on_quit=None,
                 title: str = "语义摄像头", pystray_mod=None,
                 open_browser=None):
        self.url = str(url)
        self.on_restart = on_restart
        self.on_quit = on_quit
        self.title = str(title or "语义摄像头")
        self._pystray = pystray_mod
        self._open_browser = open_browser or webbrowser.open
        self._icon = None
        self._thread = None
        self._stopped = threading.Event()
        self._lock = threading.Lock()

    def _pystray_module(self):
        if self._pystray is not None:
            return self._pystray
        import pystray
        return pystray

    def _handle_open(self, _icon=None, _item=None):
        try:
            self._open_browser(self.url)
        except Exception:  # noqa: BLE001
            pass

    def _run_restart(self):
        if callable(self.on_restart):
            try:
                self.on_restart()
            except Exception as exc:  # noqa: BLE001
                print("[tray] 重启分析服务失败：" + type(exc).__name__)

    def _handle_restart(self, _icon=None, _item=None):
        threading.Thread(
            target=self._run_restart, name="win11-tray-restart", daemon=True
        ).start()

    def _handle_quit(self, _icon=None, _item=None):
        if callable(self.on_quit):
            try:
                self.on_quit()
            except Exception:  # noqa: BLE001
                pass
        self.stop()

    def start(self) -> bool:
        """在后台线程拉起托盘图标；失败时不阻断主服务运行。"""
        with self._lock:
            if self._icon is not None:
                return True
            try:
                pystray = self._pystray_module()
                image = make_tray_image(64)
                menu = pystray.Menu(
                    pystray.MenuItem("打开工作台", self._handle_open, default=True),
                    pystray.MenuItem("重启分析服务", self._handle_restart),
                    pystray.MenuItem("退出", self._handle_quit),
                )
                icon = pystray.Icon(
                    "semantic-camera", icon=image, title=self.title, menu=menu
                )
            except Exception as exc:  # noqa: BLE001
                print("[tray] 托盘初始化跳过：" + type(exc).__name__)
                return False
            self._icon = icon
            self._stopped.clear()

            def _run():
                try:
                    icon.run()
                except Exception as exc:  # noqa: BLE001
                    print("[tray] 托盘运行异常：" + type(exc).__name__)

            self._thread = threading.Thread(
                target=_run, name="win11-tray", daemon=True
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        """安全关闭并移除托盘图标（可重复调用）。"""
        if self._stopped.is_set():
            return
        self._stopped.set()
        with self._lock:
            icon = self._icon
            self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass
