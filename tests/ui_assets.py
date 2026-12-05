"""ui_assets.py —— 新界面（scam/ui 拆分为原生 ES Module）的测试读取助手。

为什么需要它：界面从「单文件内联脚本」改成「入口 HTML + 模块化 JS」后，
任何用 ``re.findall(r"<script>(.*?)</script>", html)`` 抠脚本的测试都会拿到
空列表。测试要么按模块读源码（本文件），要么按行为断言（states.js/copy.js
的单元断言，或浏览器渲染后的 DOM 文本）。

约定：
- 只读 ``scam/ui``；不修改任何文件；
- 路径用 POSIX 分隔符写法（``js/pages/home.js``），与仓库文档一致；
- 读不到文件直接抛 FileNotFoundError，让测试失败在"资源缺失"而不是
  在后面的断言里给出难懂的报错。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UI_ROOT = REPO / "scam" / "ui"

#: 页面模块（P0–P7）：每个页面一个 ES Module。
PAGE_MODULES = (
    "js/pages/home.js",
    "js/pages/events.js",
    "js/pages/playback.js",
    "js/pages/devices.js",
    "js/pages/device-add.js",
    "js/pages/settings.js",
    "js/pages/advanced.js",
    "js/pages/onboarding.js",
    "js/pages/setup.js",
)

#: 组件模块（列表见 ui-spec §2.7）。
COMPONENT_MODULES = (
    "js/components/nav-rail.js",
    "js/components/topbar.js",
    "js/components/search-box.js",
    "js/components/camera-tile.js",
    "js/components/event-row.js",
    "js/components/event-detail.js",
    "js/components/state-tag.js",
    "js/components/banner.js",
    "js/components/empty-state.js",
    "js/components/timeline.js",
    "js/components/drawer.js",
    "js/components/dialog.js",
    "js/components/toast.js",
)

#: 核心模块（路由、接口、状态、词表、格式化、主题、DOM 助手）。
CORE_MODULES = (
    "js/main.js",
    "js/router.js",
    "js/api.js",
    "js/store.js",
    "js/copy.js",
    "js/lib/states.js",
    "js/lib/format.js",
    "js/lib/dom.js",
    "js/lib/theme.js",
    "js/lib/cameras.js",
    "js/lib/datadir.js",
)


def read_ui(path: str) -> str:
    """按相对路径读界面文件（POSIX 写法）。"""
    target = UI_ROOT / path.replace("/", os.sep)
    return target.read_text(encoding="utf-8")


def read_ui_html() -> str:
    return read_ui("index.html")


def read_ui_js(path: str) -> str:
    """读一个模块；``js/pages/home.js`` 或 ``pages/home.js`` 都接受。"""
    relative = path.replace("\\", "/")
    if relative.startswith("js/"):
        relative = relative[3:]
    return read_ui("js/" + relative)


def read_ui_css(name: str) -> str:
    return read_ui("assets/" + name)


def iter_ui_files():
    """界面目录下全部文件（POSIX 相对路径，按字典序）。"""
    found = []
    for base, _dirs, names in os.walk(UI_ROOT):
        for name in names:
            full = Path(base) / name
            found.append(full.relative_to(UI_ROOT).as_posix())
    return sorted(found)


def all_ui_text() -> str:
    """全部界面源码拼在一起（静态反泄漏检查用）。"""
    parts = []
    for relative in iter_ui_files():
        if relative.endswith((".html", ".js", ".css", ".svg")):
            parts.append(read_ui(relative))
    return "\n".join(parts)


def all_page_text() -> str:
    """入口页 + 全部 JS 模块（不含 CSS 与图标表）。"""
    parts = [read_ui_html()]
    for relative in CORE_MODULES + COMPONENT_MODULES + PAGE_MODULES:
        parts.append(read_ui(relative))
    return "\n".join(parts)


def module_names() -> list[str]:
    return list(CORE_MODULES + COMPONENT_MODULES + PAGE_MODULES)


def index_asset_refs() -> list[str]:
    """入口页引用的本地资源（含 ``?v=`` 版本号）。"""
    html = read_ui_html()
    return re.findall(r'(?:href|src)="([^"]+)"', html)


def copy_module():
    """copy.js 的文本（词表断言用；不执行 JS）。"""
    return read_ui("js/copy.js")


def copy_values() -> dict:
    """把 copy.js 里的 ``COPY = {...}`` 解析成嵌套字典（文本解析，不执行 JS）。

    词表是纯字面量对象（键: '字符串'，缩进表达层级），所以按行解析足够；
    这样测试读到的就是界面真正会用的那一份文案，而不是另抄一份。
    解析不了的行直接跳过，不做猜测——漏掉的词条会被反泄漏/完整性测试抓到。
    """
    text = copy_module()
    start = text.index("export const COPY =") + len("export const COPY =")
    end = text.index("\n};", start)
    body = text[start:end].splitlines()
    root: dict = {}
    stack = [(-1, root)]
    entry = re.compile(r"^(\s*)(?:'([^']+)'|([A-Za-z0-9_]+))\s*:\s*(.*)$")
    for line in body:
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        match = entry.match(line)
        if not match:
            continue
        indent, quoted_key, bare_key, rest = match.groups()
        key = quoted_key or bare_key
        depth = len(indent)
        while stack and stack[-1][0] >= depth:
            stack.pop()
        parent = stack[-1][1] if stack else root
        rest = rest.strip()
        if rest.startswith("{"):
            child: dict = {}
            parent[key] = child
            stack.append((depth, child))
            continue
        if rest.startswith("'"):
            value = _unescape(rest[1:].split("'", 1)[0])
            parent[key] = value
        elif rest.startswith('"'):
            value = _unescape(rest[1:].split('"', 1)[0])
            parent[key] = value
    return root


def _unescape(text: str) -> str:
    return (text.replace("\\'", "'").replace('\\"', '"')
            .replace("\\n", "\n").replace("\\\\", "\\"))


def copy_flat() -> dict:
    """扁平化词表：``{'home.liveTitle': '实时画面', ...}``。"""
    flat: dict = {}

    def walk(node, prefix):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                walk(value, path)
            else:
                flat[path] = value

    walk(copy_values(), "")
    return flat


def fenced_block(text: str, marker: str) -> str:
    """取 ``/* marker:BEGIN */ ... /* marker:END */`` 之间的内容。"""
    begin = "/* %s:BEGIN */" % marker
    finish = "/* %s:END */" % marker
    start = text.index(begin) + len(begin)
    return text[start:text.index(finish, start)]


def tags_in(text: str) -> list[str]:
    """页面上出现的中文文案片段（给反泄漏测试做逐条定位）。"""
    return re.findall(r"[\u4e00-\u9fff][\u4e00-\u9fff，。、；：？！「」（）·…0-9A-Za-z]*",
                      text)
