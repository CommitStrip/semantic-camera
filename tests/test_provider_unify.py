"""环境识别复用理解后端：只做协议转换，失败如实降级。"""

from __future__ import annotations

import base64

import numpy as np

from scam.provider_unify import BackendProviderAdapter


class _Backend:
    def __init__(self, text='{"scene": "corridor"}'):
        self.text = text
        self.calls = []
        self.model_ref = "local/vlm"

    def understand_frames(self, prompt, frames, meta=None):
        self.calls.append((prompt, len(frames)))
        return {"text": self.text}


def _jpeg_b64():
    import cv2
    frame = np.zeros((48, 64, 3), np.uint8)
    ok, encoded = cv2.imencode(".jpg", frame)
    assert ok
    return base64.b64encode(encoded.tobytes()).decode("ascii")


def test_adapter_decodes_b64_and_returns_text():
    backend = _Backend()
    adapter = BackendProviderAdapter(backend)
    result = adapter.understand("描述场景", [_jpeg_b64()], context={"camera_id": "c1"})
    assert result == '{"scene": "corridor"}'
    assert backend.calls and backend.calls[0][1] == 1


def test_adapter_returns_none_on_bad_base64():
    adapter = BackendProviderAdapter(_Backend())
    assert adapter.understand("x", ["not-base64!!"]) is None


def test_adapter_returns_none_when_backend_errors():
    class Broken(_Backend):
        def understand_frames(self, prompt, frames, meta=None):
            return {"error": "infer_timeout"}

    assert BackendProviderAdapter(Broken()).understand("x", [_jpeg_b64()]) is None


def test_adapter_returns_none_when_backend_raises():
    class Boom(_Backend):
        def understand_frames(self, prompt, frames, meta=None):
            raise RuntimeError("boom")

    assert BackendProviderAdapter(Boom()).understand("x", [_jpeg_b64()]) is None


def test_adapter_exposes_model_ref():
    adapter = BackendProviderAdapter(_Backend())
    assert adapter.model == "local/vlm"
    assert adapter.name == "unified-l3"
