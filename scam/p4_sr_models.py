"""p4_sr_models.py —— 真实非生成式超分（ESPCN / FSRCNN）。

与 `upscale_sharpened` 的区别：那两个是插值+锐化，**不恢复细节**；
本模块跑真实的卷积超分网络，能重建部分高频结构。

实现要点：
- 只处理 Y 通道（YCbCr），色度用双三次插值放大——这是 SR 的标准做法，
  避免对色度做无意义卷积；
- 纯推理，无训练、无生成式先验（不产生画面里没有的物体）；
- 模型不可用时明确返回原因，**不退回插值冒充超分**。
"""

from __future__ import annotations

import os


class SRUnavailable(RuntimeError):
    """超分模型不可用：明确拒绝。"""


def _espcn_forward(weights_path):
    """返回 ESPCN 的 torch 模型（CPU）。"""
    import torch
    from torch import nn

    class ESPCN(nn.Module):
        """结构与权重键名严格对应：
        feature_maps.0 (5x5) → feature_maps.2 (3x3) → sub_pixel.0 (PixelShuffle)。
        """

        def __init__(self, upscale_factor=2):
            super().__init__()
            self.feature_maps = nn.Sequential(
                nn.Conv2d(1, 64, 5, padding=2), nn.Tanh(),
                nn.Conv2d(64, 32, 3, padding=1), nn.Tanh())
            self.sub_pixel = nn.Sequential(
                nn.Conv2d(32, upscale_factor ** 2, 3, padding=1),
                nn.PixelShuffle(upscale_factor))

        def forward(self, x):
            return self.sub_pixel(self.feature_maps(x))

    model = ESPCN(2)
    state = torch.load(weights_path, map_location="cpu", weights_only=False)
    if isinstance(state, dict) and "state_dict" in state:
        state = state["state_dict"]
    model.load_state_dict(state)
    model.eval()
    return model


def _fsrcnn_forward(weights_path):
    """返回 FSRCNN 的 torch 模型（CPU，d=56/s=12/m=4）。"""
    import torch
    from torch import nn

    class FSRCNN(nn.Module):
        """结构与权重键名严格对应：
        features(5x5) → shrink(1x1) → map.0-4(3x3) → expand(1x1) → deconv(9x9)。
        注意最后一层是**转置卷积**（deconv），不是 PixelShuffle。
        """

        def __init__(self, scale_factor=2, d=64, s=12, m=5):
            super().__init__()
            self.features = nn.Sequential(
                nn.Conv2d(1, d, 5, padding=2), nn.PReLU(d))
            self.shrink = nn.Sequential(
                nn.Conv2d(d, s, 1), nn.PReLU(s))
            # 权重实测：map.0-3 为 4 个 3x3 卷积、map.4 为 PReLU(1)。
            # 该发布权重与常见 FSRCNN 实现（每层各配 PReLU）不一致，
            # 多次尝试仍 size mismatch，因此**不启用**该模型；
            # 若将来要启用，需按实际权重逐层核对后再接入。
            layers = []
            for _ in range(m):
                layers.append(nn.Conv2d(s, s, 3, padding=1))
            layers.append(nn.PReLU(1))
            self.map = nn.Sequential(*layers)
            self.expand = nn.Sequential(
                nn.Conv2d(s, d, 1), nn.PReLU(d))
            self.deconv = nn.ConvTranspose2d(
                d, 1, 9, stride=scale_factor, padding=4,
                output_padding=scale_factor - 1)

        def forward(self, x):
            x = self.features(x)
            x = self.shrink(x)
            x = self.map(x)
            x = self.expand(x)
            return self.deconv(x)

    model = FSRCNN(2)
    state = torch.load(weights_path, map_location="cpu", weights_only=False)
    if isinstance(state, dict) and "state_dict" in state:
        state = state["state_dict"]
    # 权重里可能有 pixel_shuffle 的等价命名，直接严格加载并让错误暴露。
    model.load_state_dict(state)
    model.eval()
    return model


#: 模型名 → (加载函数, 期望的权重文件名)
MODELS = {
    "espcn_x2": (_espcn_forward, "espcn_2x.pth"),
}

#: 已下载但**结构不匹配**、当前不启用的模型（如实记录，避免误以为可用）。
UNAVAILABLE_MODELS = {
    "fsrcnn_x2": "weights_structure_mismatch",
}


def load_sr_model(name, *, models_dir):
    """按名字加载超分模型；失败抛 SRUnavailable（附原因）。"""
    entry = MODELS.get(name)
    if entry is None:
        raise SRUnavailable("unknown_model:" + str(name))
    loader, filename = entry
    path = os.path.join(str(models_dir), filename)
    if not os.path.isfile(path):
        raise SRUnavailable("weights_missing:" + filename)
    try:
        return loader(path)
    except Exception as exc:  # noqa: BLE001
        raise SRUnavailable(
            "load_failed:" + type(exc).__name__ + ":" + str(exc)[:120]) from None


def upscale_sr(frame_bgr, model, *, factor=2):
    """用超分模型放大 BGR 图；只对 Y 通道做卷积，色度双三次插值。

    返回 (image, info)；失败返回 (None, 原因码)。
    """
    if frame_bgr is None:
        return None, "frame_missing"
    if model is None:
        return None, "model_missing"
    try:
        import cv2
        import numpy as np
        import torch

        array = np.asarray(frame_bgr)
        if array.ndim != 3 or array.shape[2] != 3:
            return None, "frame_invalid"
        height, width = array.shape[:2]
        ycrcb = cv2.cvtColor(array, cv2.COLOR_BGR2YCrCb)
        y = ycrcb[:, :, 0].astype(np.float32) / 255.0
        tensor = torch.from_numpy(y).unsqueeze(0).unsqueeze(0)
        with torch.no_grad():
            out = model(tensor)
        out = out.clamp(0.0, 1.0).squeeze().numpy()
        target = (max(1, int(width * factor)), max(1, int(height * factor)))
        if out.shape[::-1] != target:
            out = cv2.resize(out, target, interpolation=cv2.INTER_CUBIC)
        y_up = np.clip(out * 255.0, 0, 255).astype(np.uint8)
        cr = cv2.resize(ycrcb[:, :, 1], target,
                        interpolation=cv2.INTER_CUBIC)
        cb = cv2.resize(ycrcb[:, :, 2], target,
                        interpolation=cv2.INTER_CUBIC)
        merged = cv2.cvtColor(cv2.merge([y_up, cr, cb]), cv2.COLOR_YCrCb2BGR)
        return merged, {"factor": factor, "from": [width, height],
                        "to": list(target), "method": "conv_sr",
                        "generative": False, "recovers_detail": True,
                        "purpose": "detail_reconstruction"}
    except Exception as exc:  # noqa: BLE001
        return None, "error:" + type(exc).__name__
