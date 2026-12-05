"""P3 增强默认关闭，启用必须通过证据门禁。"""

from __future__ import annotations

import json

import pytest

import scam.win11_convergence as conv


def _venue(enhancement=None):
    payload = {"version": "0.3",
               "cameras": [{"id": "cam1", "enabled": True,
                            "source": "synthetic", "source_kind": "file",
                            "detector": {"engine": "none"}}]}
    if enhancement is not None:
        payload["enhancement"] = enhancement
    return payload


def test_enhancement_defaults_off():
    assert conv._build_enhancement(_venue(None)) is None
    assert conv._build_enhancement(_venue({"enabled": False})) is None


def test_enabled_without_evidence_assembles_but_is_publish_gated():
    """启用但缺证据：**装配成功**，但 L4 标记 publish_gated。

    第 19 轮契约变更：门禁从「阻断装配」改为「阻断正式发布」。
    原做法导致循环依赖——要证据才能开增强、要开增强才有证据，
    首次运行永远无法积累合法证据。
    """
    built = conv._build_enhancement(_venue({"enabled": True}))
    assert built is not None, "缺证据不应阻断装配"
    assert built.publish_gated is True


def test_enabled_with_invalid_evidence_assembles_but_gated(tmp_path):
    evidence = tmp_path / "bad.json"
    evidence.write_text("{not json", encoding="utf-8")
    built = conv._build_enhancement(
        _venue({"enabled": True, "evidence": str(evidence)}))
    assert built is not None
    assert built.publish_gated is True


def test_enabled_with_valid_evidence_turns_on(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(b"video-bytes")
    report = {
        "schema": "scam.baseline-compare/v1",
        "video": str(video),
        "ok": True,
        "baseline": {"exit": 0, "produced_events": True,
                     "counts": {"events": 1, "evidence": 1,
                                "notifications": 1}},
        "candidate": {"exit": 0, "produced_events": True,
                      "counts": {"events": 2, "evidence": 2,
                                 "notifications": 2}},
    }
    evidence = tmp_path / "good.json"
    evidence.write_text(json.dumps(report), encoding="utf-8")
    pipeline = conv._build_enhancement(_venue(
        {"enabled": True, "evidence": str(evidence),
         "baseline_video": str(video)}))
    assert pipeline is not None
    assert pipeline.enabled is True


def test_runtime_forwards_enhancement(tmp_path):
    captured = {}

    class FakeWorker:
        def __init__(self, *a, **k):
            self.enhancement = None

        def start(self):
            return self

        def close(self):
            return None

        def status(self):
            return {}

    class FakeStore:
        path = str(tmp_path / "e.db")

        def close(self):
            return None

    import scam.understanding_worker as worker_module
    original = worker_module.UnderstandingWorker
    worker_module.UnderstandingWorker = FakeWorker
    try:
        runtime = conv.ConvergenceRuntime(
            [{"id": "cam1", "source": "synthetic"}],
            event_db=str(tmp_path / "e.db"),
            enhancement="SENTINEL")
        assert runtime.understanding.enhancement == "SENTINEL"
    finally:
        worker_module.UnderstandingWorker = original
