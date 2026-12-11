"""Linux 图形会话产品壳（scam.linux_shell）自动化合同测试。

主体通过环境变量与注入点/假模块隔离，不依赖真实 GUI、不弹出真实窗口、
不向任何真实进程发送信号。Qt 托盘合同用例在装有 PySide6 的机器上以
offscreen 平台跑真断言（pytest.importorskip 守卫），未装则诚实跳过。
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import types

import pytest

from scam import linux_shell


# ---------------------------------------------------------- 图形会话检测真值表

@pytest.mark.parametrize("env,expected", [
    ({"DISPLAY": ":0"}, True),
    ({"WAYLAND_DISPLAY": "wayland-0"}, True),
    ({"DISPLAY": ":1", "WAYLAND_DISPLAY": "wayland-1"}, True),
    ({}, False),
    ({"DISPLAY": "", "WAYLAND_DISPLAY": ""}, False),
    ({"DISPLAY": "   ", "WAYLAND_DISPLAY": "\t"}, False),
])
def test_has_graphical_session_truth_table(env, expected):
    assert linux_shell.has_graphical_session(env) is expected


# ---------------------------------------------------------- 后端链探测与选择

def test_select_backend_without_graphical_session_skips_all_probes():
    called = []
    probes = [
        ("pywebview", lambda: (called.append("pywebview"), (None, "x"))[1]),
        ("chrome_app", lambda: (called.append("chrome_app"), (None, "x"))[1]),
    ]
    driver, reasons = linux_shell.select_backend(probes=probes, env={})
    assert driver is None
    assert called == []
    assert reasons and reasons[0][0] == "graphical_session"
    assert "DISPLAY" in reasons[0][1]


def test_select_backend_all_unavailable_reports_honest_reasons(capsys):
    probes = [
        ("pywebview", lambda: (None, "pywebview 不可用（ModuleNotFoundError）")),
        ("gtk_webkit", lambda: (None, "GTK 3.0 不可用（ModuleNotFoundError）")),
        ("qt_webengine", lambda: (None, "QtWebEngine 不可用（PySide6:ModuleNotFoundError）")),
        ("chrome_app", lambda: (None, "未找到 google-chrome / chromium / chromium-browser")),
        ("tk", lambda: (None, "tkinter 不可用（ModuleNotFoundError）")),
    ]
    driver, reasons = linux_shell.select_backend(
        probes=probes, env={"DISPLAY": ":9"}
    )
    assert driver is None
    assert [name for name, _ in reasons] == [
        "pywebview", "gtk_webkit", "qt_webengine", "chrome_app", "tk"
    ]
    assert all(msg for _, msg in reasons)

    rc = linux_shell.run_shell(
        url="http://127.0.0.1:8600",
        probes=probes,
        tray_probe=lambda: (None, "无"),
        env={"DISPLAY": ":9"},
    )
    captured = capsys.readouterr()
    assert rc == linux_shell.EXIT_NO_BACKEND == 3
    assert "未找到可用的图形工具链" in captured.err
    assert "产品桌面无法启动" in captured.err
    # 「工作台仍可经浏览器访问」帮助词已清（2026-12-07 文案清扫）：
    # URL 不再作为浏览器访问指引出现在产品输出里
    assert "http://127.0.0.1:8600" not in captured.err
    assert "探测详情" in captured.err


def test_probe_pywebview_selected_via_sys_modules(monkeypatch):
    fake_webview = types.ModuleType("webview")
    fake_webview.create_window = lambda *a, **kw: object()
    fake_webview.start = lambda: None
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    driver, reasons = linux_shell.select_backend(env={"DISPLAY": ":9"})
    assert isinstance(driver, linux_shell.PyWebViewBackend)
    assert driver.name == "pywebview"
    assert driver.embeds_workbench is True
    assert driver.native_titlebar is True
    assert reasons == []


def test_probe_gtk_webkit_selected_via_sys_modules(monkeypatch):
    # 屏蔽 pywebview，使探测链走到 gtk_webkit
    monkeypatch.setitem(sys.modules, "webview", None)

    required = []
    fake_gi = types.ModuleType("gi")
    fake_gi.require_version = lambda ns, ver: required.append((ns, ver))

    fake_gtk = types.SimpleNamespace(
        Window=object, main=lambda: None, main_quit=lambda: None
    )
    fake_webkit2 = types.SimpleNamespace(WebView=object)
    fake_repo = types.ModuleType("gi.repository")
    fake_repo.Gtk = fake_gtk
    fake_repo.WebKit2 = fake_webkit2
    fake_gi.repository = fake_repo

    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    monkeypatch.setitem(sys.modules, "gi.repository", fake_repo)

    driver, reasons = linux_shell.select_backend(env={"DISPLAY": ":9"})
    assert isinstance(driver, linux_shell.GtkWebKitBackend)
    assert driver.name == "gtk_webkit"
    assert driver.embeds_workbench is True
    assert driver.native_titlebar is True
    assert ("Gtk", "3.0") in required
    assert any(ns == "WebKit2" for ns, _ in required)
    assert reasons and reasons[0][0] == "pywebview"


def test_probe_qt_webengine_selected_via_sys_modules(monkeypatch):
    monkeypatch.setitem(sys.modules, "webview", None)
    monkeypatch.setitem(sys.modules, "gi", None)

    fake_pyside = types.ModuleType("PySide6")
    fake_pyside.QtCore = types.SimpleNamespace(QUrl=lambda u: u)
    fake_pyside.QtWidgets = types.SimpleNamespace(QApplication=object)
    fake_pyside.QtWebEngineWidgets = types.SimpleNamespace(
        QWebEngineView=object
    )
    monkeypatch.setitem(sys.modules, "PySide6", fake_pyside)

    driver, reasons = linux_shell.select_backend(env={"DISPLAY": ":9"})
    assert isinstance(driver, linux_shell.QtWebEngineBackend)
    assert driver.name == "qt_webengine"
    assert driver.binding == "PySide6"
    assert driver.embeds_workbench is True
    assert driver.native_titlebar is True
    assert [name for name, _ in reasons] == ["pywebview", "gtk_webkit"]


def test_probe_chrome_app_builds_app_flag_and_honest_note(capsys):
    spawned = []

    class _FakeProc:
        def poll(self):
            return 0

        def wait(self):
            return 0

        def terminate(self):
            pass

    def fake_popen(cmd):
        spawned.append(cmd)
        return _FakeProc()

    def fake_which(name):
        return "/usr/bin/chromium" if name == "chromium" else None

    driver, reason = linux_shell.probe_chrome_app(
        which=fake_which, popen=fake_popen
    )
    assert reason is None
    assert isinstance(driver, linux_shell.ChromeAppBackend)
    assert driver.name == "chrome_app"
    assert driver.binary == "/usr/bin/chromium"
    assert driver.embeds_workbench is True
    assert driver.native_titlebar is False
    assert driver.honest_note and "浏览器自绘" in driver.honest_note

    url = "http://127.0.0.1:8600"
    cmd = driver.build_command(url)
    assert cmd[0] == "/usr/bin/chromium"
    assert f"--app={url}" in cmd

    rc = driver.run(url, "语义摄像头", "/tmp/root")
    assert rc == 0
    assert spawned == [cmd]
    assert "浏览器自绘" in capsys.readouterr().out


def test_probe_tk_selected_via_sys_modules_marks_no_workbench(monkeypatch):
    fake_tk = types.ModuleType("tkinter")
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)

    driver, reason = linux_shell.probe_tk()
    assert reason is None
    assert isinstance(driver, linux_shell.TkEntryBackend)
    assert driver.name == "tk"
    assert driver.embeds_workbench is False
    assert driver.native_titlebar is True
    assert driver.honest_note and "不承载工作台" in driver.honest_note


# ---------------------------------------------------------- 关闭合同与 --quit

def test_close_window_contract_exits_zero_and_keeps_service_alive(
        tmp_path, monkeypatch, capsys):
    service = {"alive": True}
    quit_calls = []

    def fake_quit_service(*args, **kwargs):
        quit_calls.append((args, kwargs))
        service["alive"] = False
        return {"ok": True, "action": "stopped", "pid": 424242, "message": "stopped"}

    monkeypatch.setattr(linux_shell, "quit_service", fake_quit_service)

    class _ClosingDriver:
        name = "fake_window"
        embeds_workbench = True
        native_titlebar = True
        honest_note = None

        def run(self, url, title, root, *, tray=None, on_quit=None):
            # 模拟用户直接关闭窗口，不点击「退出值守」
            return 0

    rc = linux_shell.run_shell(
        url="http://127.0.0.1:8600",
        root=str(tmp_path),
        probes=[("fake_window", lambda: (_ClosingDriver(), None))],
        tray_probe=lambda: (None, "缺 AppIndicator"),
        env={"DISPLAY": ":9"},
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert service["alive"] is True
    assert quit_calls == []
    assert linux_shell.CLOSE_CONTRACT_MESSAGE in out


def test_quit_service_sends_single_sigterm_and_waits_until_exit(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    fake_pid = 424242
    (storage / "runtime.json").write_text(
        json.dumps({"pid": fake_pid, "host": "127.0.0.1", "port": 8600}),
        encoding="utf-8",
    )

    signals_sent = []
    sleeps = []
    now = [100.0]
    polls_after_sigterm = [0]

    def fake_kill(pid, sig):
        signals_sent.append((pid, sig))
        if sig == 0:
            if polls_after_sigterm[0] >= 2:
                raise ProcessLookupError("exited")
            if any(s == signal.SIGTERM for _, s in signals_sent):
                polls_after_sigterm[0] += 1
            return
        if sig == signal.SIGTERM:
            return
        raise AssertionError(f"unexpected signal: {sig}")

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    result = linux_shell.quit_service(
        root=str(tmp_path),
        timeout_s=5.0,
        poll_interval_s=0.1,
        kill_fn=fake_kill,
        sleep_fn=fake_sleep,
        clock=lambda: now[0],
        current_pid=999999,
    )
    assert result["ok"] is True
    assert result["action"] == "stopped"
    assert result["pid"] == fake_pid
    sigterms = [(p, s) for p, s in signals_sent if s == signal.SIGTERM]
    assert sigterms == [(fake_pid, signal.SIGTERM)]
    assert len(sleeps) >= 1


def test_quit_cli_flag_dispatches_to_quit_service(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    fake_pid = 313370
    (storage / "runtime.json").write_text(
        json.dumps({"pid": fake_pid, "host": "127.0.0.1", "port": 8600}),
        encoding="utf-8",
    )

    recorded = []
    alive = [True]

    def fake_kill(pid, sig):
        recorded.append((pid, sig))
        if sig == 0:
            if not alive[0]:
                raise ProcessLookupError()
            return
        if sig == signal.SIGTERM:
            alive[0] = False

    orig_quit_service = linux_shell.quit_service
    monkeypatch.setattr(
        linux_shell,
        "quit_service",
        lambda root=None, **kw: orig_quit_service(
            root=root, kill_fn=fake_kill, **kw
        ),
    )

    rc = linux_shell.main(["--quit", "--root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert [(p, s) for p, s in recorded if s == signal.SIGTERM] == [
        (fake_pid, signal.SIGTERM)
    ]
    assert "SIGTERM" in out


# ---------------------------------------------------------- maybe_spawn_shell

def test_maybe_spawn_shell_four_branches(tmp_path, capsys):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return types.SimpleNamespace(pid=12345)

    # 1. SCAM_NO_WINDOW=1 不 spawn
    res = linux_shell.maybe_spawn_shell(
        "127.0.0.1", 8600, tmp_path,
        env={"DISPLAY": ":9", "SCAM_NO_WINDOW": "1"},
        popen=fake_popen,
    )
    assert res is None
    assert calls == []

    # 2. 无图形会话不 spawn
    res = linux_shell.maybe_spawn_shell(
        "127.0.0.1", 8600, tmp_path,
        env={},
        popen=fake_popen,
    )
    assert res is None
    assert calls == []

    # 3. 图形会话 + 默认 -> 调 Popen，argv 含 -m scam.linux_shell --url http://<host>:<port>
    res = linux_shell.maybe_spawn_shell(
        "127.0.0.1", 8601, tmp_path,
        env={"DISPLAY": ":9"},
        popen=fake_popen,
    )
    assert res is not None and res.pid == 12345
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert "-m" in cmd
    m_idx = cmd.index("-m")
    assert cmd[m_idx + 1] == "scam.linux_shell"
    assert "--url" in cmd
    url_idx = cmd.index("--url")
    assert cmd[url_idx + 1] == "http://127.0.0.1:8601"
    assert kwargs.get("start_new_session") is True

    # 4. Popen 抛错 -> 只打印提示，不抛出异常、返回 None
    def failing_popen(_cmd, **_kwargs):
        raise OSError("spawn blocked")

    res = linux_shell.maybe_spawn_shell(
        "127.0.0.1", 8602, tmp_path,
        env={"WAYLAND_DISPLAY": "wayland-0"},
        popen=failing_popen,
    )
    assert res is None
    out = capsys.readouterr().out
    assert "产品窗口未能启动" in out
    # URL 不再作为浏览器访问指引出现（2026-12-07 文案清扫，同上）
    assert "http://127.0.0.1:8602" not in out
    assert "OSError" in out


# ---------------------------------------------------------- linux_nvr --help

def test_linux_nvr_help_includes_no_window():
    proc = subprocess.run(
        [sys.executable, "-m", "scam.linux_nvr", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    assert "--no-window" in proc.stdout


# ---------------------------------------------------------- Qt 托盘（QSystemTrayIcon）

class _FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class _FakeAction:
    def __init__(self, text):
        self.text = text
        self.triggered = _FakeSignal()


class _FakeQMenu:
    def __init__(self):
        self.actions_list = []

    def addAction(self, text):
        action = _FakeAction(text)
        self.actions_list.append(action)
        return action


def _make_fake_qt_widgets(*, tray_available, instance_app):
    class _FakeQApplication:
        constructed = []

        def __init__(self, argv=None):
            self.argv = argv or []
            self.quit_called = False
            _FakeQApplication.constructed.append(self)

        @classmethod
        def instance(cls):
            if instance_app is not None:
                return instance_app
            return cls.constructed[-1] if cls.constructed else None

        def quit(self):
            self.quit_called = True

        def exec(self):
            return 0

    class _FakeQSystemTrayIcon:
        available = tray_available
        instances = []

        def __init__(self):
            self.tooltip = None
            self.menu = None
            self.show_called = 0
            self.hide_called = 0

            _FakeQSystemTrayIcon.instances.append(self)

        @classmethod
        def isSystemTrayAvailable(cls):
            return cls.available

        def setToolTip(self, text):
            self.tooltip = text

        def setIcon(self, icon):
            self.icon = icon

        def setContextMenu(self, menu):
            self.menu = menu

        def show(self):
            self.show_called += 1

        def hide(self):
            self.hide_called += 1

    class _FakeWidgetsModule:
        QApplication = _FakeQApplication
        QSystemTrayIcon = _FakeQSystemTrayIcon
        QMenu = _FakeQMenu

    return _FakeWidgetsModule, _FakeQApplication, _FakeQSystemTrayIcon


def _make_fake_qt_gui():
    class _FakeQIcon:
        def __init__(self, arg=None):
            self.arg = arg

        @classmethod
        def fromTheme(cls, name):
            return cls(None)

        def isNull(self):
            return self.arg is None

    class _FakeQPixmap:
        def __init__(self, w, h):
            self.size = (w, h)

        def fill(self, color):
            self.color = color

    class _FakeQColor:
        def __init__(self, *args):
            self.args = args

    return types.SimpleNamespace(
        QIcon=_FakeQIcon, QPixmap=_FakeQPixmap, QColor=_FakeQColor
    )


class _FakeQWebEngineView:
    last_instance = None

    def __init__(self):
        self.title = None
        self.size = None
        self.url = None
        self.shown = False
        self.raised = False
        self.activated = False
        _FakeQWebEngineView.last_instance = self

    def setWindowTitle(self, title):
        self.title = title

    def resize(self, w, h):
        self.size = (w, h)

    def load(self, url):
        self.url = url

    def show(self):
        self.shown = True

    def showNormal(self):
        self.shown = True

    def raise_(self):
        self.raised = True

    def activateWindow(self):
        self.activated = True


def test_probe_qt_system_tray_requires_q_application_and_reports_honestly():
    fake_widgets, _app_cls, _tray_cls = _make_fake_qt_widgets(
        tray_available=True, instance_app=None
    )
    tray, reason = linux_shell.probe_qt_system_tray(
        binding="FakeQt", qt_widgets=fake_widgets
    )
    assert tray is None
    assert reason and "Qt 应用尚未创建" in reason


def test_probe_qt_system_tray_reports_missing_tray_host_honestly():
    fake_widgets, _app_cls, _tray_cls = _make_fake_qt_widgets(
        tray_available=False, instance_app=object()
    )
    tray, reason = linux_shell.probe_qt_system_tray(
        binding="FakeQt", qt_widgets=fake_widgets
    )
    assert tray is None
    assert "系统托盘不可用" in reason
    assert "无系统托盘宿主" in reason
    assert "诚实跳过" in reason


def test_qt_webengine_backend_prefers_qt_system_tray_and_wires_menu(capsys):
    fake_widgets, app_cls, tray_cls = _make_fake_qt_widgets(
        tray_available=True, instance_app=None
    )
    instance_app = app_cls([])
    fake_core = types.SimpleNamespace(QUrl=lambda u: u)
    fake_webengine = types.SimpleNamespace(QWebEngineView=_FakeQWebEngineView)
    backend = linux_shell.QtWebEngineBackend(
        "FakeQt", fake_core, fake_widgets, fake_webengine,
        qt_gui=_make_fake_qt_gui(),
    )

    quit_calls = []
    url = "http://127.0.0.1:8600"
    rc = backend.run(
        url, "语义摄像头", "/tmp/root",
        tray=None, on_quit=lambda: quit_calls.append(1),
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert "系统托盘可用（QSystemTrayIcon）" in out
    assert len(tray_cls.instances) == 1
    tray_icon = tray_cls.instances[0]
    assert tray_icon.show_called == 1
    assert tray_icon.hide_called == 1  # run() finally 调 stop() 隐藏图标
    assert tray_icon.tooltip == linux_shell.tray_tooltip(url)
    assert [a.text for a in tray_icon.menu.actions_list] == [
        "显示窗口", "退出值守"
    ]

    view = _FakeQWebEngineView.last_instance
    assert view.url == url
    assert view.shown is True

    tray_icon.menu.actions_list[0].triggered.emit()
    assert view.raised is True and view.activated is True

    tray_icon.menu.actions_list[1].triggered.emit()
    assert quit_calls == [1]
    assert instance_app.quit_called is True


def test_qt_webengine_backend_honest_skip_when_no_tray_host(capsys):
    fake_widgets, _app_cls, tray_cls = _make_fake_qt_widgets(
        tray_available=False, instance_app=None
    )
    fake_core = types.SimpleNamespace(QUrl=lambda u: u)
    fake_webengine = types.SimpleNamespace(QWebEngineView=_FakeQWebEngineView)
    backend = linux_shell.QtWebEngineBackend(
        "FakeQt", fake_core, fake_widgets, fake_webengine,
        qt_gui=_make_fake_qt_gui(),
    )

    rc = backend.run("http://127.0.0.1:8600", "语义摄像头", "/tmp/root")
    out = capsys.readouterr().out

    assert rc == 0
    assert "系统托盘不可用" in out
    assert "无系统托盘宿主" in out
    assert tray_cls.instances == []


def test_qt_webengine_backend_falls_back_to_appindicator_tray(capsys):
    fake_widgets, _app_cls, tray_cls = _make_fake_qt_widgets(
        tray_available=False, instance_app=None
    )
    fake_core = types.SimpleNamespace(QUrl=lambda u: u)
    fake_webengine = types.SimpleNamespace(QWebEngineView=_FakeQWebEngineView)
    backend = linux_shell.QtWebEngineBackend(
        "FakeQt", fake_core, fake_widgets, fake_webengine,
        qt_gui=_make_fake_qt_gui(),
    )

    start_background_calls = []
    stop_calls = []
    gi_tray = types.SimpleNamespace(
        start_background=lambda url, *, on_show, on_quit:
            start_background_calls.append((url, on_show, on_quit)),
        stop=lambda: stop_calls.append(True),
    )

    rc = backend.run(
        "http://127.0.0.1:8600", "语义摄像头", "/tmp/root", tray=gi_tray
    )
    out = capsys.readouterr().out

    assert rc == 0
    assert tray_cls.instances == []
    assert len(start_background_calls) == 1
    start_url, on_show, on_quit = start_background_calls[0]
    assert start_url == "http://127.0.0.1:8600"
    on_show()
    assert _FakeQWebEngineView.last_instance.activated is True
    assert stop_calls == [True]
    assert "系统托盘不可用" in out


def _ensure_offscreen_qt_app(monkeypatch):
    """offscreen 平台下确保存在 QApplication（仅用于 Qt 托盘合同断言）。"""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6 import QtWidgets
    return QtWidgets


def test_qt_tray_probe_real_pyside6_without_app_reports_honestly(monkeypatch):
    qt_widgets = _ensure_offscreen_qt_app(monkeypatch)
    app = qt_widgets.QApplication.instance()
    if app is not None:
        pytest.skip("存在全局 QApplication，无法构造无应用场景")

    tray, reason = linux_shell.probe_qt_system_tray(
        qt_widgets=qt_widgets
    )
    assert tray is None
    assert reason and "Qt 应用尚未创建" in reason


def test_qt_tray_probe_real_pyside6_offscreen_reports_no_host(monkeypatch):
    qt_widgets = _ensure_offscreen_qt_app(monkeypatch)
    if qt_widgets.QApplication.instance() is None:
        qt_widgets.QApplication([])

    tray, reason = linux_shell.probe_qt_system_tray(qt_widgets=qt_widgets)
    assert tray is None
    assert reason and "系统托盘不可用" in reason and "无系统托盘宿主" in reason


def test_qt_tray_attach_real_pyside6_offscreen_menu_contract(monkeypatch):
    qt_widgets = _ensure_offscreen_qt_app(monkeypatch)
    if qt_widgets.QApplication.instance() is None:
        qt_widgets.QApplication([])
    from PySide6 import QtGui

    shows, quits = [], []
    tray = linux_shell.QtSystemTray(qt_widgets, QtGui)
    icon = tray.attach(
        "http://127.0.0.1:8600",
        on_show=lambda: shows.append(True),
        on_quit=lambda: quits.append(True),
    )
    assert icon.toolTip() == "语义摄像头 · 值守中 127.0.0.1:8600"

    menu = icon.contextMenu()
    texts = [action.text() for action in menu.actions()]
    assert texts == ["显示窗口", "退出值守"]

    menu.actions()[0].triggered.emit()
    menu.actions()[1].triggered.emit()
    assert shows == [True]
    assert quits == [True]

    trigger = getattr(qt_widgets.QSystemTrayIcon, "Trigger", None)
    if trigger is not None:
        icon.activated.emit(trigger)
        assert shows == [True, True]

    tray.stop()
    assert icon.contextMenu() is not None


# ------------------------------------------------ 统一退出口径（shell_pid）

def test_read_runtime_info_reports_shell_pid(tmp_path):
    path = tmp_path / "storage" / "runtime.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"pid": 100, "host": "127.0.0.1", "port": 8600,
                    "shell_pid": 200}),
        encoding="utf-8",
    )
    info, err = linux_shell.read_runtime_info(str(tmp_path))
    assert err is None
    assert info["pid"] == 100
    assert info["shell_pid"] == 200


def test_read_runtime_info_shell_pid_defaults_to_none(tmp_path):
    path = tmp_path / "storage" / "runtime.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"pid": 100, "host": "127.0.0.1", "port": 8600}),
        encoding="utf-8",
    )
    info, err = linux_shell.read_runtime_info(str(tmp_path))
    assert err is None
    assert info["shell_pid"] is None


def test_register_shell_pid_merges_and_preserves_server_fields(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    runtime = storage / "runtime.json"
    runtime.write_text(
        json.dumps({"pid": 100, "host": "127.0.0.1", "port": 8600}),
        encoding="utf-8",
    )
    assert linux_shell.register_shell_pid(str(tmp_path), 200) is True
    data = json.loads(runtime.read_text(encoding="utf-8"))
    assert data["pid"] == 100 and data["host"] == "127.0.0.1"
    assert data["port"] == 8600 and data["shell_pid"] == 200


def test_register_shell_pid_skips_without_runtime_json(tmp_path):
    assert linux_shell.register_shell_pid(str(tmp_path), 200) is False


def test_register_shell_pid_rejects_invalid_pid(tmp_path):
    assert linux_shell.register_shell_pid(str(tmp_path), 0) is False
    assert linux_shell.register_shell_pid(str(tmp_path), -5) is False
    assert linux_shell.register_shell_pid(str(tmp_path), "x") is False


def test_handle_shell_close_event_hides_when_tray_present():
    ignored, accepted, hidden = [], [], []

    class _Event:
        def ignore(self):
            ignored.append(True)

        def accept(self):
            accepted.append(True)

    linux_shell.handle_shell_close_event(
        _Event(), hide_on_close=True, hide_fn=lambda: hidden.append(1)
    )
    assert ignored == [True] and accepted == []
    assert hidden == [1], "托盘在：关窗=隐藏（值守继续）"


def test_handle_shell_close_event_accepts_when_no_tray():
    ignored, accepted = [], []

    class _Event:
        def ignore(self):
            ignored.append(True)

        def accept(self):
            accepted.append(True)

    linux_shell.handle_shell_close_event(
        _Event(), hide_on_close=False, hide_fn=None
    )
    assert accepted == [True] and ignored == []


def test_wait_shell_exit_returns_when_shell_gone(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    (storage / "runtime.json").write_text(
        json.dumps({"pid": 100, "shell_pid": 200}), encoding="utf-8"
    )
    probes = {"n": 0}

    def fake_alive(_pid):
        probes["n"] += 1
        return probes["n"] <= 2  # 前两次存活，之后退出

    result = linux_shell.wait_shell_exit(
        str(tmp_path), timeout_s=5.0, poll_interval_s=0.01,
        is_alive_fn=fake_alive, sleep_fn=lambda _s: None,
    )
    assert result["ok"] is True and result["action"] == "shell_exited"
    assert probes["n"] >= 2


def test_wait_shell_exit_times_out_when_shell_stays(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    (storage / "runtime.json").write_text(
        json.dumps({"pid": 100, "shell_pid": 200}), encoding="utf-8"
    )
    result = linux_shell.wait_shell_exit(
        str(tmp_path), timeout_s=0.2, poll_interval_s=0.01,
        is_alive_fn=lambda _pid: True, sleep_fn=lambda _s: None,
    )
    assert result["ok"] is False and result["action"] == "timeout"


def test_wait_shell_exit_no_shell_pid_reports_unknown(tmp_path):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    (storage / "runtime.json").write_text(
        json.dumps({"pid": 100}), encoding="utf-8"
    )
    result = linux_shell.wait_shell_exit(
        str(tmp_path), timeout_s=0.2, is_alive_fn=lambda _pid: False,
        sleep_fn=lambda _s: None,
    )
    assert result["ok"] is False
    assert result["action"] == "no_shell_pid"
    assert "旧壳" in result["message"]


def test_main_quit_waits_for_shell_exit(tmp_path, monkeypatch, capsys):
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    (storage / "runtime.json").write_text(
        json.dumps({"pid": 100, "shell_pid": 200}), encoding="utf-8"
    )
    waited = []

    def fake_quit(_root):
        return {"ok": True, "action": "sent", "pid": 100,
                "message": "已向值守进程发送 SIGTERM"}

    def fake_wait(_root, **_kw):
        waited.append(_root)
        return {"ok": True, "action": "shell_exited", "shell_pid": 200,
                "message": "壳已随服务退出"}

    monkeypatch.setattr(linux_shell, "quit_service", fake_quit)
    monkeypatch.setattr(linux_shell, "wait_shell_exit", fake_wait)
    rc = linux_shell.main(["--quit", "--root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0 and waited == [str(tmp_path)]
    assert "壳已随服务退出" in out


def test_main_quit_falls_back_to_sigterm_shell_on_timeout(
        tmp_path, monkeypatch, capsys):
    """哨兵失灵时：CLI --quit 超时后从 CLI 侧兜底 SIGTERM 壳 pid。"""
    storage = tmp_path / "storage"
    storage.mkdir(parents=True)
    (storage / "runtime.json").write_text(
        json.dumps({"pid": 100, "shell_pid": 200}), encoding="utf-8"
    )
    kills = []

    def fake_quit(_root):
        return {"ok": True, "action": "sent", "pid": 100,
                "message": "已向值守进程发送 SIGTERM"}

    def fake_wait(_root, **_kw):
        return {"ok": False, "action": "timeout", "shell_pid": 200,
                "message": "壳进程（PID 200）在 10s 内未随服务退出"}

    recorded = []

    import signal as _signal

    monkeypatch.setattr(linux_shell, "quit_service", fake_quit)
    monkeypatch.setattr(linux_shell, "wait_shell_exit", fake_wait)

    class _FakeOS:
        kill_calls = []

        @staticmethod
        def kill(pid, sig):
            recorded.append((pid, sig))

    monkeypatch.setattr(linux_shell.os, "kill",
                        lambda pid, sig: recorded.append((pid, sig)))
    rc = linux_shell.main(["--quit", "--root", str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "哨兵超时，兜底终止壳进程（PID 200）" in out
    assert (200, _signal.SIGTERM) in recorded, "兜底必须 SIGTERM 壳 pid"
