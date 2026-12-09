"""L3 本地视觉理解适配器单元测试（注入替身 provider，不加载真实大模型）。"""

import time

import numpy as np
import pytest

from scam.win11_l3_backend import (
    L3InferFailed,
    L3InferTimeout,
    LocalTransformersL3Backend,
)
from scam.win11_l3_contract import L3AdapterIsolated, L3ModelUnavailable


class _StubProvider:
    model_id = "stub-internvl"
    dtype = "float32"
    precision_mode = "uniform"

    def __init__(self, *, delay=0.0, fail=False):
        self.delay = delay
        self.fail = fail
        self.loaded = False
        self._last_call_info = {"dtype_requested": "float32", "model_dtype": "float32"}

    def load(self):
        self.loaded = True

    def understand_frames(self, prompt, frames, frames_meta=None):
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("cuda error")
        return {"text": f"seen {len(frames)} frames: {prompt}", "usage": {"input_tokens": 12}}

    def last_usage(self):
        return {"input_tokens": 12, "output_tokens": 4, "source": "provider"}


def test_constructor_validation():
    with pytest.raises(ValueError):
        LocalTransformersL3Backend()
    with pytest.raises(ValueError, match="hf-vlm"):
        LocalTransformersL3Backend(provider=_StubProvider(), dtype="float16")
    with pytest.raises(ValueError, match="bfloat16"):
        LocalTransformersL3Backend(
            provider=_StubProvider(), dtype="float32", precision_mode="mixed_vision_fp32"
        )
    with pytest.raises(ValueError, match="dtype 不一致"):
        LocalTransformersL3Backend(provider=_StubProvider(), dtype="bfloat16")


def test_infer_snapshot_capabilities_and_close():
    provider = _StubProvider()
    backend = LocalTransformersL3Backend(provider=provider, infer_timeout_s=1.0)
    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    out = backend.understand_frames("describe", [frame], [{"frame_id": "f0"}])
    assert "seen 1 frames" in out["text"]
    snap = backend.snapshot()
    assert snap["loaded"] is True
    assert snap["dtype"] == "float32"
    assert snap["last_call_dtypes"]["model_dtype"] == "float32"
    assert backend.capabilities()["backend"] == "transformers"
    assert backend.last_usage()["source"] == "provider"

    closed = backend.close(timeout_s=1.0)
    assert closed["closed"] is True
    with pytest.raises(L3AdapterIsolated):
        backend.understand_frames("after close", [frame])


def test_timeout_failure_and_missing_model_path(monkeypatch, tmp_path):
    slow = LocalTransformersL3Backend(provider=_StubProvider(delay=0.3), infer_timeout_s=0.05)
    frame = np.zeros((32, 32, 3), dtype=np.uint8)
    with pytest.raises(L3InferTimeout):
        slow.understand_frames("slow", [frame])
    slow.close(timeout_s=1.0)

    failing = LocalTransformersL3Backend(provider=_StubProvider(fail=True), infer_timeout_s=1.0)
    with pytest.raises(L3InferFailed):
        failing.understand_frames("fail", [frame])
    failing.close(timeout_s=1.0)

    monkeypatch.setattr(
        LocalTransformersL3Backend,
        "_build_provider",
        staticmethod(lambda *a, **kw: _StubProvider()),
    )
    missing = LocalTransformersL3Backend(model_path=tmp_path / "absent_model")
    with pytest.raises(L3ModelUnavailable):
        missing.understand_frames("missing", [frame])
    missing.close(timeout_s=1.0)
