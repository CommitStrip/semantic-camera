"""云端失败自动回退本地：熔断、半开恢复、来源如实记录。"""

from __future__ import annotations

import pytest

from scam.l3_fallback import FallbackVisionBackend


class _Backend:
    """可控后端：记录调用次数，按需成功/失败。"""

    def __init__(self, ref, ok=True, text="描述内容", error="cloud_http_error:503"):
        self.model_ref = ref
        self.ok = ok
        self.text = text
        self.error = error
        self.calls = 0

    def understand_frames(self, prompt, frames, meta=None):
        self.calls += 1
        return {"text": self.text} if self.ok else {"error": self.error}


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def _build(primary_ok=True, secondary_ok=True, **kwargs):
    clock = _Clock()
    primary = _Backend("cloud:ds", primary_ok)
    secondary = _Backend("local:x", secondary_ok)
    backend = FallbackVisionBackend(primary, secondary, clock=clock, **kwargs)
    return backend, primary, secondary, clock


# -- 正常与回退 -------------------------------------------------------
def test_primary_used_when_healthy():
    backend, primary, secondary, _ = _build()
    result = backend.understand_frames("p", ["f"])
    assert result["model_ref"] == "cloud:ds"
    assert primary.calls == 1
    assert secondary.calls == 0


def test_falls_back_when_primary_fails():
    backend, primary, secondary, _ = _build(primary_ok=False, fail_threshold=2)
    result = backend.understand_frames("p", ["f"])
    # 当次就转备用，不让这条事件白丢。
    assert result["text"] == "描述内容"
    assert result["model_ref"] == "local:x"


def test_circuit_opens_after_threshold():
    backend, primary, secondary, _ = _build(primary_ok=False, fail_threshold=2)
    backend.understand_frames("p", ["f"])
    assert backend.circuit_open is False
    backend.understand_frames("p", ["f"])
    assert backend.circuit_open is True


def test_open_circuit_skips_primary():
    """熔断期间不再尝试主通道，避免每次调用都白等一个超时。"""
    backend, primary, secondary, _ = _build(primary_ok=False, fail_threshold=1)
    backend.understand_frames("p", ["f"])
    before = primary.calls
    for _ in range(3):
        backend.understand_frames("p", ["f"])
    assert primary.calls == before


def test_half_open_recovers_after_cooldown():
    backend, primary, secondary, clock = _build(primary_ok=False,
                                                fail_threshold=1,
                                                cooldown_s=60)
    backend.understand_frames("p", ["f"])
    assert backend.circuit_open is True
    # 冷却期满且主通道恢复 → 回到主通道并合上熔断。
    clock.now = 1000.0
    primary.ok = True
    result = backend.understand_frames("p", ["f"])
    assert result["model_ref"] == "cloud:ds"
    assert backend.circuit_open is False


def test_half_open_keeps_open_when_still_failing():
    backend, primary, secondary, clock = _build(primary_ok=False,
                                                fail_threshold=1,
                                                cooldown_s=60)
    backend.understand_frames("p", ["f"])
    clock.now = 1000.0
    backend.understand_frames("p", ["f"])
    assert backend.circuit_open is True


# -- 如实记录 ---------------------------------------------------------
def test_result_reports_actual_model():
    """描述由谁产出就记谁：回退后的描述不能标成云端。"""
    backend, _, _, _ = _build(primary_ok=False, fail_threshold=1)
    assert backend.understand_frames("p", ["f"])["model_ref"] == "local:x"


def test_both_failing_is_honest_error():
    backend, _, _, _ = _build(primary_ok=False, secondary_ok=False,
                              fail_threshold=1)
    result = backend.understand_frames("p", ["f"])
    assert result.get("error")
    assert "text" not in result


def test_both_failing_keeps_primary_reason():
    backend, _, _, _ = _build(primary_ok=False, secondary_ok=False,
                              fail_threshold=1)
    backend.secondary.error = "frame_encode_failed"
    body = backend.understand_frames("p", ["f"])["error"]
    assert "frame_encode_failed" in body


def test_backend_exception_is_absorbed():
    """后端抛异常不能让回退链崩——否则"回退"只是换了个地方崩。"""
    class _Raising:
        model_ref = "boom"

        def understand_frames(self, prompt, frames, meta=None):
            raise RuntimeError("network down")

    ok = _Backend("local:x")
    backend = FallbackVisionBackend(_Raising(), ok, fail_threshold=1)
    result = backend.understand_frames("p", ["f"])
    assert result["text"] == "描述内容"
    assert result["model_ref"] == "local:x"


def test_requires_both_backends():
    with pytest.raises(ValueError):
        FallbackVisionBackend(_Backend("a"), None)
    with pytest.raises(ValueError):
        FallbackVisionBackend(None, _Backend("b"))


def test_snapshot_has_no_secrets():
    backend, _, _, _ = _build()
    snap = backend.snapshot()
    assert snap["primary_ref"] == "cloud:ds"
    assert snap["secondary_ref"] == "local:x"
    text = str(snap).lower()
    for banned in ("key", "token", "secret", "password"):
        assert banned not in text


# -- 装配 -------------------------------------------------------------
def test_build_runtime_mounts_fallback_when_local_available(tmp_path,
                                                            monkeypatch):
    """云端 + 本地都配置时，必须挂上回退。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    import scam.cloud_l3 as cloud_l3
    import scam.win11_convergence as conv
    from scam.l3_fallback import FallbackVisionBackend as FB

    monkeypatch.setattr(
        cloud_l3, "build_cloud_backend",
        lambda cfg, provider_factory=None: (
            type("_C", (), {"model_ref": "cloud:ds",
                            "understand_frames": staticmethod(
                                lambda *a, **k: {"text": "x"})})(), None))
    monkeypatch.setattr(conv, "_build_local_backend",
                        lambda cfg: type("_L", (), {
                            "model_ref": "local:x",
                            "understand_frames": staticmethod(
                                lambda *a, **k: {"text": "y"})})())
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file", "detector": {"engine": "none"},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://x/v1", "model": "deepseek-flash",
               "api_key_ref": "k", "image_upload_consent": True,
               "vision_capable": True, "model_path": "some-local-path"},
    }
    runtime = conv.build_runtime(venue, [venue["cameras"][0]],
                                 event_db=str(tmp_path / "e.db"),
                                 quiesce_s=0.1)
    try:
        assert isinstance(runtime.understanding_provider, FB)
    finally:
        runtime.store.close()


def test_build_runtime_cloud_only_without_local(tmp_path, monkeypatch):
    """只配云端时不强行挂回退（没有本地实例可用）。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    import scam.cloud_l3 as cloud_l3
    import scam.win11_convergence as conv

    class _Cloud:
        model_ref = "cloud:ds"

        def understand_frames(self, *a, **k):
            return {"text": "x"}

    monkeypatch.setattr(
        cloud_l3, "build_cloud_backend",
        lambda cfg, provider_factory=None: (_Cloud(), None))
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file", "detector": {"engine": "none"},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://x/v1", "model": "deepseek-flash",
               "api_key_ref": "k", "image_upload_consent": True,
               "vision_capable": True},
    }
    runtime = conv.build_runtime(venue, [venue["cameras"][0]],
                                 event_db=str(tmp_path / "e.db"),
                                 quiesce_s=0.1)
    try:
        assert not isinstance(runtime.understanding_provider,
                              FallbackVisionBackend)
    finally:
        runtime.store.close()
