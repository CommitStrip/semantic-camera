"""L4 精简结构化融合器单元测试。"""

import pytest

from scam.win11_l3_contract import (
    L3BranchKind,
    L3BranchResult,
    L3Uncertainty,
    L3WindowIdentity,
)
from scam.win11_l4 import L4Stage
from scam.win11_l4_contract import (
    FusionIdentityRejected,
    FusionInput,
    fusion_version_from_json,
    fusion_version_to_json,
)
from scam.win11_l2_contract import RelationCandidate, Uncertainty


def _l2_cand(relation="next_to", subj="camA:r1:track:1", obj="camA:r1:track:2"):
    return RelationCandidate(
        subject=subj, obj=obj, relation=relation, graph="spatial",
        score_raw=0.9, vocabulary_id="relsgg", uncertainty=Uncertainty(),
    )


def _l3_branch(obs="画面中两人靠近", inf="可能正在交谈", status="ok",
               camera_id="camA", run_id="r1", cfg="v1", win="w1"):
    return L3BranchResult(
        branch=L3BranchKind.PANORAMA,
        status=status,
        error_code=None,
        observation=obs,
        inference=inf,
        uncertainty=L3Uncertainty(),
        sources=(),
        window=L3WindowIdentity(camera_id, run_id, cfg, win),
        model_ref="transformers/stub",
    )


def test_identity_rejections():
    stage = L4Stage("camA", "r1", "v1")
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(FusionInput("camB", "r1", "v1", "w1"))
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(FusionInput("camA", "r1", "v1", "w1",
                               l1_object_refs=("camB:r1:track:1",)))
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(FusionInput("camA", "r1", "v1", "w1",
                               l3_branches=(_l3_branch(camera_id="camB"),)))


def test_fuse_ok_partial_conflict_idempotent_and_json():
    stage = L4Stage("camA", "r1", "v1")

    empty = stage.fuse(FusionInput("camA", "r1", "v1", "w0"))
    assert empty.status == "insufficient"

    inp = FusionInput(
        "camA", "r1", "v1", "w1",
        l1_object_refs=("camA:r1:track:1", "camA:r1:track:2"),
        l2_candidates=(_l2_cand("next_to"),),
        l3_branches=(_l3_branch(),),
    )
    v1 = stage.fuse(inp)
    assert v1.status == "ok"
    assert stage.fuse(inp) is v1
    assert stage.snapshot()["idempotent_hits"] == 1

    roundtrip = fusion_version_from_json(fusion_version_to_json(v1))
    assert roundtrip.version_id == v1.version_id
    assert len(roundtrip.items) == len(v1.items)

    conflict_inp = FusionInput(
        "camA", "r1", "v1", "w2",
        l2_candidates=(_l2_cand("hold"),),
        l3_branches=(_l3_branch(obs="no hold observed", win="w2"),),
        gaps=({"kind": "frame_missing", "detail": "pre"},),
    )
    v2 = stage.fuse(conflict_inp)
    assert v2.status == "partial"
    kinds = [it.kind for it in v2.items]
    assert "conflict" in kinds and "gap" in kinds
