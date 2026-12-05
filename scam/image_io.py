"""image_io.py —— 支持非 ASCII 路径的图片读写。

为什么需要：OpenCV 的 imwrite/imread 在 Windows 上走 ANSI 接口，
**路径里有中文时直接失败**（imwrite 返回 False 且不落盘，imread 返回 None，
两者都不抛异常）。本项目实测部署在含中文的目录下，
结果就是证据帧永远存不下来、回看永远是空的，而日志里只有一句 write_failed。

这里统一改成：编码/解码用 cv2，文件读写用 Python 的 open —— 绕开 ANSI 限制。
"""

from __future__ import annotations

import os


def _cv2():
    import cv2

    return cv2


def _encode_params(quality=None, params=None):
    cv2 = _cv2()
    if params is not None:
        return list(params)
    if quality is None:
        return []
    return [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]


def imwrite(path, image, params=None, *, quality=None):
    """写图片，支持中文等非 ASCII 路径。成功返回 True。

    失败返回 False（与 cv2.imwrite 的返回语义一致），不抛异常——
    调用方本来就在处理“证据降级”，这里保持一致。
    """
    if image is None:
        return False
    cv2 = _cv2()
    suffix = os.path.splitext(str(path))[1] or ".jpg"
    try:
        ok, buffer = cv2.imencode(suffix, image,
                                  _encode_params(quality, params))
    except Exception:  # noqa: BLE001 - 编码失败按写失败处理
        return False
    if not ok:
        return False
    try:
        from .platform import write_bytes_atomic
        write_bytes_atomic(path, buffer.tobytes())
    except OSError:
        return False
    return True


def imread(path, flags=None):
    """读图片，支持非 ASCII 路径。失败返回 None（与 cv2.imread 一致）。"""
    cv2 = _cv2()
    if flags is None:
        flags = cv2.IMREAD_COLOR
    try:
        from .platform import to_long_path
        with open(to_long_path(path), "rb") as handle:
            payload = handle.read()
    except OSError:
        return None
    if not payload:
        return None
    try:
        import numpy as np

        data = np.frombuffer(payload, dtype=np.uint8)
        return cv2.imdecode(data, flags)
    except Exception:  # noqa: BLE001
        return None
