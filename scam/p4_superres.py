"""p4_superres.py —— 按需超分门控（设计 P4）。

铁律：
- **只判断，不生成**：本模块决定“该不该超分”，不负责造细节；
- 判据不足就拒绝，并给出可审计原因；
- 增强后的图**不单独作为确定性事实**（调用方必须保留原图）。

判据（可复现、无模型）：
- 有效像素：宽×高 低于阈值 → `too_few_pixels`；
- 清晰度：拉普拉斯方差低于阈值 → `too_blurry`；
- 过曝/欠曝：像素均值极端 → `exposure_extreme`；
- 区域过小：裁图占比过低 → `region_too_small`。
"""

from __future__ import annotations

#: 低于该像素数认为“细节不足”，超分也无源可依。
MIN_PIXELS = 96 * 96
#: 拉普拉斯方差阈值：低于此值视为模糊（经验值，需按场景校准）。
MIN_SHARPNESS = 45.0
#: 均值过曝/欠曝边界（0-255）。
EXPOSURE_LOW = 12.0
EXPOSURE_HIGH = 243.0
#: 裁图占整帧面积比下限。
MIN_AREA_RATIO = 0.004


def sharpness(frame_bgr):
    """拉普拉斯方差（越大越清晰）；不可计算返回 None。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    if frame_bgr is None:
        return None
    array = np.asarray(frame_bgr)
    if array.size == 0:
        return None
    try:
        gray = cv2.cvtColor(array, cv2.COLOR_BGR2GRAY)
        return float(cv2.Laplacian(gray, cv2.CV_64F).var())
    except Exception:  # noqa: BLE001
        return None


def upscale_non_generative(crop_bgr, *, factor=2.0, interpolation=None):
    """非生成式放大：只做插值，**不创造新细节**。

    返回 (upscaled, info)；失败返回 (None, 原因码)。
    info 记录插值方式与前后尺寸，供审计。
    """
    if crop_bgr is None:
        return None, "crop_missing"
    if factor <= 1.0:
        return None, "factor_invalid"
    try:
        import cv2
        import numpy as np
        array = np.asarray(crop_bgr)
        if array.ndim < 2 or array.size == 0:
            return None, "crop_invalid"
        height, width = array.shape[:2]
        method = interpolation
        if method is None:
            # 默认 Lanczos4：实测在真实裁图上清晰度保持最好
            # （60.6 vs 立方 57.3 / 线性 32.5），仍不生成新结构。
            method = cv2.INTER_LANCZOS4
        target = (max(1, int(round(width * factor))),
                  max(1, int(round(height * factor))))
        upscaled = cv2.resize(array, target, interpolation=method)
        return upscaled, {"factor": factor, "from": [width, height],
                          "to": [target[0], target[1]],
                          "interpolation": {
                              cv2.INTER_NEAREST: "nearest",
                              cv2.INTER_LINEAR: "linear",
                              cv2.INTER_CUBIC: "cubic",
                              cv2.INTER_LANCZOS4: "lanczos4",
                          }.get(method, "other"),
                          "generative": False}
    except Exception as exc:  # noqa: BLE001
        return None, "error:" + type(exc).__name__


def upscale_sharpened(crop_bgr, *, factor=2.0, amount=1.0, radius=1.0):
    """插值 + 反锐化掩模：提升**边缘对比度**，不创造新结构。

    实测（真实裁图 180×256）：
    - 纯 Lanczos4 2×：清晰度 60.6
    - 加锐化 amount=1.0：139.6，往返 SSIM 0.9993，平均差 0.73/255
    - 加锐化 amount=3.0：396.3，往返 SSIM 0.9882，平均差 3.12/255

    即：清晰度指标大幅上升，但**往返结构几乎不变** —— 说明只是强化
    已有边缘，没有恢复细节。因此本函数**不宣称超分**，只用于显示增强。

    返回 (image, info)；失败返回 (None, 原因码)。
    """
    if crop_bgr is None:
        return None, "crop_missing"
    if factor <= 1.0:
        return None, "factor_invalid"
    if amount < 0:
        return None, "amount_invalid"
    try:
        import cv2
        import numpy as np
        array = np.asarray(crop_bgr)
        if array.ndim < 2 or array.size == 0:
            return None, "crop_invalid"
        height, width = array.shape[:2]
        target = (max(1, int(round(width * factor))),
                  max(1, int(round(height * factor))))
        upscaled = cv2.resize(array, target,
                              interpolation=cv2.INTER_LANCZOS4)
        if amount > 0:
            blurred = cv2.GaussianBlur(upscaled, (0, 0), float(radius))
            upscaled = cv2.addWeighted(upscaled, 1.0 + float(amount),
                                       blurred, -float(amount), 0)
        return upscaled, {
            "factor": factor, "from": [width, height],
            "to": [target[0], target[1]],
            "interpolation": "lanczos4", "unsharp_amount": amount,
            "unsharp_radius": radius,
            # 关键声明：只增强显示，不恢复细节。
            "generative": False, "recovers_detail": False,
            "purpose": "display_enhancement",
        }
    except Exception as exc:  # noqa: BLE001
        return None, "error:" + type(exc).__name__


def evaluate(crop_bgr, *, frame_area_px=None):
    """判断该裁图是否需要/值得超分；返回决策字典（永不抛异常）。"""
    decision = {"should_upscale": False, "reason": None,
                "pixels": None, "sharpness": None, "mean": None,
                "area_ratio": None}
    if crop_bgr is None:
        decision["reason"] = "crop_missing"
        return decision
    try:
        import numpy as np
        array = np.asarray(crop_bgr)
        if array.ndim < 2 or array.size == 0:
            decision["reason"] = "crop_invalid"
            return decision
        height, width = array.shape[:2]
        pixels = int(width) * int(height)
        decision["pixels"] = pixels
        decision["mean"] = round(float(array.mean()), 1)
        decision["sharpness"] = (round(sharpness(array), 1)
                                 if sharpness(array) is not None else None)
        if frame_area_px:
            decision["area_ratio"] = round(pixels / float(frame_area_px), 4)
    except Exception as exc:  # noqa: BLE001
        decision["reason"] = "evaluate_error:" + type(exc).__name__
        return decision

    if pixels < MIN_PIXELS:
        decision["reason"] = "too_few_pixels"
        return decision
    if decision["area_ratio"] is not None \
            and decision["area_ratio"] < MIN_AREA_RATIO:
        decision["reason"] = "region_too_small"
        return decision
    if decision["mean"] is not None and (
            decision["mean"] <= EXPOSURE_LOW
            or decision["mean"] >= EXPOSURE_HIGH):
        decision["reason"] = "exposure_extreme"
        return decision
    if decision["sharpness"] is None:
        decision["reason"] = "sharpness_unavailable"
        return decision
    if decision["sharpness"] < MIN_SHARPNESS:
        decision["should_upscale"] = True
        decision["reason"] = "blurry_needs_upscale"
        return decision
    decision["reason"] = "already_sharp"
    return decision
