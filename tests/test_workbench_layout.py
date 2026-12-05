# -*- coding: utf-8 -*-
"""布局静态合同：左侧导航、顶栏、内容区、弹层尺寸、窄屏退化。

锁定 ui-spec §1.1/§1.3/§2.7 已定稿的结构事实：

1. 导航栏固定 5 项（首页/事件/回放/设备 + 底部设置），**不放「高级」**；
2. 高级页入口三处：设置二级导航底部的「高级 ›」、顶栏状态胶囊里的
   「运行详情」、Ctrl+Shift+D（另外保留直达 URL）；
3. 顶栏 = 页面标题（高级页为面包屑）+ 一句话搜索 + 状态胶囊 + 通知；
4. 抽屉 480、对话框 820、内容区左上角 12px 圆角；
5. 宽度 < 1280 时事件页双栏退化为抽屉。
"""
from __future__ import annotations

from tests.ui_assets import read_ui_css, read_ui_js, read_ui_html


def test_nav_rail_has_five_items_and_no_advanced():
    rail = read_ui_js("components/nav-rail.js")
    for key in ("home", "events", "playback", "devices"):
        assert key in rail
    assert "BOTTOM" in rail and "settings" in rail
    assert "'#/advanced" not in rail, "导航栏不得放高级页入口"
    css = read_ui_css("layout.css")
    assert "--rail-w" in read_ui_css("tokens.css")
    assert ".rail a.on::before" in css, "选中态要有左侧指示条"


def test_advanced_entry_points_exist():
    settings = read_ui_js("pages/settings.js")
    topbar = read_ui_js("components/topbar.js")
    main = read_ui_js("main.js")
    copy = read_ui_js("copy.js")

    # 主入口：设置二级导航最底部、分隔线下的「高级 ›」
    assert "settings-advanced" in settings
    assert "#/advanced/status" in settings
    # 排障入口：状态胶囊弹层里的「运行详情」
    assert "run-details" in topbar or "advanced/navStatus" in topbar
    # 快捷键
    assert "Ctrl+Shift+D" in copy
    assert "ctrlKey" in main or "shiftKey" in main or "keydown" in main
    # 直达 URL 由路由支持
    assert "advanced" in read_ui_js("router.js") or "advanced" in main


def test_topbar_has_title_search_status_and_bell():
    """顶栏是三列：标题 / 搜索 / 状态胶囊 + 通知。

    高级页与设置页共用同一顶栏（同一个壳），不再在高级页换成
    「设置 › 高级」面包屑——层级由侧栏选中态与内容区标签表达。
    所以这里不再断言 crumb，改为锁「两个页面用同一个标题来源」。
    """
    topbar = read_ui_js("components/topbar.js")
    for marker in ("searchBox", "statusPill", "icon('bell')",
                   "page-title"):
        assert marker in topbar, marker
    # 高级页不再单独走面包屑分支：TITLES 里有 advanced 项即同一标题来源。
    assert "advanced:" in topbar
    assert "crumb" not in topbar


def test_overlay_and_layout_dimensions_match_spec():
    layout = read_ui_css("layout.css")
    assert "width:480px" in layout, "抽屉宽 480"
    assert "width:820px" in layout, "对话框宽 820"
    assert "border-top-left-radius:var(--r-xl)" in layout
    assert "@media (max-width:1279px)" in layout, "窄屏退化断点"


def test_content_area_padding_and_no_page_footer():
    layout = read_ui_css("layout.css")
    assert ".content{flex:1;min-height:0;padding:20px 24px" in layout
    html = read_ui_html()
    assert "<footer" not in html, "桌面客户端不做网页式页脚"
