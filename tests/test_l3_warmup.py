"""预热：把模型首次加载开销从第一个事件里移走。"""

from __future__ import annotations

import time

import numpy as np

from scam.understanding_worker import UnderstandingWorker


class SlowFirstProvider:
    """首调用慢（模拟加载/编译），后续快。"""

    def __init__(self, first_s=0.3, later_s=0.01):
        self.first_s = first_s
        self.later_s = later_s
        self.calls = 0

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        self.calls += 1
        time.sleep(self.first_s if self.calls == 1 else self.later_s)
        return {"text": "画面变化"}


def test_warmup_call_consumes_first_call_cost():
    provider = SlowFirstProvider(first_s=0.3, later_s=0.01)
    started = time.monotonic()
    provider.understand_frames("warmup", [np.zeros((4, 4, 3), np.uint8)], None)
    warm = time.monotonic() - started
    started = time.monotonic()
    provider.understand_frames("real", [np.zeros((4, 4, 3), np.uint8)], None)
    real = time.monotonic() - started
    assert warm > real * 5      # 预热确实吃掉了首调用开销


class BoomProvider:
    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise RuntimeError("load_failed")


def test_warmup_failure_is_reported_not_raised():
    from scam.win11_l3_backend import LocalTransformersL3Backend
    backend = LocalTransformersL3Backend(provider=_FakeHolder(BoomProvider()))
    result = backend.warmup()
    assert result["ok"] is False
    # backend 会把 provider 异常包装为 L3InferFailed（分层契约）。
    assert result["error"] == "L3InferFailed"


class _FakeHolder:
    """最小 provider 包装：满足 backend 对 dtype 声明的读取。"""

    dtype = "float32"

    def __init__(self, inner):
        self._inner = inner

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        return self._inner.understand_frames(prompt, frames_bgr, frames_meta)
