"""新界面的真实浏览器全路由冒烟测试（Playwright + 本机 Edge）。

覆盖每一个路由：页面关键容器非空、事件页详情栏宽度 > 0、回放播放器可用、
添加摄像头对话框带步骤条、控制台没有报错。深色/浅色各跑一遍。

浏览器：按简报固定 ``chromium.launch(channel="msedge")``；本机没有 Edge 时
skip 并写明原因，不静默跳过、不改成"假装通过"。
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from scam.event_store import EventStore
from scam.server import WorkbenchServer, WorkbenchState

VIEWPORT = {"width": 1440, "height": 900}

#: 2×2 的 JPEG：回放侧栏/事件详情的关键画面（端点按 JPEG 返回）。
TINY_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAPTGF2YzYzLjEuMTAxAP/bAEMACAQEBAQEBQUF"
    "BQUFBgYGBgYGBgYGBgYGBgcHBwgICAcHBwYGBwcICAgICQkJCAgICAkJCgoKDAwLCw4O"
    "DhERFP/EAEsAAQEAAAAAAAAAAAAAAAAAAAAIAQEAAAAAAAAAAAAAAAAAAAAAEAEAAAAAAAAA"
    "AAAAAAAAAAAAEQEAAAAAAAAAAAAAAAAAAAAA/8AAEQgAAgACAwEiAAIRAAMRAP/aAAwD"
    "AQACEQMRAD8An8AH/9k="
)


def _make_segment(path, seconds=12):
    """生成一段真实 MP4；本机没有 ffmpeg 时明确跳过（不拿假文件冒充）。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("本机没有 ffmpeg，无法生成回放测试分段")
    path.parent.mkdir(parents=True, exist_ok=True)
    import subprocess

    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=black:s=160x90:d=%d:r=10" % seconds,
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
         "-movflags", "+faststart", "-y", str(path)],
        check=True, timeout=60)


ROUTES = (
    "home",
    "events",
    "playback",
    "devices",
    "devices-add",
    "settings-understanding",
    "settings-storage",
    "settings-general",
    "advanced-status",
    "onboarding",
)


@pytest.fixture(scope="module")
def edge_browser():
    """本机 Edge（channel=msedge）；不可用时 skip。"""
    sync = pytest.importorskip("playwright.sync_api")
    try:
        manager = sync.sync_playwright()
        playwright = manager.start()
    except Exception as error:  # noqa: BLE001
        pytest.skip(f"Playwright 不可用（环境限制）：{error}")
        return
    try:
        try:
            browser = playwright.chromium.launch(channel="msedge",
                                                 headless=True)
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


SEED = {}


def _seed(tmp_path):
    """两条事件 + 两台相机 + 一条可播放的分段录像与关键画面。"""
    now = float(time.time())
    event_start = int(now) - 600
    seg_start = event_start - 4
    day = time.strftime("%Y-%m-%d", time.localtime(seg_start))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(seg_start))
    seg_path = Path(tmp_path) / "storage" / "front" / day / ("seg_%s.mp4" % stamp)
    _make_segment(seg_path, seconds=12)

    db_path = str(tmp_path / "events.db")
    legacy = str(tmp_path / "legacy.db")
    store = EventStore(db_path)
    store.open_event("ev-1", "front", "run-1", "obs-1", event_start)
    store.advance_event("ev-1", t_last=event_start + 2)
    store.close_event("ev-1", event_start + 4, "quiesce_timeout")
    store.add_description("desc-1", "ev-1", 1, "vlm",
                          "门口地垫上出现一个纸箱。", "low",
                          model_ref="local/test")
    # 关键画面（回放侧栏缩略图用它；真实 1×1 PNG，不是占位 URL）。
    evidence_path = Path(tmp_path) / "evidence" / "frame-ev1.jpg"
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    evidence_bytes = base64.b64decode(TINY_JPEG_B64)
    evidence_path.write_bytes(evidence_bytes)
    store.record_evidence(
        "frame-ev1", "front", "frame", "evidence/frame-ev1.jpg",
        hashlib.sha256(evidence_bytes).hexdigest(), len(evidence_bytes),
        t_start=event_start)
    store.link_evidence("ev-1", "frame-ev1", "best_frame")
    # 录像引用：事件前留 2 秒余量，事件本身在第 4 秒开始。
    store.add_recording_ref(
        "rec-ev1", "ev-1", "front", str(seg_path), seg_start, 2.0, 10.0,
        event_start, event_start + 4)
    store.open_event("ev-2", "back", "run-1", "obs-2", now - 90)
    store.close_event("ev-2", now - 30, "quiesce_timeout")
    store.add_rule_decision("dec-1", "back", "whole-frame/enter-dwell",
                            "medium", "closed", now - 90, now - 30,
                            event_id="ev-2", zone_id="whole-frame",
                            evidence_state="metadata_only",
                            payload={"cls": "person"})
    store.add_notification("notif-1", "ev-2", "escalation",
                           "规则命中：全画面 有人停留", dedupe_key="r1",
                           t_event=now - 90)
    store.close()

    state = WorkbenchState(legacy, config_path=str(tmp_path / "venue.json"))
    state.convergence_db = db_path
    (tmp_path / "venue.json").write_text(json.dumps({
        "venue": {"name": "测试场所"},
        "cameras": [{
            "id": "front", "name": "前门", "enabled": True,
            "source": "rtsp://example/stream", "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "grid": {"rows": 4, "cols": 4}, "zones": [],
        }, {
            "id": "back", "name": "后院", "enabled": True,
            "source": "rtsp://example/back", "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "grid": {"rows": 4, "cols": 4}, "zones": [],
        }],
        "events": {"retention_days": 7},
    }, ensure_ascii=False), encoding="utf-8")
    SEED.clear()
    SEED.update({
        "db_path": db_path,
        "event_start": event_start,
        "event_day": day,
        "segment_path": str(seg_path),
        "segment_start": seg_start,
    })
    return state


def _serve(state, port=0):
    server = WorkbenchServer(state, host="127.0.0.1", port=port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture(scope="module")
def ui_url(tmp_path_factory):
    state = _seed(tmp_path_factory.mktemp("ui-smoke"))
    server, thread = _serve(state)
    try:
        yield "http://127.0.0.1:%d" % (server.server_address[1],)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _route_hash(key, day):
    return {
        "home": "#/home",
        "events": "#/events",
        "playback": "#/playback?camera=front&day=%s" % (
            SEED.get("event_day") or day),
        "devices": "#/devices",
        "devices-add": "#/devices/add",
        "settings-understanding": "#/settings/understanding",
        "settings-storage": "#/settings/storage",
        "settings-general": "#/settings/general",
        "advanced-status": "#/advanced/status",
        "onboarding": "#/onboarding",
    }[key]


def test_disconnected_banner_browser(edge_browser, ui_url):
    """SSE 连不上时，内容区顶部要出现断线横条与「立即重试」。

    这里让浏览器对 /api/stream 直接拿到 503（等价于"服务还在、实时连接断了"），
    比真的杀进程更稳定；页面仍应保留已加载的内容。
    """
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.route("**/api/stream", lambda route: route.fulfill(
            status=503, content_type="text/plain", body="stream unavailable"))
        page.goto(ui_url + "/#/home", wait_until="domcontentloaded")
        page.wait_for_selector("#home-grid [data-testid='camera-tile']",
                               timeout=15000)
        banner = page.locator("[data-testid='banner-disconnected']")
        banner.wait_for(timeout=15000)
        assert banner.inner_text().strip()
        assert page.locator("[data-testid='banner-retry']").count() == 1
        # 横条出现后，断开前的内容仍然在。
        assert page.locator("#home-grid [data-testid='camera-tile']").count() >= 1
        assert not errors, errors
    finally:
        page.close()


def test_event_to_playback_loads_recording(edge_browser, ui_url):
    """事件 → 详情 →「在回放中查看」→ 真的发 Range 请求并定位到事件。

    这正是本轮报告里"按钮跳过去但 src 为空、一个 /recording 请求都没有"
    的回归用例。
    """
    expected = 4.0   # 片段内第 4 秒开始（事件前留 2 秒，事件在分段第 4 秒）
    assert SEED["event_start"] - SEED["segment_start"] == 4
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    responses = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda response: responses.append(
        (response.status, response.url))
        if "/api/convergence/recording/" in response.url else None)
    try:
        page.goto(ui_url + "/#/events", wait_until="domcontentloaded")
        page.wait_for_selector("#events-list[data-ready='ready']", timeout=15000)
        page.wait_for_selector("[data-testid='event-row']", timeout=15000)
        page.click("[data-event-id='ev-1']")
        button = page.locator("[data-testid='open-playback']")
        button.wait_for(timeout=15000)
        button.click()
        page.wait_for_selector("#pb-player[data-ready='ready']", timeout=15000)
        page.wait_for_selector("[data-testid='player-video']", timeout=15000)
        page.wait_for_function(
            "() => { const v = document.querySelector("
            "'[data-testid=\"player-video\"]');"
            " return v && v.currentSrc.includes('/api/convergence/recording/')"
            " && v.readyState >= 1"
            " && Math.abs(v.currentTime - %s) < 1.5; }" % expected,
            timeout=20000)
        # 浏览器必须真的走 Range（206），而不是整段一次性下载。
        # 路由对象在 window.__ui.route（state 里没有 route 字段）。
        page.wait_for_function(
            "() => !!(window.__ui && window.__ui.route)"
            " && window.__ui.route.name === 'playback'", timeout=5000)
        assert any(status == 206 for status, _url in responses), responses
        assert not errors, errors
    finally:
        page.close()


def test_playback_sidebar_uses_keyframe_and_offset(edge_browser, ui_url):
    """回放侧栏有关键画面缩略图；点事件从事件时刻开始，而不是分段 0 秒。"""
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(ui_url + "/" + _route_hash(
            "playback", SEED["event_day"]), wait_until="domcontentloaded")
        page.wait_for_selector("#pb-events[data-ready='ready']", timeout=15000)
        page.wait_for_selector("#pb-events .pe", timeout=15000)
        # 缩略图来自后端 thumb_url，不再是统一的 video-off 占位。
        assert page.locator("#pb-events .pe img").count() >= 1
        page.click("#pb-events [data-event-id='ev-1']")
        page.wait_for_function(
            "() => { const v = document.querySelector("
            "'[data-testid=\"player-video\"]');"
            " return v && v.readyState >= 1 && v.currentTime > 2.5; }",
            timeout=15000)
        assert not errors, errors
    finally:
        page.close()


def test_backend_restart_does_not_swallow_new_events(
        edge_browser, tmp_path_factory):
    """后端重启（SSE 序号从 1 重来）后，新事件仍要出现在事件页。

    刚重启时新事件拿到的推送 id 可能和旧进程某条消息相同；只按序号去重
    会把它吞掉。前端必须靠 hello 的 boot_id 清空去重表并全量重拉。
    """
    saved_seed = dict(SEED)
    state = _seed(tmp_path_factory.mktemp("ui-restart"))
    server, thread = _serve(state)
    port = server.server_address[1]
    url = "http://127.0.0.1:%d" % (port,)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    server_b = None
    try:
        page.goto(url + "/#/events", wait_until="domcontentloaded")
        page.wait_for_selector("[data-event-id='ev-1']", timeout=15000)
        page.wait_for_function("() => !!window.__ui.state.bootId",
                               timeout=15000)
        old_boot = page.evaluate("window.__ui.state.bootId")
        assert old_boot
        # 主动断开等价于浏览器发现连接断了；否则旧 SSE 句柄还握着，
        # 测试里的"重启"只能等 15 秒心跳超时。
        page.evaluate("window.__ui.disconnect()")

        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        # 让旧 SSE 处理线程看到客户端已断开并释放连接，再复用同一端口。
        time.sleep(1.0)

        # 后端停着时新增一条事件（真实写库，不是前端伪造）。
        store = EventStore(SEED["db_path"])
        store.open_event("ev-3", "front", "run-1", "obs-3",
                         SEED["event_start"] + 120)
        store.close_event("ev-3", SEED["event_start"] + 124,
                          "quiesce_timeout")
        store.add_description("desc-3", "ev-3", 1, "vlm",
                              "门口出现一个快递箱。", "low",
                              model_ref="local/test")
        store.close()

        # 同一端口重新起服务：浏览器会自动重连到同一个地址。
        last_error = None
        for _attempt in range(20):
            try:
                server_b, thread_b = _serve(state, port=port)
                break
            except OSError as error:      # 端口还没释放
                last_error = error
                time.sleep(0.25)
        assert server_b is not None, last_error

        # 页面恢复可见/重试时会重新连流；等价于用户看到断线横条后点重试。
        page.evaluate("window.__ui.connect()")
        page.wait_for_function(
            "(old) => window.__ui && window.__ui.state.bootId"
            " && window.__ui.state.bootId !== old",
            arg=old_boot, timeout=30000)
        # 新进程的第 1 条推送与旧进程某条消息同序号；去重表若没清空就会被吞。
        server_b.bus.publish("event_opened", event_id="ev-3")
        page.wait_for_selector("[data-event-id='ev-3']", timeout=20000)
        assert not errors, errors
    finally:
        page.close()
        if server_b is not None:
            server_b.shutdown()
            server_b.server_close()
        SEED.clear()
        SEED.update(saved_seed)



@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("route", ROUTES)
def test_ui_route_smoke_browser(edge_browser, ui_url, route, theme):
    day = time.strftime("%Y-%m-%d", time.localtime())
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("console",
            lambda message: errors.append(message.text)
            if message.type == "error" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.add_init_script(
            "try { localStorage.setItem('scam.ui.theme', '%s'); }"
            " catch (error) {}" % theme)
        page.goto(ui_url + "/" + _route_hash(route, day),
                  wait_until="domcontentloaded")
        page.wait_for_selector("#view", state="attached", timeout=15000)

        # 每个页面/区块都在数据画完后显式置 data-ready，验收脚本等它，
        # 不等固定时间，也不会读到"已清空、还没填上"的中间态。
        if route == "home":
            page.wait_for_selector("#home-grid[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#home-attention[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#home-panel[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#home-grid [data-testid='camera-tile']",
                                   timeout=15000)
            assert page.locator("#home-grid").inner_text().strip()
            assert page.locator("#home-panel").inner_text().strip()
            # 「需要关注」整块必须在视口内，不能被画面格挤到屏幕外。
            attention = page.locator("#home-attention").bounding_box()
            assert attention and attention["height"] > 0, attention
            assert attention["y"] + attention["height"] <= 900, attention
            assert page.locator("#home-attention").inner_text().strip()
        elif route == "events":
            page.wait_for_selector("#events-list[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("[data-testid='event-row']", timeout=15000)
            page.wait_for_selector("#events-detail[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#events-detail .dh", timeout=15000)
            assert page.locator("#events-list").inner_text().strip()
            detail = page.locator("#events-detail").bounding_box()
            assert detail and detail["width"] > 0
            assert detail["width"] > 600, detail
            # 兜底标题不重复摄像头名，也不留"持续 不到"这种双空格。
            fallback = page.locator(
                "#events-list [data-event-id='ev-2'] .t").inner_text()
            assert "出现画面变化" in fallback, fallback
            assert "后院 " not in fallback, fallback
            assert "持续 不到" not in fallback, fallback
        elif route == "playback":
            page.wait_for_selector("#pb-player[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#pb-events[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#pb-timeline[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#pb-timeline [data-testid='playback-timeline']",
                                   timeout=15000)
            player = page.locator("#pb-player").bounding_box()
            assert player and player["width"] > 0
            assert player["width"] > 900, player
            assert page.locator("#pb-events").inner_text().strip()
            # 覆盖条再短也要看得见（5 秒事件在 6 小时轴上有最小宽度）。
            #
            # 为什么不用 locator.bounding_box()：seekTo() 里设置 video.currentTime
            # 会触发 ontimeupdate → renderTimeline()，时间轴被 replaceChildren()
            # 整体重建。若这次重绘落在 wait_for(visible) 与 bounding_box() 之间，
            # Playwright 持有的元素句柄已失效，bounding_box() 返回 None
            # （实测约 25% 命中）。改为页面内一次性读宽度，不受跨重绘影响。
            width = page.wait_for_function(
                "() => { const el = document.querySelector('#pb-timeline .trk .rec'); if (!el) return false; const w = el.getBoundingClientRect().width; return w > 0 ? w : false; }", timeout=15000).json_value()
            assert width >= 2.5, width
        elif route == "devices":
            page.wait_for_selector("#devices-body[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#devices-body [data-testid='device-card']",
                                   timeout=15000)
            assert page.locator("#devices-body").inner_text().strip()
        elif route == "devices-add":
            # 向导对话框在设备列表铺好后才出现；ready 保证步骤条已画完。
            page.wait_for_selector("#devices-body[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector(
                "[data-testid='add-wizard'][data-ready='ready']",
                timeout=15000)
            dialog = page.locator("[data-testid='add-wizard']")
            assert dialog.locator("#wizard-steps .step").count() == 4
            assert dialog.locator("h2").inner_text().strip()
            # 对话框下面必须是设备列表，而不是一块空白页。
            assert page.locator("#devices-body [data-testid='device-card']"
                                ).count() >= 1
            # 测试通过前「下一步」禁用（第 1 步尚未填地址）。
            assert page.locator("[data-testid='wizard-next']").is_disabled()
        elif route.startswith("settings-"):
            page.wait_for_selector("#settings-body[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#settings-body .settings-form",
                                   timeout=15000)
            body = page.locator("#settings-body")
            assert body.inner_text().strip()
            if route == "settings-storage":
                # 用户规则：事件与录像只有一个保留天数，文案要说清共用。
                page.wait_for_selector("[data-testid='storage-retention']",
                                       timeout=15000)
                assert page.locator(
                    "[data-testid='storage-event-retention']").count() == 0
                assert page.locator(
                    "[data-testid='storage-record-retention']").count() == 0
                text = body.inner_text()
                assert "事件与录像共用" in text, text
                assert "一起删除" in text, text
        elif route == "advanced-status":
            page.wait_for_selector("#advanced-body[data-ready='ready']",
                                   timeout=15000)
            page.wait_for_selector("#advanced-body .kpis .kpi", timeout=15000)
            assert page.locator("#advanced-body .kpis .kpi").count() == 4
            assert page.locator("#advanced-body .pipe .stage").count() == 4
            page.wait_for_selector(
                "#advanced-body .cap-tags, "
                "#advanced-body [data-testid='capabilities-empty']",
                timeout=15000)
            assert page.locator("[data-testid='copy-diagnostics']").count() == 1
            assert page.locator("[data-testid='open-data-dir-top']").count() == 1
            # 模型表的「用途」是产品名，不是 vlm/relation/detector 原始键。
            page.wait_for_selector("#advanced-body table td", timeout=15000)
            table_text = page.locator("#advanced-body table").first.inner_text()
            assert "场景理解" in table_text, table_text
            assert "变化检测" in table_text, table_text
            # 能力清单用产品名，原始 id 只在调试信息里。
            page.wait_for_selector("#advanced-body .rules-list .rule-row",
                                   timeout=15000)
            caps = page.locator("#advanced-body .rules-list").first.inner_text()
            assert "接入摄像头" in caps, caps
            for raw in ("baseline_ready", "object_refs", "key_env", "base_url"):
                assert raw not in caps, (raw, caps)
        elif route == "onboarding":
            page.wait_for_selector(
                "[data-testid='onboarding'][data-ready='ready']",
                timeout=15000)
            assert page.locator("#onboarding-steps .ob-step").count() == 5
            assert page.locator("#onboarding-body").inner_text().strip()
            assert page.locator(
                "[data-testid='onboarding-preview']").count() == 1

        assert page.evaluate("document.documentElement.dataset.theme") == theme
        assert not errors, "\n".join(errors)
    finally:
        page.close()
