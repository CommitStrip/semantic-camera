"""L3 性能参数透传：显式声明才生效，不擅自改精度。"""

from __future__ import annotations

import json

import scam.win11_convergence as conv


def test_perf_kwargs_only_pass_explicit_keys():
    assert conv._l3_perf_kwargs({}) == {}
    assert conv._l3_perf_kwargs({"dtype": "bfloat16"}) == {"dtype": "bfloat16"}
    full = {"dtype": "bfloat16", "precision_mode": "mixed_vision_fp32",
            "attention_implementation": "sdpa", "vision_chunk_size": 1}
    assert conv._l3_perf_kwargs(full) == full


def test_perf_kwargs_ignore_none_and_unknown():
    assert conv._l3_perf_kwargs({"dtype": None}) == {}
    assert conv._l3_perf_kwargs({"unknown_key": "x"}) == {}


def test_build_runtime_forwards_perf_kwargs(tmp_path, monkeypatch):
    captured = {}

    class FakeBackend:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def warmup(self):
            return {"ok": True}

    import scam.win11_l3_backend as backend_module
    monkeypatch.setattr(backend_module, "LocalTransformersL3Backend",
                        FakeBackend)
    monkeypatch.setattr(conv, "ConvergenceRuntime",
                        lambda *a, **k: type("R", (), {
                            "start": lambda self: self,
                            "stop": lambda self: []})())
    venue = {
        "version": "0.3",
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(tmp_path / "m"),
               "dtype": "bfloat16",
               "precision_mode": "mixed_vision_fp32",
               "attention_implementation": "sdpa",
               "vision_chunk_size": 1},
        "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic",
                     "source_kind": "file",
                     "detector": {"engine": "none"}}],
    }
    conv.build_runtime(venue, venue["cameras"],
                       event_db=str(tmp_path / "e.db"))
    assert captured["dtype"] == "bfloat16"
    assert captured["precision_mode"] == "mixed_vision_fp32"
    assert captured["attention_implementation"] == "sdpa"
    assert captured["vision_chunk_size"] == 1


def test_build_runtime_without_perf_keys_uses_defaults(tmp_path, monkeypatch):
    captured = {}

    class FakeBackend:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import scam.win11_l3_backend as backend_module
    monkeypatch.setattr(backend_module, "LocalTransformersL3Backend",
                        FakeBackend)
    monkeypatch.setattr(conv, "ConvergenceRuntime",
                        lambda *a, **k: type("R", (), {
                            "start": lambda self: self,
                            "stop": lambda self: []})())
    venue = {"version": "0.3",
             "l3": {"enabled": True, "provider": "local",
                    "model_path": str(tmp_path / "m")},
             "cameras": [{"id": "cam1", "enabled": True, "source": "synthetic",
                          "source_kind": "file",
                          "detector": {"engine": "none"}}]}
    conv.build_runtime(venue, venue["cameras"],
                       event_db=str(tmp_path / "e.db"))
    for key in conv._L3_PERF_KEYS:
        assert key not in captured, key
