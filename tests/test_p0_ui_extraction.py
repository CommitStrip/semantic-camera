"""P0：界面拆为静态资源目录（入口页 + 模块化 JS），且必须能被安装包带上。

旧的断言是"页面文件足够大、内嵌整段脚本"；拆文件后改为**资源清单完整**：
入口页存在、必需资源齐全、服务端不再内嵌整页 HTML、打包脚本登记整个目录。
"""

from __future__ import annotations

from pathlib import Path

import scam.server as server
from scam import ui_assets
from tests.ui_assets import read_ui_html


def test_page_directory_exists_and_is_complete():
    manifest = ui_assets.manifest()
    assert manifest["complete"], ui_assets.missing_files()
    html = read_ui_html()
    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert "</html>" in html


def test_loader_reads_the_file_on_demand():
    """入口页按需读取：内容来自文件，而不是导入期固化的常量。"""
    loaded = server._load_index_html()
    assert loaded, "入口页读不到"
    assert "js/main.js" in loaded
    assert not hasattr(server, "_INDEX_HTML"), "不得再在模块层固化整页 HTML"


def test_fallback_is_minimal_but_valid():
    fallback = server._INDEX_HTML_FALLBACK
    assert fallback.lstrip().startswith("<!DOCTYPE html>")
    assert "</html>" in fallback
    # 回退页必须明确告知缺失，而不是静默空白。
    assert "缺失" in fallback


def test_loader_returns_none_when_file_missing(monkeypatch):
    import scam.ui_assets as assets

    monkeypatch.setattr(assets, "index_html", lambda: None)
    assert server._load_index_html() is None


def test_build_includes_whole_ui_directory():
    """构建脚本必须把整个 scam/ui 目录登记为数据文件，否则包里白屏。"""
    build = (Path(server.__file__).resolve().parents[1]
             / "packaging" / "build_win11.py")
    text = build.read_text(encoding="utf-8")
    assert "--add-data" in text
    assert 'REPO / "scam" / "ui"' in text, "必须登记整个 ui 目录"
    assert "workbench.html" not in text, "不再登记旧单文件页面"
    assert "scam/ui" in text
    assert "_missing_ui_assets" in text, "构建期要有资源清单校验"


def test_server_file_no_longer_embeds_huge_html():
    """server.py 不应再内嵌整页 HTML。"""
    source = Path(server.__file__).read_text(encoding="utf-8")
    assert "观察记录" not in source
    assert "EventSource" not in source
    assert "<!DOCTYPE html>" not in source.replace(
        server._INDEX_HTML_FALLBACK, ""), "完整页面仍内嵌在 server.py"
