"""Real-browser end-to-end coverage for the setup mode (first run / recovery).

The browser is the locally installed Edge (``channel="msedge"``); when it is not
available the module skips instead of pretending to pass. The camera connection
check is the only synthetic part: there is no camera in CI, so
``/api/setup/test`` is fulfilled with a fixed screenshot. Config writing, the
handoff to the main service and the home page are all real.
"""

from __future__ import annotations

import base64
import re
import socket
import threading
import time
from pathlib import Path

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchServer, WorkbenchState
from scam.setup_wizard import run_first_use_setup

VIEWPORT = {"width": 1440, "height": 900}

#: 2×2 JPEG used as the synthetic "connection test" screenshot.
TINY_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAPTGF2YzYzLjEuMTAxAP/bAEMACAQEBAQEBQUF"
    "BQUFBgYGBgYGBgYGBgYGBgcHBwgICAcHBwYGBwcICAgICQkJCAgICAkJCgoKDAwLCw4O"
    "DhERFP/EAEsAAQEAAAAAAAAAAAAAAAAAAAAIAQEAAAAAAAAAAAAAAAAAAAAAEAEAAAAAAAAA"
    "AAAAAAAAAAAAEQEAAAAAAAAAAAAAAAAAAAAA/8AAEQgAAgACAwEiAAIRAAMRAP/aAAwD"
    "AQACEQMRAD8An8AH/9k="
)


@pytest.fixture(scope="module")
def edge_browser():
    sync = pytest.importorskip("playwright.sync_api")
    try:
        manager = sync.sync_playwright()
        playwright = manager.start()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"Playwright 不可用（环境限制）：{error}")
        return
    try:
        try:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
        except Exception as error:  # noqa: BLE001
            pytest.skip(f"本机 Edge 不可用：{error}")
            return
        yield browser
        browser.close()
    finally:
        try:
            playwright.stop()
        except Exception:  # noqa: BLE001
            pass


def _free_port():
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def _start_setup(tmp_path, *, ffmpeg=True, recovery=None, handoff_url="",
                 stop_event=None):
    config = Path(tmp_path) / "cameras.json"
    ready = threading.Event()
    holder = {}
    outcome = []

    def opener(url):
        holder["url"] = url
        ready.set()

    def run():
        outcome.append(run_first_use_setup(
            str(config), browser_opener=opener, ffmpeg_available=ffmpeg,
            handoff_url=handoff_url or None, handoff_seconds=30.0,
            recovery_source=recovery, stop_event=stop_event))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(15), "设置服务没有打开"
    return config, holder["url"], thread, outcome


def _start_main(tmp_path, config_path, port):
    db_path = Path(tmp_path) / "events.db"
    store = EventStore(str(db_path))
    store.close()
    state = WorkbenchState(str(Path(tmp_path) / "legacy.db"),
                           config_path=str(config_path))
    state.convergence_db = str(db_path)
    server = WorkbenchServer(state, host="127.0.0.1", port=port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _fake_connection_test(page):
    def fulfill(route):
        route.fulfill(
            status=200, content_type="application/json",
            body='{"ok": true, "width": 1280, "height": 720, '
                 '"screenshot": "%s", "reasons": [], "elapsed_ms": 12}'
                 % TINY_JPEG_B64)

    page.route("**/api/setup/test", fulfill)


def _open_setup(page, url):
    page.goto(url + "/", wait_until="domcontentloaded")
    page.wait_for_selector("[data-testid='setup'][data-ready='ready']",
                           timeout=20000)


def _fill_until_understanding(page):
    _fake_connection_test(page)
    page.click("[data-testid='setup-source-rtsp']")
    page.click("[data-testid='setup-next']")
    page.fill("[data-testid='setup-name']", "前门")
    page.fill("[data-testid='setup-source']",
              "rtsp://fixture:secret@192.0.2.10/live")
    page.click("[data-testid='setup-next']")
    page.wait_for_selector("[data-testid='setup-test-ok']", timeout=20000)
    page.click("[data-testid='setup-next']")
    page.wait_for_selector(
        "[data-testid='setup-step-body-understanding']", timeout=10000)


def test_empty_config_save_hands_off_to_home_in_same_window(
        edge_browser, tmp_path):
    port = _free_port()
    main_url = "http://127.0.0.1:%d/" % port
    config, url, thread, outcome = _start_setup(
        tmp_path, handoff_url=main_url)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    main = None
    main_thread = None
    try:
        _open_setup(page, url)
        assert page.evaluate("window.__ui.mode") == "setup"
        # 配置模式没有导航栏、没有 SSE。
        assert page.locator("#rail").is_hidden()
        assert not any("/api/stream" in item for item in requests)
        # 第一眼是新界面，不是老内联表单。
        assert page.locator("[data-testid='setup-steps'] .step").count() == 5
        assert "接入第一路摄像头" not in page.content()

        _fill_until_understanding(page)
        page.click("[data-testid='setup-understanding-off']")
        page.click("[data-testid='setup-next']")
        page.wait_for_selector("[data-testid='setup-summary']", timeout=10000)
        page.click("[data-testid='setup-save']")
        page.wait_for_selector("[data-testid='setup-saved']", timeout=20000)

        # 真实写入：显示名与内部 id 都由后端生成。
        written = config.read_text(encoding="utf-8")
        assert "前门" in written
        assert "rtsp://fixture:secret@192.0.2.10/live" in written
        assert '"id"' in written

        # 主服务此时才启动；页面应自己轮询交接并在同一窗口跳过去。
        main, main_thread = _start_main(tmp_path, config, port)
        page.wait_for_url(re.compile(r"^http://127\.0\.0\.1:%d/" % port),
                          timeout=30000)
        page.wait_for_selector("#view[data-page='home'][data-ready='ready']",
                               timeout=30000)
        assert page.locator("#view").inner_text().strip()
        assert page.evaluate("window.__ui.mode") == "app"
        assert page.url.startswith(main_url)
        assert not errors, errors
    finally:
        page.close()
        if main is not None:
            main.shutdown()
            main.server_close()
        thread.join(timeout=5)
        assert outcome, "设置会话没有结束"


def test_recovery_mode_explains_replacement_and_keeps_original(
        edge_browser, tmp_path):
    original = Path(tmp_path) / "cameras.json"
    original.write_text('{"broken": true}\n', encoding="utf-8")
    before = original.read_bytes()
    config, url, thread, outcome = _start_setup(
        tmp_path, recovery=original)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _open_setup(page, url)
        banner = page.locator("[data-testid='setup-recovery']")
        banner.wait_for(timeout=15000)
        text = banner.inner_text()
        assert "配置文件损坏" in text
        assert "原文件保留" in text
        assert page.locator("[data-testid='setup-open-folder']").count() == 1

        _fill_until_understanding(page)
        page.click("[data-testid='setup-understanding-off']")
        page.click("[data-testid='setup-next']")
        page.click("[data-testid='setup-save']")
        page.wait_for_selector("[data-testid='setup-saved']", timeout=20000)
        thread.join(timeout=10)
        assert outcome and getattr(outcome[0], "configured", False) is True
        candidates = list(Path(tmp_path).glob("cameras.recovery-*.json"))
        assert len(candidates) == 1, candidates
        assert original.read_bytes() == before, "原配置必须保持不变"
        assert "前门" in candidates[0].read_text(encoding="utf-8")
        assert not errors, errors
    finally:
        page.close()
        thread.join(timeout=5)


def test_missing_ffmpeg_is_a_banner_and_blocks_recording(
        edge_browser, tmp_path):
    stop_event = threading.Event()
    _config, url, thread, _outcome = _start_setup(
        tmp_path, ffmpeg=False, stop_event=stop_event)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        _open_setup(page, url)
        banner = page.locator("[data-testid='setup-ffmpeg']")
        banner.wait_for(timeout=15000)
        text = banner.inner_text()
        assert "ffmpeg" in text
        assert "录像" in text
        assert "不可用" in text

        _fill_until_understanding(page)
        page.click("[data-testid='setup-understanding-off']")
        page.click("[data-testid='setup-next']")
        page.wait_for_selector("[data-testid='setup-record']", timeout=10000)
        assert page.locator("[data-testid='setup-record']").is_disabled()
        body = page.locator("[data-testid='setup-step-body-save']").inner_text()
        assert "暂时不能开启" in body, body
        assert not errors, errors
    finally:
        page.close()
        stop_event.set()
        thread.join(timeout=5)
