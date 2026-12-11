"""工作台 Linux 文案与字体栈静态合同测试。

检查 scam/ui/js/copy.js 与 scam/ui/assets/{tokens,base,layout}.css：
- 不再残留 Windows 误导词（任务栏托盘 / 重新安装 / Win11 / 工作站）与盘符示例；
- aboutLine 保持「语义摄像头 · Linux NVR 版」；
- CSS 字体栈以 Linux 常见字体（Noto Sans CJK SC）前置，微软字体不在栈首。
"""

from __future__ import annotations

import re

from tests.ui_assets import copy_flat, copy_module, read_ui_css


def test_copy_js_has_no_windows_misleading_terms():
    text = copy_module()
    matches = re.findall(r"任务栏托盘|重新安装|Win11|工作站|窗口菜单", text)
    assert matches == [], f"copy.js 仍包含不应出现的文案词：{matches}"


def test_copy_js_hints_name_real_quit_entry_and_no_window_menu():
    """退出值守提示必须给出 --quit 脚本入口，且不得声称有「窗口菜单」。

    托盘菜单只在系统托盘宿主存在时可用（以运行时为准），
    chrome_app/pywebview/GTK/Qt 窗口本身没有窗口菜单，
    所以这里同时要求脚本入口在场、误导口径不在场。
    """
    flat = copy_flat()
    for key in ("app.unavailableHint", "error.backendDownHint", "settings.restartNoApi"):
        hint = flat[key]
        assert "--quit" in hint, f"{key} 未给出 python -m scam.linux_shell --quit 入口：{hint}"
        assert "窗口菜单" not in hint, f"{key} 仍写「窗口菜单」：{hint}"


def test_copy_js_about_line_is_linux_nvr_edition():
    flat = copy_flat()
    assert flat["settings.aboutLine"] == "语义摄像头 · Linux NVR 版"


def test_copy_js_has_no_windows_drive_letter_examples():
    text = copy_module()
    matches = re.findall(r"[A-Za-z]:\\", text)
    assert matches == [], f"copy.js 仍包含 Windows 盘符路径示例：{matches}"


def test_tokens_css_places_noto_first_before_microsoft_fonts():
    css = read_ui_css("tokens.css")
    font_match = re.search(r"--font\s*:\s*([^;]+);", css)
    assert font_match is not None, "tokens.css 缺少 --font 声明"
    families = [item.strip() for item in font_match.group(1).split(",")]
    assert families[0] == "'Noto Sans CJK SC'"
    assert "Microsoft YaHei" not in families[0]
    assert "Segoe UI" not in families[0]

    mono_match = re.search(r"--mono\s*:\s*([^;]+);", css)
    assert mono_match is not None, "tokens.css 缺少 --mono 声明"
    mono_families = [item.strip() for item in mono_match.group(1).split(",")]
    assert mono_families[0] == "'Noto Sans Mono CJK SC'"
    assert "Cascadia" not in mono_families[0]
    assert "Consolas" not in mono_families[0]


def test_base_and_layout_css_do_not_lead_with_segoe_ui():
    for filename in ("base.css", "layout.css"):
        css = read_ui_css(filename)
        for decl in re.findall(r"font-family\s*:\s*([^;{}]+)", css):
            first = decl.split(",", 1)[0].strip()
            assert "Segoe UI" not in first, (
                f"{filename} 仍有 Segoe UI 位于 font-family 栈首：{decl!r}"
            )
            assert "Microsoft YaHei" not in first, (
                f"{filename} 仍有 Microsoft YaHei 位于 font-family 栈首：{decl!r}"
            )
