"""新界面仍守住的诚实性约束（不依赖浏览器）。

旧文件用 Playwright 验收单文件 ``workbench.html`` 的理解摘要、历史、空态与
窄屏渲染。旧页面退场后，这些 DOM 入口（``_INDEX_HTML``、全局刷新函数）都
不存在了；这里改为直接检查新模块与词表，锁住同样的产品约束：

1. 失败 / 过期 / 离线 / 空态是四种不同的说法，不能互相冒充；「读不到」
   也不能被说成「没有」；
2. 事件详情只使用后端给出的证据地址，不在前端拼路径；
3. 列表请求失败必须报错（toast），不能悄悄当成干净的空列表。
"""
from __future__ import annotations

from tests.ui_assets import copy_flat, read_ui_js


def test_failure_stale_offline_and_empty_read_differently():
    states = read_ui_js("lib/states.js")
    flat = copy_flat()

    assert "failed: { label: 'state.event.failed'" in states
    assert "offline: { tone: 'danger', label: 'state.camera.offline' }" in states

    labels = {
        "failed": flat["state.event.failed"],
        "stale": flat["error.stale"],
        "offline": flat["state.camera.offline"],
        "empty": flat["events.emptyAll"],
    }
    assert len(set(labels.values())) == 4, labels
    assert "失败" in labels["failed"]
    assert "更新失败" in labels["stale"]
    assert "分钟前" in labels["stale"]
    assert "未连接" in labels["offline"]
    assert "没有" in labels["empty"]

    # 「读不到」是读取失败，不是「没有内容」；空态也不得声称读取失败。
    unreadable = flat["common.unavailable"]
    assert unreadable == "暂时读不到"
    assert unreadable not in labels.values()
    read_failed = flat["error.unreadable"]
    assert read_failed == "读取失败"
    assert read_failed not in labels.values()
    assert read_failed != unreadable
    assert "读不到" not in labels["empty"]
    assert "没有" not in labels["stale"]


def test_event_detail_uses_only_backend_evidence_urls():
    detail = read_ui_js("components/event-detail.js")
    api = read_ui_js("api.js")

    # 关键画面地址原样取后端的 content_url；没有证据就给占位说明。
    assert "first.content_url" in detail
    assert "frame.content_url" in detail
    assert "src: first.content_url" in detail
    assert "href: first.content_url" in detail
    assert "/api/" not in detail, "详情组件不得自己拼证据地址"

    # api.js 的便利函数也只透传后端字段，不构造 URL。
    assert "evidenceUrl" in api
    assert "return item.content_url || item.contentUrl || item.url || null" \
        in api


def test_events_page_reports_list_failure_instead_of_silent_empty():
    events = read_ui_js("pages/events.js")
    load_page = events[
        events.index("async function loadPage"):
        events.index("async function selectEvent")]
    catch = load_page[load_page.index("} catch (error) {"):]

    assert "toast(" in catch
    assert "t('error.unreadable')" in catch
    assert "{ tone: 'danger' }" in catch
    # 失败不能用「还没有任何事件」来收场，也不能只画一个空态。
    assert "events.emptyAll" not in catch
    assert "emptyState" not in catch
