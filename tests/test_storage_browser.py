"""Real-browser coverage for the storage confirmation dialog and low-space banner.

The backend writes no real media here: the runtime snapshot is a small fake that
returns exactly the fields the HTTP layer promises (cached usage, maintenance
token, recording status). Everything the browser sees still comes through the
real server routes and the real ES modules.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchServer, WorkbenchState

VIEWPORT = {"width": 1440, "height": 900}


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


class FakeRuntime:
    def __init__(self, *, maintenance, free, total):
        self.maintenance = maintenance
        self.usage = {
            "path": "", "used": 6 * 1024 ** 3, "free": free, "total": total,
            "writable": True, "sampled_at": time.time(),
        }
        self.confirmed = []

    def snapshot(self):
        return {"cameras": []}

    def storage_usage_snapshot(self):
        return dict(self.usage)

    def health_snapshot(self):
        return {
            "maintenance": dict(self.maintenance),
            "storage_usage": dict(self.usage),
            "retention_days": {"front": 30.0},
        }

    def confirm_cleanup(self, token):
        if token != self.maintenance.get("confirmation_token"):
            return False
        self.confirmed.append(token)
        return True


class FakeRecorders:
    def status(self):
        return [{"camera": "front", "recording": False,
                 "error": "low_disk_space: 录像已停止，磁盘空间不足"}]


def _serve(tmp_path, runtime):
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({
        "cameras": [{
            "id": "front", "name": "前门", "enabled": True,
            "source": "rtsp://example/live", "source_kind": "rtsp",
            "detector": {"engine": "none"},
        }],
    }, ensure_ascii=False), encoding="utf-8")
    db_path = tmp_path / "events.db"
    store = EventStore(str(db_path))
    store.close()
    state = WorkbenchState(str(tmp_path / "legacy.db"), config_path=str(config))
    state.convergence_db = str(db_path)
    state.recorders = FakeRecorders()
    state.runtime = runtime
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, "http://127.0.0.1:%d" % server.server_address[1]


def test_low_space_banner_and_cleanup_confirmation_dialog(
        edge_browser, tmp_path):
    runtime = FakeRuntime(
        maintenance={"last_error": "confirmation_required",
                     "confirmation_token": "tok-ui", "pending_events": 12,
                     "total_events": 40},
        free=1 * 1024 ** 3, total=100 * 1024 ** 3)
    server, thread, base = _serve(tmp_path, runtime)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(base + "/#/settings/storage", wait_until="domcontentloaded")
        page.wait_for_selector("#settings-body[data-ready='ready']",
                               timeout=20000)

        # B: 低水位 + 录像因空间不足停止，走全局横幅。
        banner = page.locator("#banners [data-testid='banner-low-space']")
        banner.wait_for(timeout=20000)
        text = banner.inner_text()
        assert "磁盘空间不足" in text, text
        assert "录像已因磁盘空间不足停止" in text, text

        # C: 超过 20% 的清理需要确认，对话框显示条数与取消/确认。
        dialog = page.locator("[data-testid='cleanup-confirm-dialog']")
        dialog.wait_for(timeout=20000)
        dialog_text = dialog.inner_text()
        assert "12" in dialog_text, dialog_text
        assert "20%" in dialog_text, dialog_text
        assert dialog.locator("[data-testid='cleanup-confirm']").count() == 1
        assert dialog.locator("[data-testid='cleanup-stay']").count() == 1

        # 暂不清理：关闭对话框，但保存页内入口以便稍后再确认。
        dialog.locator("[data-testid='cleanup-stay']").click()
        page.wait_for_selector("[data-testid='cleanup-confirm-dialog']",
                               state="detached", timeout=10000)
        pending = page.locator("[data-testid='storage-cleanup-pending']")
        pending.wait_for(timeout=10000)
        assert "12" in pending.inner_text()

        # 再次打开并确认，服务端只接受运行时给出的 token。
        page.click("[data-testid='storage-cleanup-review']")
        dialog = page.locator("[data-testid='cleanup-confirm-dialog']")
        dialog.wait_for(timeout=10000)
        dialog.locator("[data-testid='cleanup-confirm']").click()
        deadline = time.time() + 10
        while time.time() < deadline and not runtime.confirmed:
            time.sleep(0.1)
        assert runtime.confirmed == ["tok-ui"]
        assert not errors, errors
    finally:
        page.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_clock_jump_is_an_informational_notice(edge_browser, tmp_path):
    runtime = FakeRuntime(
        maintenance={"last_error": "clock_jump",
                     "confirmation_token": None, "pending_events": 0},
        free=50 * 1024 ** 3, total=100 * 1024 ** 3)
    server, thread, base = _serve(tmp_path, runtime)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(base + "/#/settings/storage", wait_until="domcontentloaded")
        page.wait_for_selector("#settings-body[data-ready='ready']",
                               timeout=20000)
        notice = page.locator("[data-testid='storage-clock-jump']")
        notice.wait_for(timeout=15000)
        text = notice.inner_text()
        assert "系统时钟发生跳变" in text, text
        assert "清理已跳过" in text, text
        assert page.locator("[data-testid='cleanup-confirm-dialog']").count() == 0
        assert not errors, errors
    finally:
        page.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
