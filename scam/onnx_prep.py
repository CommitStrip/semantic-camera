"""onnx_prep.py —— 检测器共用的预处理与逆变换。

为什么抽出来：各检测器适配器原本各自实现了一遍 letterbox，
参数一样（补边 114）、逆变换也各写一遍。改一处漏两处只是时间问题。

这里只做**纯几何与张量布局**，不碰任何模型语义：谁用什么归一化由调用方决定。
"""

from __future__ import annotations

import numpy as np

#: 补边灰度值：YOLO 系与 MMDeploy 都用 114，三处实现原本都是这个值。
PAD = 114

#: ImageNet 均值/方差（RGB 顺序；MMDeploy 系检测器用这套）。
IMAGENET_MEAN = np.array([103.53, 116.28, 123.675], np.float32).reshape(1, 3, 1, 1)
IMAGENET_STD = np.array([57.375, 57.12, 58.395], np.float32).reshape(1, 3, 1, 1)


def letterbox_bgr(frame_bgr, size, pad=PAD):
    """等比缩放并居中补边到 size×size。

    返回 (canvas_bgr, scale, left, top)；逆变换要用后三个数。
    """
    import cv2

    height, width = frame_bgr.shape[:2]
    scale = min(size / float(width), size / float(height))
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    canvas = np.full((size, size, 3), pad, np.uint8)
    top = (size - new_h) // 2
    left = (size - new_w) // 2
    canvas[top:top + new_h, left:left + new_w] = cv2.resize(
        frame_bgr, (new_w, new_h))
    return canvas, scale, left, top


def to_blob(canvas_bgr, *, rgb=False, normalize="none"):
    """转成 [1,3,H,W] float32。

    normalize:
      "none"     —— 原样 0..255（YOLOX 用）
      "unit"     —— /255（Ultralytics 导出用）
      "imagenet" —— 减均值除方差（MMDeploy 检测器用）
    """
    image = canvas_bgr[:, :, ::-1] if rgb else canvas_bgr
    blob = image.astype(np.float32).transpose(2, 0, 1)[None]
    if normalize == "unit":
        blob = blob / 255.0
    elif normalize == "imagenet":
        blob = (blob - IMAGENET_MEAN) / IMAGENET_STD
    elif normalize != "none":
        raise ValueError("未知归一化方式: %r" % (normalize,))
    return np.ascontiguousarray(blob, dtype=np.float32)


def unletterbox(box, scale, left, top):
    """把输入尺度上的 (x1,y1,x2,y2) 还原到原图坐标。"""
    x1, y1, x2, y2 = box
    return ((float(x1) - left) / scale, (float(y1) - top) / scale,
            (float(x2) - left) / scale, (float(y2) - top) / scale)


def clip_normalise(box, width, height):
    """裁到画面内并归一化到 0..1；退化框返回 None（调用方丢弃）。"""
    x1, y1, x2, y2 = box
    x1 = max(0.0, min(float(x1), width))
    x2 = max(0.0, min(float(x2), width))
    y1 = max(0.0, min(float(y1), height))
    y2 = max(0.0, min(float(y2), height))
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1 / width, y1 / height,
            (x2 - x1) / width, (y2 - y1) / height]
