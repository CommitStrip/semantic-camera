"""blob_store.py —— 证据文件按内容哈希存放（一份内容只落盘一次）。

监控一直在录，同一画面会被多个事件、多个对象反复引用。此前每个事件/
对象各写一份 JPEG，实测 3361 张证据图里只有约 304 种不同内容。这里改成：

    <证据根>/blobs/<sha256 前两位>/<sha256>.jpg

- 文件名就是内容的 sha256：相同内容天然只有一份，引用方只存路径；
- 写入走"临时文件 + 原子改名"，目标已存在即视为已落盘（不覆盖、不重写）；
- 是否删除某个文件由引用方核对"已无任何引用"后决定，本模块不做删除判断。
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid

BLOB_DIR = "blobs"
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


def blob_relpath(sha256, ext=".jpg"):
    """证据根内的相对路径（正斜杠，跨平台一致）。"""
    sha256 = str(sha256).lower()
    if not _SHA_RE.match(sha256):
        raise ValueError("blob 名必须是 64 位十六进制 sha256")
    if not _EXT_RE.match(ext):
        raise ValueError("blob 扩展名非法: %r" % (ext,))
    return "%s/%s/%s%s" % (BLOB_DIR, sha256[:2], sha256, ext)


def is_blob_path(relative_path):
    """相对路径是否指向内容哈希区（旧版按事件/对象命名的路径返回 False）。"""
    text = str(relative_path or "").replace("\\", "/")
    parts = text.split("/")
    try:
        index = parts.index(BLOB_DIR)
    except ValueError:
        return False
    tail = parts[index + 1:]
    if len(tail) != 2:
        return False
    stem = tail[1].split(".", 1)[0]
    return bool(_SHA_RE.match(stem)) and tail[0] == stem[:2]


def encode_jpeg(frame_bgr, quality=90):
    """BGR 帧 → JPEG 字节；失败返回 None（不抛异常）。"""
    if frame_bgr is None:
        return None
    try:
        import cv2
        ok, buffer = cv2.imencode(
            ".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    except Exception:  # noqa: BLE001
        return None
    if not ok:
        return None
    return buffer.tobytes()


def put_blob(evidence_root, content, *, ext=".jpg"):
    """把内容写入哈希区；返回 (sha256, 根内相对路径, 本次是否新写)。

    目标已存在且大小一致：不再写（去重）。已存在但大小不符（半截文件、
    被外部改动）：按内容重写一次，保证文件与名字一致。
    """
    from .platform import to_long_path, write_bytes_atomic
    if not isinstance(content, (bytes, bytearray)) or not content:
        raise ValueError("blob 内容必须是非空字节")
    content = bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    relative = blob_relpath(digest, ext)
    target = os.path.join(os.path.abspath(evidence_root),
                          *relative.split("/"))
    long_target = to_long_path(target)
    try:
        if os.path.getsize(long_target) == len(content):
            return digest, relative, False
    except OSError:
        pass
    write_bytes_atomic(target, content)
    return digest, relative, True


def read_verified(path, sha256):
    """读文件并核对哈希；不符或缺失返回 (状态, None)，成功返回 ("ok", 字节)。"""
    from .platform import to_long_path
    try:
        with open(to_long_path(path), "rb") as handle:
            content = handle.read()
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "corrupt", None
    if sha256 and hashlib.sha256(content).hexdigest() != sha256:
        return "corrupt", None
    return "ok", content
