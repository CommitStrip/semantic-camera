# -*- coding: utf-8 -*-
"""资源清单、主题与可访问性的静态合同。

拆文件后最怕的不是"某一行文案变了"，而是"装进包里少了一个模块"或
"浅色主题只覆盖了一半变量"。本文件守住这两类结构问题：

1. 资源清单完整（入口页 + 4 个 CSS + 图标 sprite + 全部 JS 模块）；
2. 深浅两套设计令牌键集一致（缺一个就会在浅色下露底）；
3. 中性审美：不加磨砂/没有装饰性渐变；尊重减少动效；焦点可见；
4. 图标只走本地 sprite（不引 CDN、不用 emoji）。
"""
from __future__ import annotations

import re

from scam import ui_assets
from tests.ui_assets import (
    COMPONENT_MODULES, CORE_MODULES, PAGE_MODULES, all_ui_text, iter_ui_files,
    read_ui, read_ui_css, read_ui_html,
)

TOKEN_BLOCK = re.compile(r"--([a-z0-9-]+)\s*:")


def test_asset_manifest_is_complete():
    manifest = ui_assets.manifest()
    assert manifest["complete"], manifest["files"]
    missing = ui_assets.missing_files()
    assert missing == []


def test_every_module_and_asset_exists_and_is_non_empty():
    for relative in CORE_MODULES + COMPONENT_MODULES + PAGE_MODULES:
        text = read_ui(relative)
        assert text.strip(), f"{relative} 是空文件"
    for name in ("tokens.css", "base.css", "layout.css", "pages.css",
                 "icons.svg"):
        assert read_ui("assets/" + name).strip(), name
    files = iter_ui_files()
    assert "index.html" in files


def test_dark_and_light_token_sets_are_identical():
    css = read_ui_css("tokens.css")
    dark, rest = css.split(':root[data-theme="light"]', 1)
    dark_keys = set(TOKEN_BLOCK.findall(dark))
    light_keys = set(TOKEN_BLOCK.findall(rest))
    assert dark_keys, "深色令牌缺失"
    # 颜色类令牌必须两套都有；尺寸/字体等结构令牌继承即可。
    color_prefixes = ("bg-", "surface", "stroke", "text-", "accent", "ok",
                      "warn", "danger", "info", "neutral", "shadow", "scrim")
    color_dark = {key for key in dark_keys
                  if key.startswith(color_prefixes)}
    color_light = {key for key in light_keys
                   if key.startswith(color_prefixes)}
    assert color_dark == color_light, (color_dark - color_light,
                                       color_light - color_dark)


def test_follow_system_theme_is_the_default_and_reacts_live():
    theme = read_ui_js_theme()
    assert "prefers-color-scheme: light" in theme
    assert "'system'" in theme and "matchMedia" in theme
    assert "addEventListener('change'" in theme
    assert "scam.ui.theme" in theme
    # 入口页要有首帧防闪：先按系统配色写 data-theme，再由模块接管。
    html = read_ui_html()
    assert "prefers-color-scheme: light" in html


def read_ui_js_theme():
    return read_ui("js/lib/theme.js")


def test_neutral_style_and_reduced_motion():
    base = read_ui_css("base.css")
    layout = read_ui_css("layout.css")
    tokens = read_ui_css("tokens.css")
    assert "backdrop-filter" not in all_ui_text(), "不用磨砂"
    # 卡片/按钮/标签不使用装饰性渐变（画面占位的斜纹属于设计本身）。
    for name, css in (("base.css", base), ("layout.css", layout),
                      ("pages.css", read_ui_css("pages.css"))):
        for selector in ("card", "btn", "chip", "tag"):
            match = re.search(r"\.%s(?:[.\s:,{][^}]*)\{([^}]*)\}" % selector, css)
            if match:
                assert "gradient" not in match.group(1), (name, selector)
    assert "prefers-reduced-motion:reduce" in base
    assert ":focus-visible" in base


def test_icons_are_local_sprite_not_cdn_or_emoji():
    sprite = read_ui("assets/icons.svg")
    assert "<symbol id=\"i-" in sprite
    assert "lucide" in sprite.lower() or "ISC" in sprite
    pages = all_ui_text()
    assert "cdn." not in pages and "unpkg" not in pages and "jsdelivr" not in pages
    assert "font-awesome" not in pages
    # 图标只用 <svg><use href="#i-…"/>；不允许 emoji 当图标。
    emoji = re.findall(r"[\U0001F300-\U0001FAFF]", pages)
    assert not emoji, emoji[:5]


def test_every_icon_reference_exists_in_sprite():
    sprite = read_ui("assets/icons.svg")
    names = set(re.findall(r'id="i-([a-z0-9-]+)"', sprite))
    used = set()
    for relative in CORE_MODULES + COMPONENT_MODULES + PAGE_MODULES:
        used.update(re.findall(r"\bicon\(\s*'([a-z0-9-]+)'",
                                read_ui(relative)))
    missing = sorted(used - names)
    assert not missing, f"图标 sprite 缺少：{missing}"
