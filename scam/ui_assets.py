"""ui_assets.py —— 前端静态资源（scam/ui 目录）的读取、哈希与目录清单。

边界：
- 只读 ``scam/ui`` 目录内的文件；任何解析后落到目录外的路径一律拒绝
  （路径穿越、绝对路径、符号链接逃逸）；
- 入口页面按需读取，不把整页 HTML 内嵌进 server.py；
- 入口 HTML 里引用的本地资源自动追加 ``?v=<文件指纹>``，便于浏览器
  区分版本（服务端同时给 ``Cache-Control: no-store``，双重保险）；
- 文件名到 MIME 的映射是固定表，未知扩展名一律 ``application/octet-stream``。

为什么资源指纹要按"内容 + 大小"算：PyInstaller 打包后 mtime 会变，
只按 mtime 会让同一份资源在不同安装里拿到不同指纹，缓存判断失效。
"""

from __future__ import annotations

import hashlib
import os
import re
import threading

#: 入口页面相对路径（相对 ui 根）。
INDEX_NAME = "index.html"

#: 构建期与运行期共用的必需资源清单：缺任一即视为资源不完整。
REQUIRED_FILES = (
    "index.html",
    "assets/tokens.css",
    "assets/base.css",
    "assets/layout.css",
    "assets/pages.css",
    "assets/icons.svg",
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
    "js/pages/setup.js",
)

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}

_REF_RE = re.compile(r'(?:href|src)="([^"?#]+)"')
_cache_lock = threading.Lock()
_index_cache = {"key": None, "body": None}


def ui_root():
    """返回前端资源根目录；打包后指向 ``_MEIPASS/scam/ui``。"""
    import sys
    frozen = getattr(sys, "_MEIPASS", None)
    candidates = []
    if frozen:
        candidates.append(os.path.join(frozen, "scam", "ui"))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "ui"))
    for candidate in candidates:
        if os.path.isdir(candidate):
            return candidate
    return candidates[-1]


def _within(root, path):
    root_abs = os.path.abspath(root)
    full = os.path.abspath(os.path.join(root_abs, path))
    return full == root_abs or full.startswith(root_abs + os.sep)


def resolve(relative):
    """相对路径 → 绝对路径；越界或不存在返回 None。"""
    text = str(relative or "").replace("\\", "/").strip("/")
    if not text or text.startswith("../") or "\x00" in text:
        return None
    root = ui_root()
    if not _within(root, text):
        return None
    full = os.path.abspath(os.path.join(root, text))
    if not os.path.isfile(full):
        return None
    # 符号链接逃逸：解析后的真实路径仍须在根内。
    if not _within(os.path.realpath(root), os.path.realpath(full)):
        return None
    return full


def mime_for(name):
    return MIME_TYPES.get(os.path.splitext(str(name))[1].lower(),
                          "application/octet-stream")


def fingerprint(full_path):
    """按内容 + 大小算短指纹；读不到内容时退回空串（不加版本号）。"""
    try:
        digest = hashlib.sha256()
        with open(full_path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 16), b""):
                digest.update(block)
        return digest.hexdigest()[:10]
    except OSError:
        return ""


def read_bytes(relative):
    full = resolve(relative)
    if full is None:
        return None, None
    try:
        with open(full, "rb") as handle:
            return handle.read(), full
    except OSError:
        return None, None


def _versioned(relative):
    full = resolve(relative)
    if full is None:
        return None
    stamp = fingerprint(full)
    return "%s?v=%s" % (relative, stamp) if stamp else relative


def index_html():
    """入口 HTML：读文件并按内容指纹给本地资源加版本号（带 mtime 缓存）。"""
    full = resolve(INDEX_NAME)
    if full is None:
        return None
    try:
        stat = os.stat(full)
    except OSError:
        return None
    key = (full, stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        if _index_cache["key"] == key:
            return _index_cache["body"]
    try:
        with open(full, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return None

    def replace(match):
        target = match.group(1)
        if not target or target.startswith(("http:", "https:", "//", "data:", "#")):
            return match.group(0)
        trimmed = target.lstrip("./").lstrip("/")
        versioned = _versioned(trimmed)
        if versioned is None:
            return match.group(0)
        return 'href="%s"' % versioned if match.group(0).startswith("href=") \
            else 'src="%s"' % versioned

    body = _REF_RE.sub(replace, text)
    with _cache_lock:
        _index_cache["key"] = key
        _index_cache["body"] = body
    return body


def static_path(url_path):
    """请求路径 → 相对资源路径；不是静态资源时返回 None。"""
    path = str(url_path or "")
    for prefix in ("/ui/", "/ui"):
        if path.startswith(prefix):
            rest = path[len(prefix):].lstrip("/")
            return rest or INDEX_NAME
    for prefix in ("/assets/", "/js/"):
        if path.startswith(prefix):
            return path.lstrip("/")
    if path in ("/icons.svg", "/favicon.svg"):
        return "assets" + path
    return None


def manifest():
    """资源清单：构建期校验与测试共用。"""
    root = ui_root()
    items = []
    for relative in REQUIRED_FILES:
        full = os.path.join(root, relative)
        items.append({
            "path": relative,
            "exists": os.path.isfile(full),
            "size": (os.path.getsize(full) if os.path.isfile(full) else 0),
            "fingerprint": (fingerprint(full) if os.path.isfile(full) else ""),
        })
    return {"root": root, "files": items,
            "complete": all(item["exists"] for item in items)}


def missing_files():
    return [item["path"] for item in manifest()["files"] if not item["exists"]]
