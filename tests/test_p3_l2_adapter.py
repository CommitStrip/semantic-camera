"""L2 候选适配：字段非法即拒绝记录，模型缺失不伪造。"""

from __future__ import annotations

import pytest

from scam.p3_l2 import L2Unavailable, adapt_candidates, run_l2
from scam.win11_l2_contract import RelationCandidate


def _raw(**extra):
    base = {"subject": "person-1", "obj": "cup-1", "relation": "holding",
            "graph": "spatial", "score_raw": 0.82}
    base.update(extra)
    return base


def test_valid_candidate_adopted():
    candidates, rejected = adapt_candidates([_raw()], vocabulary_id="v1")
    assert len(candidates) == 1 and rejected == []
    candidate = candidates[0]
    assert isinstance(candidate, RelationCandidate)
    assert candidate.subject == "person-1"
    assert candidate.relation == "holding"
    assert candidate.graph == "spatial"
    assert candidate.score_raw == pytest.approx(0.82)
    assert candidate.vocabulary_id == "v1"


def test_missing_fields_rejected_with_reason():
    cases = {
        "subject": {"subject": ""},
        "obj": {"obj": None},
        "relation": {"relation": "  "},
        "graph": {"graph": "topology"},
        "score": {"score_raw": "high"},
    }
    for name, override in cases.items():
        candidates, rejected = adapt_candidates([_raw(**override)],
                                                vocabulary_id="v1")
        assert candidates == [], name
        assert rejected and rejected[0]["reason"], name


def test_unknown_uncertainty_flag_rejected():
    candidates, rejected = adapt_candidates(
        [_raw(uncertainty={"made_up_flag": True})], vocabulary_id="v1")
    assert candidates == []
    assert "uncertainty_unknown" in rejected[0]["reason"]


def test_known_uncertainty_flags_applied():
    candidates, rejected = adapt_candidates(
        [_raw(uncertainty={"low_confidence": True, "drift": True})],
        vocabulary_id="v1")
    assert rejected == []
    assert candidates[0].uncertainty.low_confidence is True
    assert candidates[0].uncertainty.drift is True
    assert candidates[0].uncertainty.identity_uncertain is False


def test_mixed_batch_keeps_good_and_reports_bad():
    candidates, rejected = adapt_candidates(
        [_raw(), {"subject": "x"}, _raw(relation="near")],
        vocabulary_id="v1")
    assert len(candidates) == 2
    assert len(rejected) == 1
    assert rejected[0]["index"] == 1


def test_adapter_missing_raises_unavailable():
    with pytest.raises(L2Unavailable, match="l2_adapter_missing"):
        run_l2(None, None, [], [], [], vocabulary_id="v1")


def test_infer_failure_raises_unavailable():
    class Boom:
        def infer(self, *args):
            raise RuntimeError("model_load_failed")

    with pytest.raises(L2Unavailable, match="l2_infer_failed:RuntimeError"):
        run_l2(Boom(), None, [], [], [], vocabulary_id="v1")


def test_run_l2_returns_adapted_candidates():
    class Adapter:
        def infer(self, frame, boxes, labels, vocabulary):
            return [_raw()]

    candidates, rejected = run_l2(Adapter(), None, [[0, 0, 1, 1]],
                                  ["person"], ["holding"],
                                  vocabulary_id="v1")
    assert len(candidates) == 1 and rejected == []
