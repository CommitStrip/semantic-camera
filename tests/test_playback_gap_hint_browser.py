"""真实 Edge：回放四种提示状态 + 片段外定位。

覆盖用户实际看到的文字与候选徽标：
  1. 第 105 秒  —— 候选 A 正文 + 徽标 1
  2. 第 180 秒  —— 有录像无事件：当前时刻无事件，徽标 0
  3. 第 205 秒  —— 正式 B 正文，徽标 0
  4. 109 秒 play() 自然越过 110 秒 —— A 正文与徽标消失
  5. 第 260 秒  —— 录像覆盖之外（220 秒片段）：当前时刻没有录像
  6. 全天无录像的日期 —— 这天没有录像

第 5 项是本次修复的核心：修复前它显示"这天没有录像"（与当天实际有录像矛盾），
且注入 video.currentTime 无法到达（片段只有 220 秒），必须用时间轴定位。

* 片段内定位：设置 video.currentTime 后等 seeked，再派发 timeupdate。
* 自然播放：play() 后轮询媒体时间，超过事件终点再断言。
* 片段外定位：切到 24 小时窗口，按绝对比例点击时间轴（真实点击，非 currentTime）。
"""

from __future__ import annotations

import datetime
import json
import shutil
import threading
from pathlib import Path

import pytest

VIEWPORT = {"width": 1440, "height": 900}


def _make_segment(path, seconds=220):
    """真实 MP4；本机没有 ffmpeg 时明确跳过。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("本机没有 ffmpeg，无法生成回放测试分段")
    path.parent.mkdir(parents=True, exist_ok=True)
    import subprocess
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc2=s=320x180:r=10:d=%d" % seconds,
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "10",
         "-preset", "ultrafast", "-movflags", "+faststart", "-y", str(path)],
        check=True, timeout=300,
        encoding="utf-8", errors="replace")


SEEK_JS = """
(t) => new Promise((resolve) => {
  const v = document.querySelector('[data-testid="player-video"]');
  if (!v) return resolve('no-video');
  const fire = () => { v.dispatchEvent(new Event('timeupdate')); resolve('ok'); };
  if (Math.abs(v.currentTime - t) < 0.05 && v.readyState >= 1) return fire();
  let settled = false;
  const once = () => { if (!settled) { settled = true; fire(); } };
  v.addEventListener('seeked', once, { once: true });
  if (v.readyState < 1) {
    v.addEventListener('loadedmetadata', () => { v.currentTime = t; }, { once: true });
  }
  v.currentTime = t;
  setTimeout(once, 5000);
})
"""
PLAY_JS = """
() => {
  const v = document.querySelector('[data-testid="player-video"]');
  if (!v) return Promise.resolve('no-video');
  v.muted = true;
  return v.play().then(() => 'playing').catch((e) => 'err:' + e.name);
}
"""
CURT_JS = """
() => {
  const v = document.querySelector('[data-testid="player-video"]');
  return v ? v.currentTime : null;
}
"""


def _snapshot(page):
    """用户在页面上实际看到的东西。"""
    hint = page.locator('[data-testid="playback-hint-state"]').first
    body = page.inner_text("body")
    empty = page.locator('[data-testid="player-empty"]')
    return {
        "hint": hint.inner_text().strip() if hint.count() else None,
        "hint_state": hint.get_attribute("data-hint") if hint.count() else None,
        "has_a_text": "候选A正文" in body,
        "has_b_text": "正式B正文" in body,
        "badge": page.locator('[data-testid="playback-gate"]').count(),
        "empty_text": (empty.inner_text().strip() if empty.count() else None),
        "video_visible": page.locator(
            '[data-testid="player-video"]').is_visible(),
    }



@pytest.fixture(scope="module")
def edge_browser():
    """本机 Edge（channel=msedge）；不可用时 skip 并写明原因。"""
    sync = pytest.importorskip("playwright.sync_api")
    try:
        manager = sync.sync_playwright()
        playwright = manager.start()
    except Exception as error:  # noqa: BLE001
        pytest.skip("Playwright 不可用（环境限制）：%s" % error)
        return
    try:
        try:
            browser = playwright.chromium.launch(channel="msedge",
                                                 headless=True)
        except Exception as error:  # noqa: BLE001
            pytest.skip("本机 Edge 不可用：%s" % error)
            return
        yield browser
        browser.close()
    finally:
        try:
            playwright.stop()
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture()
def playback_page(edge_browser, tmp_path):
    """隔离库 + 本地 220 秒 MP4 + 同进程服务，返回可用的 Edge 页面。"""
    from scam.event_store import EventStore
    from scam.server import WorkbenchServer, WorkbenchState

    day = datetime.date.today()
    day_start = int(datetime.datetime.combine(
        day, datetime.time(0, 0)).timestamp())
    media_dir = tmp_path / "storage" / "ph" / day.strftime("%Y-%m-%d")
    media = media_dir / ("seg_" + day.strftime("%Y%m%d") + "-000000.mp4")
    _make_segment(media)

    db_path = str(tmp_path / "events.db")
    store = EventStore(db_path)

    def add_event(event_id, t0, t1, gated, text):
        store.open_event(event_id, "ph", "run-1", "obs-" + event_id, t0)
        store.close_event(event_id, t1, "quiesce_timeout")
        payload = {"layer": "l4", "stage": "final", "summary": "s",
                   "fusion_status": "partial"}
        if gated is not None:
            payload["publish_gated"] = gated
        store.add_description("d-" + event_id, event_id, 1, "vlm", text,
                              "low", model_ref="local/test", payload=payload)

    add_event("ph-A", day_start + 100, day_start + 110, True, "候选A正文")
    add_event("ph-B", day_start + 200, day_start + 210, False, "正式B正文")
    store.add_recording_ref("rec-ph", "ph-A", "ph", str(media), day_start,
                            0.0, 220.0, day_start, day_start + 220.0)
    store.close()

    venue = tmp_path / "venue.json"
    venue.write_text(json.dumps({
        "version": "0.4", "policy_defaults": "generic",
        "venue": "win11-workstation", "l3": {"enabled": False},
        "cameras": [{"id": "ph", "name": "回放验证", "enabled": True,
                     "source": str(media), "source_kind": "file",
                     "detector": {"engine": "none"},
                     "grid": {"rows": 18, "cols": 22}, "zones": [],
                     "schedule": [{"from": "00:00", "to": "23:59"}],
                     "record_enabled": False}]}, ensure_ascii=False),
        encoding="utf-8")

    state = WorkbenchState(str(tmp_path / "legacy.db"),
                           config_path=str(venue))
    state.convergence_db = db_path
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d" % (server.server_address[1],)
    page = edge_browser.new_page(viewport=VIEWPORT)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url + "/#/playback?camera=ph&day=" + day.strftime("%Y-%m-%d"),
              wait_until="domcontentloaded")
    page.wait_for_selector('#pb-events[data-ready="ready"]', timeout=30000)
    page.wait_for_timeout(2000)
    try:
        yield page, day_start, day, url
    finally:
        assert not errors, errors
        page.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_replay_four_hint_states_and_gap(playback_page):
    """同一页面依次验证六种状态（含片段外第 260 秒）。"""
    page, day_start, day, _url = playback_page

    # ---- 1. 第 105 秒：候选 A
    page.evaluate(SEEK_JS, 105)
    page.wait_for_timeout(1500)
    at_a = _snapshot(page)
    assert at_a["has_a_text"], at_a
    assert at_a["badge"] == 1, at_a
    assert at_a["hint_state"] == "event", at_a

    # ---- 2. 第 180 秒：有录像、无事件
    page.evaluate(SEEK_JS, 180)
    page.wait_for_timeout(1500)
    at_gap = _snapshot(page)
    assert at_gap["hint_state"] == "no-event", at_gap
    assert "当前时刻无事件" in (at_gap["hint"] or ""), at_gap
    assert at_gap["badge"] == 0, at_gap
    assert at_gap["video_visible"], "第 180 秒录像应可播放"

    # ---- 3. 第 205 秒：正式 B
    page.evaluate(SEEK_JS, 205)
    page.wait_for_timeout(1500)
    at_b = _snapshot(page)
    assert at_b["has_b_text"], at_b
    assert at_b["badge"] == 0, at_b
    assert at_b["hint_state"] == "event", at_b


    # ---- 4. 109 秒 play()，等媒体时间实际越过 110
    page.evaluate(SEEK_JS, 109)
    page.wait_for_timeout(1200)
    before_play = _snapshot(page)
    assert before_play["hint_state"] == "event", before_play
    play_result = page.evaluate(PLAY_JS)
    assert play_result == "playing", play_result
    reached = False
    for _ in range(60):
        page.wait_for_timeout(200)
        media_time = page.evaluate(CURT_JS)
        if media_time and media_time > 111.5:
            reached = True
            break
    assert reached, "自然播放未越过事件终点"
    page.wait_for_timeout(600)
    after_play = _snapshot(page)
    assert after_play["hint_state"] == "no-event", after_play
    assert after_play["badge"] == 0, after_play
    assert "当前时刻无事件" in (after_play["hint"] or ""), after_play


    # ---- 5. 第 260 秒：录像覆盖之外（片段只有 220 秒，无法用 currentTime 到达）
    #      要点：
    #      ① 先切到 24 小时窗口，整日可见；
    #      ② 必须点**录像轨道**（div.trk 第二个），事件标记轨 .mk 会拦截点击；
    #      ③ 913px 对应 86400 秒，1px≈95 秒，像素精度不足以精确命中 260 秒，
    #         所以按比例点击后断言落点在「当天有录像、但此刻在覆盖之外」的区间。
    for label in ("24 小时", "24小时"):
        btn = page.locator('button:has-text("%s")' % label)
        if btn.count():
            btn.first.click()
            page.wait_for_timeout(1200)
            break
    # 取录像轨道坐标：时间轴会被 replaceChildren() 重建，locator.bounding_box()
    # 可能因句柄失效返回 None（上一轮 playback-dark 同类问题）。
    # 改为页面内一次性读回矩形，不受跨重绘影响。
    rect = page.wait_for_function(
        "() => {"
        "  const trks = document.querySelectorAll('#pb-timeline div.trk');"
        "  if (trks.length < 2) return false;"
        "  const b = trks[1].getBoundingClientRect();"
        "  return b.width > 0 ? {x: b.x, y: b.y, w: b.width, h: b.height} : false;"
        "}", timeout=15000).json_value()
    page.mouse.click(rect["x"] + 3.0, rect["y"] + rect["h"] * 0.5)
    page.wait_for_timeout(1800)
    beyond = _snapshot(page)
    assert beyond["hint_state"] == "no-recording-here", beyond
    assert "当前时刻没有录像" in (beyond["hint"] or ""), beyond
    assert beyond["badge"] == 0, beyond
    assert "这天没有录像" not in (beyond["hint"] or ""), \
        "播放头在覆盖之外时不得说成「这天没有录像」"
    # 控件提示与播放器空态必须一致：两者都说「当前时刻没有录像」。
    assert beyond["empty_text"] and "当前时刻没有录像" in beyond["empty_text"], \
        beyond

def test_no_recording_day_shows_all_day_empty(edge_browser, tmp_path_factory):
    """切换到当天无录像的日期：显示「这天没有录像」。"""
    from scam.event_store import EventStore
    from scam.server import WorkbenchServer, WorkbenchState

    base = tmp_path_factory.mktemp("no-rec-day")
    db_path = str(base / "events.db")
    EventStore(db_path).close()
    media = base / "storage" / "ph" / "2026-01-01" / "seg_20260101-000000.mp4"
    _make_segment(media, seconds=5)
    venue = base / "venue.json"
    venue.write_text(json.dumps({
        "version": "0.4", "policy_defaults": "generic",
        "venue": "win11-workstation", "l3": {"enabled": False},
        "cameras": [{"id": "ph", "name": "无录像", "enabled": True,
                     "source": str(media), "source_kind": "file",
                     "detector": {"engine": "none"},
                     "grid": {"rows": 18, "cols": 22}, "zones": [],
                     "schedule": [{"from": "00:00", "to": "23:59"}],
                     "record_enabled": False}]}, ensure_ascii=False),
        encoding="utf-8")
    state = WorkbenchState(str(base / "legacy.db"), config_path=str(venue))
    state.convergence_db = db_path
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d" % (server.server_address[1],)
    yesterday = (datetime.date.today()
                 - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    page = edge_browser.new_page(viewport=VIEWPORT)
    try:
        page.goto(url + "/#/playback?camera=ph&day=" + yesterday,
                  wait_until="domcontentloaded")
        page.wait_for_selector('#pb-events[data-ready="ready"]', timeout=30000)
        page.wait_for_timeout(2000)
        snap = _snapshot(page)
        assert snap["hint_state"] == "no-recording", snap
        assert "这天没有录像" in (snap["hint"] or ""), snap
        assert page.locator('[data-testid="player-empty"]').count() >= 1
    finally:
        page.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
