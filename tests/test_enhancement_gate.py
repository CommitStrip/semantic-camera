"""收益裁决门测试：无证据不得启用、报告结构/素材/回归必须校验。"""

from __future__ import annotations

import json

import pytest

from scam.enhancement_gate import (EnhancementRejected, require_evidence,
                                   validate_evidence)


def _report(**overrides):
    base = {
        "schema": "scam.baseline-compare/v1",
        "video": "video.mp4",
        "ok": True,
        "baseline": {"exit": 0, "produced_events": True,
                     "counts": {"events": 1, "evidence": 1,
                                "notifications": 1}},
        "candidate": {"exit": 0, "produced_events": True,
                      "counts": {"events": 1, "evidence": 1,
                                 "notifications": 1}},
    }
    base.update(overrides)
    return base


def test_valid_report_passes():
    ok, problems = validate_evidence(_report())
    assert ok and problems == []


def test_regression_rejected():
    report = _report()
    report["candidate"]["counts"]["events"] = 0
    ok, problems = validate_evidence(report)
    assert not ok
    assert "regression:events" in problems


def test_no_events_rejected():
    report = _report()
    report["baseline"]["produced_events"] = False
    ok, problems = validate_evidence(report)
    assert not ok
    assert "baseline_no_events" in problems


def test_missing_layer_evidence_rejected(tmp_path):
    with pytest.raises(EnhancementRejected, match="需要同素材对照报告"):
        require_evidence("l2", str(tmp_path / "missing.json"))


def test_invalid_json_rejected(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(EnhancementRejected, match="证据不可读"):
        require_evidence("l4", str(path))


def test_bad_report_rejected(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(_report(ok=False)), encoding="utf-8")
    with pytest.raises(EnhancementRejected, match="收益证据不足"):
        require_evidence("l2", str(path))


def test_unknown_layer_rejected(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(_report()), encoding="utf-8")
    with pytest.raises(EnhancementRejected, match="unknown_frozen_layer"):
        require_evidence("l3", str(path))


def test_good_report_returns_report(tmp_path):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(_report()), encoding="utf-8")
    report = require_evidence("l2", str(path))
    assert report["schema"] == "scam.baseline-compare/v1"
