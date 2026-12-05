"""P3：v1 文本必须成为真实 L3 分支材料，且身份对齐。"""

from __future__ import annotations

from scam.p3_fusion import build_l3_branch
from scam.p3_fusion_runner import make_l4_fuser
from scam.win11_l3_contract import L3BranchKind, L3WindowIdentity
from scam.win11_l4 import L4Stage

EVENT = {"event_id": "e1", "camera_id": "cam1", "run_id": "run1"}


def _ctx(**extra):
    base = {"event": EVENT,
            "observations": [{"object_ref": "cam1:run1:o1",
                              "time_kind": "host_receive"}],
            "v1_text": "画面中有一名人员", "model_ref": "local:test"}
    base.update(extra)
    return base


def test_branch_window_matches_event_identity():
    branch = build_l3_branch(event=EVENT, text="画面中有一名人员",
                             kind="panorama", config_version="cfg")
    assert isinstance(branch.window, L3WindowIdentity)
    assert (branch.window.camera_id, branch.window.run_id,
            branch.window.config_version, branch.window.window_id) == \
        ("cam1", "run1", "cfg", "e1")
    assert branch.branch == L3BranchKind.PANORAMA.value


def test_missing_identity_returns_none():
    for field in ("event_id", "camera_id", "run_id"):
        broken = dict(EVENT)
        broken.pop(field)
        assert build_l3_branch(event=broken, text="x", kind="panorama",
                               config_version="cfg") is None, field
    assert build_l3_branch(event=EVENT, text="x", kind="panorama",
                           config_version=None) is None


def test_empty_text_returns_none():
    assert build_l3_branch(event=EVENT, text="   ", kind="panorama",
                           config_version="cfg") is None


def test_fusion_status_advances_from_insufficient_to_partial():
    """缺 L3 材料时 status=insufficient；补上 L3 分支后应为 partial。"""
    without = L4Stage("cam1", "run1", "cfg")
    fuser_without = make_l4_fuser(without, config_version="cfg")
    fuser_without({"event": EVENT, "observations": []}, None)
    assert str(without.versions()[-1].status) == "insufficient"

    with_branch = L4Stage("cam1", "run1", "cfg")
    fuser = make_l4_fuser(with_branch, config_version="cfg")
    result = fuser(_ctx(l3_text="画面中有一名人员"), None)
    assert str(with_branch.versions()[-1].status) == "partial"
    assert result is not None and "材料不全" in result.text


def test_fusion_separates_observation_and_inference():
    stage = L4Stage("cam1", "run1", "cfg")
    result = make_l4_fuser(stage, config_version="cfg")(
        _ctx(l3_text="画面中有一名人员"), None)
    # 正文不再标注内部枚举：observed 不标、推断标"（模型推断）"。
    assert "[observed]" not in result.text
    assert "[model_inferred]" not in result.text
    assert "（模型推断）" in result.text


def test_fusion_does_not_claim_certainty_when_unknown_present():
    """存在 unknown 项时不得标注 complete。"""
    stage = L4Stage("cam1", "run1", "cfg")
    result = make_l4_fuser(stage, config_version="cfg")(
        _ctx(l3_text="画面中有一名人员"), None)
    assert "材料不全" in result.text or "模型推断" in result.text
