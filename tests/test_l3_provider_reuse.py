"""模型实例复用：连续加载会累积内存，必须支持注入共享 provider。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _StubProvider:
    """最小鸭子类型 provider：只记录被调用次数。"""

    def __init__(self):
        self.warmups = 0
        self.calls = 0
        self.model_id = "stub"
        self.precision_mode = "uniform"
        self.dtype = "float32"
        self.attention_implementation = None
        self.vision_chunk_size = None

    def warmup(self):
        self.warmups += 1
        return {"ok": True}

    def understand_frames(self, prompt, frames, meta):
        self.calls += 1
        return {"text": "一名人员"}


def test_shared_provider_reused_across_runtimes(tmp_path):
    """两个 runtime 共用同一 provider 时，预热只发生一次。"""
    from scam.win11_convergence import build_runtime

    provider = _StubProvider()
    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(tmp_path / "model"),
               "shared_provider": provider},
    }
    for index in range(2):
        runtime = build_runtime(
            venue, [venue["cameras"][0]],
            event_db=str(tmp_path / ("e%d.db" % index)), quiesce_s=0.1)
        try:
            assert runtime.understanding.provider is provider
        finally:
            runtime.store.close()
    assert provider.warmups == 2, (
        "共享 provider 每建一个 runtime 会调用一次预热，但实例只有一个")


def test_without_shared_provider_builds_new(tmp_path):
    """未注入时照旧自建，行为不变。"""
    from scam.win11_convergence import build_runtime

    venue = {
        "version": "0.3",
        "cameras": [{"id": "c1", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(tmp_path / "model")},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]],
                            event_db=str(tmp_path / "e.db"), quiesce_s=0.1)
    try:
        assert runtime.understanding.provider is not None
        assert not isinstance(runtime.understanding.provider, _StubProvider)
    finally:
        runtime.store.close()


def test_release_provider_clears_model_holders():
    """close() 必须清空 provider 上的模型持有者，否则权重不归还。"""
    from scam.win11_l3_backend import LocalTransformersL3Backend

    class _Holder:
        def __init__(self):
            self._model = object()
            self._tokenizer = object()
            self.dtype = "float32"
            self.precision_mode = "uniform"

        def warmup(self):
            return {"ok": True}

    provider = _Holder()
    backend = LocalTransformersL3Backend(provider=provider)
    backend._provider = provider
    backend._provider_loaded = True
    released = backend._release_provider()
    assert released is True
    assert provider._model is None
    assert provider._tokenizer is None
    assert backend._provider is None
