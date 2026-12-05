"""provider_unify.py —— 把理解后端包装成环境识别可用的 provider。

为什么要这个：同一个"看图回答"的工作，环境识别走 models.build_provider（Ollama HTTP），
事件理解走 win11_convergence 的 L3 后端（transformers / 云端）。两套装配、两处配置、
两种失败方式。这里做一层薄适配：让已配置的理解后端也能承担环境识别，
从而只需要用户配一次模型。

注意：适配器只做协议转换（base64 → BGR），不含任何推理或判断逻辑；
后端失败时返回 None，让环境识别按既有逻辑如实降级为 unavailable。
"""

from __future__ import annotations


class BackendProviderAdapter:
    """满足 environment.py 期望的 provider 契约：understand(prompt, b64s, context)。"""

    name = "unified-l3"

    def __init__(self, backend, model_ref=None):
        self.backend = backend
        self.model = str(model_ref or getattr(backend, "model_ref", "") or
                         "unified")

    def understand(self, prompt, frames_b64, context=None):
        """b64 帧 → BGR → 后端推理；返回原始文本，失败返回 None。"""
        try:
            import base64

            import cv2
            import numpy as np

            frames = []
            for item in frames_b64 or ():
                try:
                    raw = base64.b64decode(item)
                except Exception:  # noqa: BLE001
                    continue
                image = cv2.imdecode(np.frombuffer(raw, np.uint8),
                                     cv2.IMREAD_COLOR)
                if image is not None:
                    frames.append(image)
            if not frames:
                return None
            result = self.backend.understand_frames(prompt, frames, None)
        except Exception:  # noqa: BLE001
            return None
        if isinstance(result, dict):
            if result.get("error"):
                return None
            return result.get("text")
        return result if isinstance(result, str) else None

    def close(self):
        closer = getattr(self.backend, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass
