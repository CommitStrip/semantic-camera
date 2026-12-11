"""Linux 图形会话产品壳：python -m scam.linux_shell。

在存在本机图形会话（DISPLAY 或 WAYLAND_DISPLAY）时，按分层后端链打开工作台
窗口并提供可选系统托盘；无图形会话时不导入任何图形库、不阻断无头值守。

分层后端链（按序探测，首个可用胜出）：
1. pywebview（系统标题栏窗口承载工作台）
2. GTK 3.0 + WebKit2（Gtk.Window 系统标题栏 + WebKit2.WebView）
3. PySide6 / PyQt5 QtWebEngine（系统标题栏 + QWebEngineView；托盘优先
   QSystemTrayIcon 系统托盘协议）
4. chrome / chromium app 模式（诚实标注：浏览器自绘标题栏，非 WM 系统标题栏）
5. tkinter 入口面后备（诚实标注：系统标题栏入口面，不承载工作台网页）
6. 全部不可用：向 stderr 打印诚实原因，以退出码 3 退出。

关闭合同：
- 关闭窗口（任何后端）：壳进程退出 0，值守服务继续后台运行，可重新唤回；
- 「退出值守」（或 --quit）：读取 <root>/storage/runtime.json 的 pid 发送
  SIGTERM，等待不超过 10 秒并报告结果。
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit


DEFAULT_TITLE = "语义摄像头"
DEFAULT_URL = "http://127.0.0.1:8600"
EXIT_NO_BACKEND = 3
QUIT_TIMEOUT_S = 10.0

TRAY_MENU_ITEMS = ("显示窗口", "退出值守")
CLOSE_CONTRACT_MESSAGE = (
    "窗口已关闭，值守继续；重新运行 python -m scam.linux_shell 可唤回窗口"
)


def has_graphical_session(env=None):
    """检测当前环境是否存在图形会话（DISPLAY 或 WAYLAND_DISPLAY 非空）。"""
    source = os.environ if env is None else env
    return bool(
        (source.get("DISPLAY") or "").strip()
        or (source.get("WAYLAND_DISPLAY") or "").strip()
    )


def runtime_json_path(root=None):
    """返回实例根目录下的 runtime.json 绝对路径。"""
    base = Path(os.getcwd() if root is None else root).resolve()
    return base / "storage" / "runtime.json"


def read_runtime_info(root=None):
    """读取 <root>/storage/runtime.json，返回 (info_dict, None) 或 (None, 原因)。"""
    path = runtime_json_path(root)
    if not path.is_file():
        return None, f"未找到运行状态文件：{path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"无法读取运行状态文件（{type(exc).__name__}）：{path}"
    if not isinstance(data, dict):
        return None, f"运行状态文件格式无效：{path}"
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None, f"运行状态文件缺少有效 pid：{path}"
    raw_shell_pid = data.get("shell_pid")
    shell_pid = (
        raw_shell_pid
        if isinstance(raw_shell_pid, int)
        and not isinstance(raw_shell_pid, bool)
        and raw_shell_pid > 0
        else None
    )
    return {
        "pid": pid,
        "host": data.get("host"),
        "port": data.get("port"),
        "shell_pid": shell_pid,
        "path": str(path),
    }, None


def read_runtime_pid(root=None):
    """读取 <root>/storage/runtime.json 的 pid，返回 (pid, None) 或 (None, 原因)。"""
    info, err = read_runtime_info(root)
    if info is None:
        return None, err
    return info["pid"], None


def register_shell_pid(root=None, shell_pid=None):
    """把壳 pid 合并写入 <root>/storage/runtime.json（临时文件+原子替换）。

    服务尚未落 runtime.json 时跳过（壳可能先于服务启动），返回 False。
    """
    if not isinstance(shell_pid, int) or isinstance(shell_pid, bool) \
            or shell_pid <= 0:
        return False
    path = runtime_json_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
    except (OSError, ValueError):
        return False
    data["shell_pid"] = shell_pid
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False
    return True


def handle_shell_close_event(event, *, hide_on_close, hide_fn):
    """Qt 档关窗合同：托盘在时关窗=隐藏（值守继续），否则正常关闭退出。"""
    if hide_on_close:
        event.ignore()
        hide_fn()
    else:
        event.accept()


def wait_shell_exit(
    root=None,
    *,
    timeout_s=10.0,
    poll_interval_s=0.25,
    is_alive_fn=None,
    sleep_fn=None,
):
    """等待 runtime.json 中 shell_pid 对应的壳进程退出（≤timeout_s）。

    返回 dict：action ∈ shell_exited / timeout / no_shell_pid / missing。
    runtime.json 无 shell_pid（旧壳）时 action=no_shell_pid，壳状态未知
    （如实，不假装已退出）。
    """
    if is_alive_fn is None:
        def is_alive_fn(pid):
            return is_process_alive(pid)
    if sleep_fn is None:
        sleep_fn = time.sleep
    info, err = read_runtime_info(root)
    if info is None:
        return {"ok": False, "action": "missing", "shell_pid": None,
                "message": err}
    shell_pid = info.get("shell_pid")
    if not isinstance(shell_pid, int) or isinstance(shell_pid, bool) \
            or shell_pid <= 0:
        return {"ok": False, "action": "no_shell_pid", "shell_pid": None,
                "message": "runtime.json 无 shell_pid（旧壳），壳状态未知"}
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while is_alive_fn(shell_pid):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"ok": False, "action": "timeout", "shell_pid": shell_pid,
                    "message": f"壳进程（PID {shell_pid}）在 {timeout_s:g}s "
                               "内未随服务退出"}
        sleep_fn(float(poll_interval_s))
    return {"ok": True, "action": "shell_exited", "shell_pid": shell_pid,
            "message": f"壳进程（PID {shell_pid}）已随服务退出"}


def resolve_url(url=None, root=None):
    """解析目标工作台 URL：显式参数优先，否则尝试从 runtime.json 读取。"""
    if url:
        return str(url)
    info, _err = read_runtime_info(root)
    if info:
        host = info.get("host")
        port = info.get("port")
        try:
            port_int = int(port)
            if host and 0 < port_int < 65536:
                return f"http://{host}:{port_int}"
        except (TypeError, ValueError):
            pass
    return DEFAULT_URL


def _is_linux_zombie(pid):
    """在 Linux 上检查进程是否已进入僵尸态（Z）；僵尸进程视为已终止。"""
    try:
        status_text = Path(f"/proc/{pid}/status").read_text(
            encoding="utf-8", errors="ignore"
        )
    except OSError:
        return False
    for line in status_text.splitlines():
        if line.startswith("State:"):
            parts = line.split(":", 1)[1].strip()
            return parts.startswith("Z")
    return False


def is_process_alive(pid, *, kill_fn=os.kill):
    """检查指定 PID 进程是否仍在运行。"""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        kill_fn(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if kill_fn is os.kill and _is_linux_zombie(pid):
        return False
    return True


def decide_sigterm_action(pid, *, current_pid=None, alive=None):
    """纯函数：根据 PID 与存活状态决定 SIGTERM 动作，返回 (action, 原因)。"""
    if pid is None:
        return "missing", "未获取到有效的服务进程 PID"
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "invalid", f"无效的服务进程 PID：{pid!r}"
    if current_pid is not None and pid == current_pid:
        return "refuse_self", f"拒绝向当前壳进程自身（PID {pid}）发送 SIGTERM"
    if alive is False:
        return "already_exited", f"服务进程（PID {pid}）已不在运行"
    return "send_sigterm", f"向服务进程（PID {pid}）发送 SIGTERM"


def quit_service(
    root=None,
    *,
    timeout_s=QUIT_TIMEOUT_S,
    poll_interval_s=0.1,
    kill_fn=os.kill,
    sleep_fn=time.sleep,
    clock=time.monotonic,
    current_pid=None,
):
    """读取 runtime.json 的 pid，发 SIGTERM 并等待 ≤timeout_s，返回结果字典。"""
    pid, err = read_runtime_pid(root)
    if pid is None:
        return {"ok": False, "action": "missing", "pid": None, "message": err}

    self_pid = os.getpid() if current_pid is None else current_pid
    alive = is_process_alive(pid, kill_fn=kill_fn)
    action, reason = decide_sigterm_action(
        pid, current_pid=self_pid, alive=alive
    )
    if action == "already_exited":
        return {"ok": True, "action": action, "pid": pid, "message": reason}
    if action != "send_sigterm":
        return {"ok": False, "action": action, "pid": pid, "message": reason}

    try:
        kill_fn(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {
            "ok": True,
            "action": "already_exited",
            "pid": pid,
            "message": f"服务进程（PID {pid}）已退出",
        }
    except PermissionError:
        return {
            "ok": False,
            "action": "permission_denied",
            "pid": pid,
            "message": f"无权限向服务进程（PID {pid}）发送 SIGTERM",
        }
    except OSError as exc:
        return {
            "ok": False,
            "action": "error",
            "pid": pid,
            "message": f"向服务进程（PID {pid}）发送 SIGTERM 失败：{exc}",
        }

    wait_limit = max(0.0, float(timeout_s))
    deadline = clock() + wait_limit
    while True:
        if not is_process_alive(pid, kill_fn=kill_fn):
            return {
                "ok": True,
                "action": "stopped",
                "pid": pid,
                "message": f"已向值守进程（PID {pid}）发送 SIGTERM，进程已退出",
            }
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep_fn(min(float(poll_interval_s), remaining))

    return {
        "ok": False,
        "action": "timeout",
        "pid": pid,
        "message": (
            f"已向值守进程（PID {pid}）发送 SIGTERM，"
            f"但等待 {wait_limit:g}s 后进程仍未退出"
        ),
    }


def tray_tooltip(url):
    """生成托盘 tooltip：语义摄像头 · 值守中 <host:port>。"""
    netloc = urlsplit(str(url)).netloc or str(url)
    return f"语义摄像头 · 值守中 {netloc}"


def tray_unavailable_message(url, root):
    """托盘不可用时的诚实提示文案。"""
    return (
        "托盘不可用（缺 AppIndicator），窗口关闭后可用 "
        f"`python -m scam.linux_shell --url {url} --root {root}` 重新唤回"
    )


def unavailable_message(url):
    """全部图形后端不可用时的诚实提示（url 参数保留给调用方诊断用）。"""
    return (
        "未找到可用的图形工具链（pywebview / GTK+WebKit / QtWebEngine / "
        "chrome app / tk）。产品桌面无法启动，请检查显示环境后重试。"
    )


class AppIndicatorTray:
    """基于 gi.repository.AppIndicator3 的系统托盘（固定两项菜单）。"""

    menu_items = TRAY_MENU_ITEMS

    def __init__(self, gtk_module, indicator_module, glib_module=None):
        self._gtk = gtk_module
        self._indicator_mod = indicator_module
        self._glib = glib_module
        self._indicator = None
        self._menu = None
        self._thread = None

    def attach(self, url, *, on_show, on_quit):
        """在当前 GTK 上下文构建托盘图标与两项菜单。"""
        tooltip = tray_tooltip(url)
        indicator = self._indicator_mod.Indicator.new(
            "semantic-camera-linux-shell",
            "camera-web",
            self._indicator_mod.IndicatorCategory.APPLICATION_STATUS,
        )
        indicator.set_status(self._indicator_mod.IndicatorStatus.ACTIVE)
        if hasattr(indicator, "set_title"):
            indicator.set_title(tooltip)
        if hasattr(indicator, "set_icon_full"):
            indicator.set_icon_full("camera-web", tooltip)

        menu = self._gtk.Menu()
        item_show = self._gtk.MenuItem(label=TRAY_MENU_ITEMS[0])
        item_show.connect("activate", lambda *_: on_show())
        menu.append(item_show)

        item_quit = self._gtk.MenuItem(label=TRAY_MENU_ITEMS[1])
        item_quit.connect("activate", lambda *_: on_quit())
        menu.append(item_quit)

        menu.show_all()
        indicator.set_menu(menu)
        self._indicator = indicator
        self._menu = menu
        return indicator

    def start_background(self, url, *, on_show, on_quit):
        """供非 GTK 窗口后端在独立线程运行托盘事件循环。"""
        def _run():
            self.attach(url, on_show=on_show, on_quit=on_quit)
            self._gtk.main()

        self._thread = threading.Thread(
            target=_run, name="linux-shell-tray", daemon=True
        )
        self._thread.start()

    def stop(self):
        """停止后台托盘事件循环（若有）。"""
        if self._thread is not None and self._thread.is_alive():
            if self._glib is not None and hasattr(self._glib, "idle_add"):
                self._glib.idle_add(self._gtk.main_quit)
            else:
                self._gtk.main_quit()


def probe_tray(*, env=None):
    """探测 AppIndicator3 托盘能力；不可用时返回 (None, 原因)，不假装存在。"""
    if not has_graphical_session(env):
        return None, "无图形会话"
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("AppIndicator3", "0.1")
        from gi.repository import AppIndicator3, GLib, Gtk
    except Exception as exc:  # noqa: BLE001
        return None, f"缺 AppIndicator（{type(exc).__name__}）"
    return AppIndicatorTray(Gtk, AppIndicator3, GLib), None


class QtSystemTray:
    """基于 QSystemTrayIcon 的系统托盘（固定两项菜单）。

    与所选 Qt 后端同一 GUI 栈，走系统托盘协议（XEmbed / StatusNotifier），
    由托盘宿主真实嵌入显示，不是自绘假图标。
    """

    menu_items = TRAY_MENU_ITEMS

    def __init__(self, qt_widgets, qt_gui=None):
        self._qt_widgets = qt_widgets
        self._qt_gui = qt_gui
        self._icon = None

    def _build_icon(self):
        qt_gui = self._qt_gui
        if qt_gui is not None and hasattr(qt_gui, "QIcon"):
            themed = qt_gui.QIcon.fromTheme("camera-web")
            if themed is not None and not themed.isNull():
                return themed
            pixmap = qt_gui.QPixmap(24, 24)
            pixmap.fill(qt_gui.QColor(36, 90, 141))
            return qt_gui.QIcon(pixmap)
        return self._qt_widgets.QApplication.instance().windowIcon()

    def _trigger_reason(self):
        cls = self._qt_widgets.QSystemTrayIcon
        trigger = getattr(cls, "Trigger", None)
        if trigger is None:
            trigger = getattr(
                getattr(cls, "ActivationReason", None), "Trigger", None
            )
        return trigger

    def attach(self, url, *, on_show, on_quit):
        """构建托盘图标与两项菜单（显示窗口 / 退出值守）并显示。"""
        tray_icon_cls = self._qt_widgets.QSystemTrayIcon
        icon = tray_icon_cls()
        icon.setToolTip(tray_tooltip(url))
        icon.setIcon(self._build_icon())

        menu = self._qt_widgets.QMenu()
        action_show = menu.addAction(TRAY_MENU_ITEMS[0])
        action_show.triggered.connect(lambda *_: on_show())
        action_quit = menu.addAction(TRAY_MENU_ITEMS[1])
        action_quit.triggered.connect(lambda *_: on_quit())
        icon.setContextMenu(menu)

        trigger = self._trigger_reason()
        if trigger is not None:
            icon.activated.connect(
                lambda reason: on_show() if reason == trigger else None
            )
        icon.show()
        self._icon = icon
        return icon

    def stop(self):
        """隐藏托盘图标（随 Qt 事件循环退出一并回收）。"""
        if self._icon is not None:
            self._icon.hide()
            self._icon = None


def probe_qt_system_tray(*, binding="PySide6", qt_widgets=None, qt_gui=None):
    """探测 Qt 系统托盘；须在 QApplication 存在后调用。

    托盘宿主缺失（如无 _NET_SYSTEM_TRAY_S0）时返回 (None, 诚实原因)，
    由调用方打印并跳过，与既有 AppIndicator 缺失分支同级，不假装存在。
    """
    if qt_widgets is None:
        try:
            qt_widgets = importlib.import_module(f"{binding}.QtWidgets")
        except Exception as exc:  # noqa: BLE001
            return None, f"Qt 系统托盘不可用（{type(exc).__name__}）"
    if qt_widgets.QApplication.instance() is None:
        return None, "Qt 应用尚未创建，系统托盘探测已诚实跳过"
    if not qt_widgets.QSystemTrayIcon.isSystemTrayAvailable():
        return None, (
            "系统托盘不可用（当前图形会话无系统托盘宿主），"
            "托盘已诚实跳过；窗口关闭后可用 "
            "`python -m scam.linux_shell` 重新唤回"
        )
    if qt_gui is None:
        try:
            qt_gui = importlib.import_module(f"{binding}.QtGui")
        except Exception:  # noqa: BLE001
            qt_gui = None
    return QtSystemTray(qt_widgets, qt_gui), None


class PyWebViewBackend:
    """a. pywebview 窗口后端。"""

    name = "pywebview"
    embeds_workbench = True
    native_titlebar = True
    honest_note = None

    def __init__(self, webview_module):
        self._webview = webview_module

    def run(self, url, title, root, *, tray=None, on_quit=None):
        window = self._webview.create_window(
            title, url, width=1280, height=800
        )
        if tray is not None:
            def _show():
                if hasattr(window, "restore"):
                    window.restore()
                if hasattr(window, "show"):
                    window.show()

            def _quit():
                if on_quit is not None:
                    on_quit()
                if hasattr(window, "destroy"):
                    window.destroy()

            tray.start_background(url, on_show=_show, on_quit=_quit)
        try:
            self._webview.start()
        finally:
            if tray is not None:
                tray.stop()
        return 0


class GtkWebKitBackend:
    """b. GTK 3.0 + WebKit2 窗口后端（WM 系统标题栏 + WebKit2.WebView）。"""

    name = "gtk_webkit"
    embeds_workbench = True
    native_titlebar = True
    honest_note = None

    def __init__(self, gtk_module, webkit2_module):
        self._gtk = gtk_module
        self._webkit2 = webkit2_module

    def run(self, url, title, root, *, tray=None, on_quit=None):
        win = self._gtk.Window(title=title)
        win.set_default_size(1280, 800)
        view = self._webkit2.WebView()
        view.load_uri(url)
        win.add(view)
        win.connect("destroy", lambda *_: self._gtk.main_quit())

        if tray is not None:
            def _show():
                win.show_all()
                win.present()

            def _quit():
                if on_quit is not None:
                    on_quit()
                win.destroy()

            tray.attach(url, on_show=_show, on_quit=_quit)

        win.show_all()
        self._gtk.main()
        return 0


class QtWebEngineBackend:
    """c. PySide6 / PyQt5 QtWebEngine 窗口后端。

    托盘：优先 QSystemTrayIcon（与后端同栈、系统托盘协议）；Qt 系统
    托盘不可用时回退到调用方传入的 AppIndicator 托盘（既有路径），
    两者皆缺失则打印诚实原因并跳过托盘。
    """

    name = "qt_webengine"
    embeds_workbench = True
    native_titlebar = True
    honest_note = None

    def __init__(self, binding, qt_core, qt_widgets, qt_webengine, qt_gui=None):
        self.binding = binding
        self._qt_core = qt_core
        self._qt_widgets = qt_widgets
        self._qt_webengine = qt_webengine
        self._qt_gui = qt_gui

    def run(self, url, title, root, *, tray=None, on_quit=None):
        app = (
            self._qt_widgets.QApplication.instance()
            or self._qt_widgets.QApplication([title])
        )
        qt_tray_used = False
        if not isinstance(tray, QtSystemTray):
            qt_tray, qt_tray_reason = probe_qt_system_tray(
                binding=self.binding,
                qt_widgets=self._qt_widgets,
                qt_gui=self._qt_gui,
            )
            if qt_tray is not None:
                print(
                    "[Linux 壳] 系统托盘可用（QSystemTrayIcon），"
                    "两项菜单已挂载",
                    flush=True,
                )
                tray = qt_tray
                qt_tray_used = True
            else:
                print(f"[Linux 壳] {qt_tray_reason}", flush=True)
        # 托盘可用时：关闭窗口=隐藏窗口（值守继续），托盘「显示窗口」
        # 唤回，「退出值守」才真正停止值守并退出壳。无托盘时保持既有
        # 合同（关窗=壳退出，值守继续，重新运行唤回）。
        hide_on_close = qt_tray_used

        class _ShellWebView(self._qt_webengine.QWebEngineView):
            def closeEvent(self, event):
                if hide_on_close:
                    event.ignore()
                    self.hide()
                else:
                    super().closeEvent(event)

        view = _ShellWebView()
        view.setWindowTitle(title)
        view.resize(1280, 800)
        view.load(self._qt_core.QUrl(url))
        if hide_on_close:
            print(
                "[Linux 壳] 关闭窗口=隐藏窗口（值守继续）；"
                "托盘「显示窗口」唤回；「退出值守」停止值守并退出壳",
                flush=True,
            )
        view.show()

        # 值守哨兵：值守进程死亡 → 壳随之退出（与托盘「退出值守」
        # 同一退出口径）。QTimer 在 Qt 主线程里轮询，服务死亡 → app.quit。
        server_pid, _pid_err = read_runtime_pid(root)
        server_watch_timer = None
        if isinstance(server_pid, int) and server_pid > 0 \
                and server_pid != os.getpid():
            qt_timer = self._qt_core.QTimer()
            qt_timer.setInterval(1000)

            def _check_server_alive():
                if not is_process_alive(server_pid):
                    qt_timer.stop()
                    print("[Linux 壳] 值守进程已退出，壳随之退出", flush=True)
                    app.quit()

            qt_timer.timeout.connect(_check_server_alive)
            qt_timer.start()
            server_watch_timer = qt_timer  # 防 GC

        if tray is not None:
            def _quit():
                if on_quit is not None:
                    on_quit()
                app.quit()

            if qt_tray_used:
                def _show():
                    view.showNormal()
                    view.raise_()
                    view.activateWindow()

                tray.attach(url, on_show=_show, on_quit=_quit)
            else:
                def _show():
                    view.showNormal()
                    view.activateWindow()

                tray.start_background(url, on_show=_show, on_quit=_quit)

        try:
            exec_fn = getattr(app, "exec", None) or getattr(app, "exec_")
            exec_fn()
        finally:
            if tray is not None:
                tray.stop()
        return 0


class ChromeAppBackend:
    """d. chrome / chromium app 模式后端（浏览器自绘标题栏，非 WM 系统标题栏）。"""

    name = "chrome_app"
    embeds_workbench = True
    native_titlebar = False
    honest_note = (
        "诚实说明：chrome/chromium app 模式标题栏由浏览器自绘，"
        "不是 WM 系统标题栏。"
    )

    def __init__(self, binary, *, popen=None):
        self.binary = binary
        self._popen = subprocess.Popen if popen is None else popen

    def build_command(self, url):
        return [
            self.binary,
            f"--app={url}",
            "--window-size=1280,800",
            "--no-first-run",
            "--no-default-browser-check",
        ]

    def run(self, url, title, root, *, tray=None, on_quit=None):
        print(f"[Linux 壳] {self.honest_note}", flush=True)
        cmd = self.build_command(url)
        try:
            proc = self._popen(cmd)
        except OSError as exc:
            print(
                f"[Linux 壳] 启动浏览器应用模式失败（{type(exc).__name__}：{exc}）。",
                file=sys.stderr,
                flush=True,
            )
            return EXIT_NO_BACKEND

        if tray is not None:
            def _show():
                try:
                    self._popen(cmd)
                except OSError:
                    pass

            def _quit():
                if on_quit is not None:
                    on_quit()
                if proc.poll() is None:
                    proc.terminate()

            tray.start_background(url, on_show=_show, on_quit=_quit)

        try:
            proc.wait()
        finally:
            if tray is not None:
                tray.stop()
        return 0


class TkEntryBackend:
    """e. Tk 后备窗口（系统标题栏）：仅作入口面，不承载工作台网页。"""

    name = "tk"
    embeds_workbench = False
    native_titlebar = True
    honest_note = (
        "诚实说明：Tk 后备窗口仅作入口面（显示工作台地址、打开浏览器与退出值守），"
        "不承载工作台页面。"
    )

    def __init__(self, tk_module, *, which=None, popen=None):
        self._tk = tk_module
        self._which = shutil.which if which is None else which
        self._popen = subprocess.Popen if popen is None else popen

    def run(self, url, title, root, *, tray=None, on_quit=None):
        print(f"[Linux 壳] {self.honest_note}", flush=True)
        tk = self._tk
        win = tk.Tk()
        win.title(title)
        win.geometry("480x240")

        tk.Label(win, text=f"{title}（入口面）", font=("Sans", 13, "bold")).pack(
            pady=(12, 4)
        )
        tk.Label(
            win,
            text="说明：当前为 Tk 后备入口面，不直接承载工作台页面。",
            wraplength=440,
        ).pack(pady=2)
        tk.Label(win, text=f"工作台地址：{url}").pack(pady=4)

        status_var = tk.StringVar(value="服务状态：检测中…")
        tk.Label(win, textvariable=status_var).pack(pady=6)

        def _refresh_status():
            pid, err = read_runtime_pid(root)
            if pid is not None and is_process_alive(pid):
                status_var.set(f"服务状态：值守中（PID {pid}）")
            elif pid is not None:
                status_var.set(f"服务状态：未运行（记录 PID {pid} 已退出）")
            else:
                status_var.set(f"服务状态：未检测到运行中的值守进程（{err}）")
            win.after(2000, _refresh_status)

        def _open_workbench():
            opener = self._which("xdg-open")
            if not opener:
                status_var.set("未找到 xdg-open，无法自动打开浏览器")
                return
            try:
                self._popen([opener, url], start_new_session=True)
            except OSError as exc:
                status_var.set(f"打开浏览器失败（{type(exc).__name__}）")

        def _do_quit():
            if on_quit is not None:
                on_quit()
            else:
                quit_service(root)
            win.destroy()

        btn_row = tk.Frame(win)
        btn_row.pack(pady=10)
        tk.Button(btn_row, text="在工作台打开", command=_open_workbench).pack(
            side="left", padx=8
        )
        tk.Button(btn_row, text="退出值守", command=_do_quit).pack(
            side="left", padx=8
        )

        if tray is not None:
            def _show():
                win.after(0, lambda: (win.deiconify(), win.lift()))

            def _tray_quit():
                win.after(0, _do_quit)

            tray.start_background(url, on_show=_show, on_quit=_tray_quit)

        _refresh_status()
        try:
            win.mainloop()
        finally:
            if tray is not None:
                tray.stop()
        return 0


def probe_pywebview():
    """探测 pywebview 后端（仅在调用时导入）。"""
    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        return None, f"pywebview 不可用（{type(exc).__name__}）"
    if not (hasattr(webview, "create_window") and hasattr(webview, "start")):
        return None, "pywebview 模块缺少 create_window/start 接口"
    return PyWebViewBackend(webview), None


def probe_gtk_webkit():
    """探测 GTK 3.0 + WebKit2 后端（仅在调用时导入）。"""
    try:
        import gi
        gi.require_version("Gtk", "3.0")
    except Exception as exc:  # noqa: BLE001
        return None, f"GTK 3.0 不可用（{type(exc).__name__}）"

    last_exc = None
    for webkit_ver in ("4.1", "4.0"):
        try:
            gi.require_version("WebKit2", webkit_ver)
            from gi.repository import Gtk, WebKit2
            return GtkWebKitBackend(Gtk, WebKit2), None
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
    return None, f"WebKit2 不可用（{type(last_exc).__name__}）"


def probe_qt_webengine():
    """探测 PySide6 / PyQt5 QtWebEngine 后端（仅在调用时导入）。"""
    errors = []
    try:
        from PySide6 import QtCore, QtWebEngineWidgets, QtWidgets
        try:
            from PySide6 import QtGui
        except Exception:  # noqa: BLE001
            QtGui = None
        return QtWebEngineBackend(
            "PySide6", QtCore, QtWidgets, QtWebEngineWidgets, qt_gui=QtGui
        ), None
    except Exception as exc:  # noqa: BLE001
        errors.append(f"PySide6:{type(exc).__name__}")

    try:
        from PyQt5 import QtCore, QtWebEngineWidgets, QtWidgets
        try:
            from PyQt5 import QtGui
        except Exception:  # noqa: BLE001
            QtGui = None
        return QtWebEngineBackend(
            "PyQt5", QtCore, QtWidgets, QtWebEngineWidgets, qt_gui=QtGui
        ), None
    except Exception as exc:  # noqa: BLE001
        errors.append(f"PyQt5:{type(exc).__name__}")

    return None, "QtWebEngine 不可用（" + "，".join(errors) + "）"


def probe_chrome_app(*, which=None, popen=None):
    """探测 chrome / chromium app 模式后端。"""
    which_fn = shutil.which if which is None else which
    binary = (
        which_fn("google-chrome")
        or which_fn("chromium")
        or which_fn("chromium-browser")
    )
    if not binary:
        return None, "未找到 google-chrome / chromium / chromium-browser"
    return ChromeAppBackend(binary, popen=popen), None


def probe_tk(*, which=None, popen=None):
    """探测 tkinter 入口面后备后端（仅在调用时导入）。"""
    try:
        import tkinter as tk
    except Exception as exc:  # noqa: BLE001
        return None, f"tkinter 不可用（{type(exc).__name__}）"
    return TkEntryBackend(tk, which=which, popen=popen), None


DEFAULT_BACKEND_PROBES = (
    ("pywebview", probe_pywebview),
    ("gtk_webkit", probe_gtk_webkit),
    ("qt_webengine", probe_qt_webengine),
    ("chrome_app", probe_chrome_app),
    ("tk", probe_tk),
)


def select_backend(probes=None, *, env=None):
    """按序探测图形后端，返回 (driver, skipped_or_failed_reasons)。

    无图形会话时直接返回 (None, [("graphical_session", ...)])，不导入任何 GUI 库。
    """
    if not has_graphical_session(env):
        return None, [
            ("graphical_session", "未检测到图形会话（DISPLAY 与 WAYLAND_DISPLAY 均未设置）")
        ]
    chain = DEFAULT_BACKEND_PROBES if probes is None else probes
    reasons = []
    for name, probe in chain:
        driver, reason = probe()
        if driver is not None:
            return driver, reasons
        reasons.append((name, reason or "不可用"))
    return None, reasons


def maybe_spawn_shell(host, port, root, *, env=None, popen=None):
    """在存在图形会话且未禁用窗口时，以独立会话非阻塞拉起产品壳进程。

    绝不阻塞、绝不抛出影响值守服务。
    """
    source_env = os.environ if env is None else env
    if source_env.get("SCAM_NO_WINDOW") == "1":
        return None
    if not has_graphical_session(source_env):
        return None
    url = f"http://{host}:{port}"
    cmd = [
        sys.executable,
        "-m",
        "scam.linux_shell",
        "--url",
        url,
        "--title",
        DEFAULT_TITLE,
        "--root",
        str(root),
    ]
    popen_fn = subprocess.Popen if popen is None else popen
    try:
        return popen_fn(cmd, start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        print(
            "[Linux] 产品窗口未能启动（%s）" % (type(exc).__name__,),
            flush=True,
        )
        return None


def _format_reasons(reasons):
    return "；".join(f"{name}={reason}" for name, reason in reasons)


def run_shell(
    *,
    url=None,
    title=DEFAULT_TITLE,
    root=None,
    probes=None,
    tray_probe=None,
    env=None,
):
    """打开（或唤回）产品窗口并按关闭合同退出。"""
    resolved_root = str(Path(os.getcwd() if root is None else root).resolve())
    resolved_url = resolve_url(url, resolved_root)
    # 统一退出口径：壳把自身 pid 写进 runtime.json（服务退出时哨兵随之
    # 退壳；CLI --quit 也能等待壳退出）。注册失败不阻塞壳启动。
    try:
        register_shell_pid(resolved_root, os.getpid())
    except Exception:  # noqa: BLE001
        pass

    driver, reasons = select_backend(probes=probes, env=env)
    if driver is None:
        print(f"[Linux 壳] {unavailable_message(resolved_url)}", file=sys.stderr, flush=True)
        if reasons:
            print(
                f"[Linux 壳] 探测详情：{_format_reasons(reasons)}",
                file=sys.stderr,
                flush=True,
            )
        return EXIT_NO_BACKEND

    if reasons:
        print(
            f"[Linux 壳] 已跳过不可用后端：{_format_reasons(reasons)}",
            flush=True,
        )
    extra = f"（{driver.binary}）" if getattr(driver, "binary", None) else ""
    print(f"[Linux 壳] 已选用后端：{driver.name}{extra}", flush=True)

    probe_tray_fn = (lambda: probe_tray(env=env)) if tray_probe is None else tray_probe
    tray, _tray_reason = probe_tray_fn()
    if tray is None:
        print(
            f"[Linux 壳] {tray_unavailable_message(resolved_url, resolved_root)}",
            flush=True,
        )

    quit_state = {"requested": False, "result": None}

    def _on_quit():
        quit_state["requested"] = True
        result = quit_service(resolved_root)
        quit_state["result"] = result
        stream = sys.stdout if result["ok"] else sys.stderr
        print(f"[Linux 壳] {result['message']}", file=stream, flush=True)

    rc = driver.run(
        resolved_url, title, resolved_root, tray=tray, on_quit=_on_quit
    )
    if rc != 0:
        return rc
    if not quit_state["requested"]:
        print(f"[Linux 壳] {CLOSE_CONTRACT_MESSAGE}", flush=True)
    return 0


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="python -m scam.linux_shell",
        description="语义摄像头 Linux 图形会话产品壳（窗口/托盘/退出值守）",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="工作台 URL（省略时尝试从 <root>/storage/runtime.json 读取）",
    )
    parser.add_argument(
        "--title",
        default=DEFAULT_TITLE,
        help="窗口标题（默认：%(default)s）",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="实例根目录（默认：当前工作目录）",
    )
    parser.add_argument(
        "--quit",
        action="store_true",
        help="向 <root>/storage/runtime.json 记录的值守进程发送 SIGTERM 并等待退出",
    )
    return parser


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    resolved_root = str(
        Path(os.getcwd() if args.root is None else args.root).resolve()
    )
    if args.quit:
        result = quit_service(resolved_root)
        stream = sys.stdout if result["ok"] else sys.stderr
        print(f"[Linux 壳] {result['message']}", file=stream, flush=True)
        # 统一退出口径：等待壳随服务退出（≤10s；旧壳无 shell_pid 时
        # 如实报告状态未知）。壳由值守哨兵自行退出，此处不必 kill。
        wait = wait_shell_exit(resolved_root, timeout_s=10.0)
        if wait["action"] == "shell_exited":
            print("[Linux 壳] 壳已随服务退出", flush=True)
        elif wait["action"] == "timeout" and wait.get("shell_pid"):
            # 兜底：哨兵未触发（壳内 QTimer 失灵）时，从 CLI 进程侧
            # 直接 SIGTERM 壳 pid——统一合同不依赖壳自身的事件循环。
            fallback_pid = wait["shell_pid"]
            print(
                f"[Linux 壳] 哨兵超时，兜底终止壳进程（PID {fallback_pid}）",
                flush=True,
            )
            try:
                os.kill(fallback_pid, signal.SIGTERM)
            except OSError as exc:
                print(
                    f"[Linux 壳] 兜底终止失败（{exc}）",
                    file=sys.stderr,
                    flush=True,
                )
        elif wait["action"] == "no_shell_pid":
            print(
                "[Linux 壳] runtime.json 无 shell_pid（旧壳），壳状态未知",
                file=sys.stderr,
                flush=True,
            )
        return 0 if result["ok"] else 1
    return run_shell(url=args.url, title=args.title, root=resolved_root)


if __name__ == "__main__":
    sys.exit(main())
