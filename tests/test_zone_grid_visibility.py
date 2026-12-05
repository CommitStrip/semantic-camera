"""关注区域的入口已从旧圈选面板移到设备详情。

旧界面用 ``body:has(#zone-settings[open])`` 把网格可见性绑在面板展开状态上；
新界面不再有常驻圈选面板：设备详情里有「关注区域」入口，网格在对话框里编辑，
提醒规则只做说明，不再承担画区域。
"""

from __future__ import annotations

from tests.ui_assets import all_ui_text, copy_flat, read_ui_js


def test_devices_page_has_zone_editor():
    """设备详情提供关注区域入口，网格读写仍走后端 /api/zones。"""
    page = read_ui_js("pages/devices.js")
    api = read_ui_js("api.js")
    assert "'data-testid': 'device-zones'" in page
    assert "zoneEditor(cameraId)" in page
    assert "'data-testid': 'zone-grid'" in page
    assert "api.zones(cameraId)" in page
    assert "api.saveZones({ camera: cameraId, zones })" in page
    assert ("zones: (camera) => request(`/api/zones/${encodeURIComponent(camera)}`)"
            in api)


def test_rules_point_zone_editing_to_device_detail():
    """提醒规则不再画区域：词表明确写「关注区域在设备详情里画」。"""
    settings = read_ui_js("pages/settings.js")
    devices = read_ui_js("pages/devices.js")
    copy = copy_flat()
    assert copy["settings.ruleZoneHint"] == "关注区域在设备详情里画。"
    assert copy["devices.detailZones"] == "关注区域"
    assert (copy["devices.detailZonesHint"]
            == "在设备详情里可以画关注区域；规则默认不需要。")
    # 设备详情真的使用了这条说明；规则页只负责规则本身。
    assert "t('devices.detailZonesHint')" in devices
    assert "t('settings.rulesIntro')" in settings
    assert "zone-settings" not in settings
    assert "zone-grid" not in settings

    # 旧选择器随圈选面板退场。
    ui = all_ui_text()
    assert "zone-settings[open]" not in ui
    assert "#editing-indicator" not in ui
