"""L2 关系层精简合同测试。"""

import pytest

from scam.win11_l2_contract import (
    AdapterIsolated,
    CropRecord,
    CropTransform,
    FrameIdentity,
    IDENTITY_FIELDS,
    L2Budget,
    L2RelationModel,
    ModelUnavailable,
    RelationCandidate,
    Uncertainty,
    identity_matches,
)


def test_identity_matches_requires_all_five_fields():
    a = FrameIdentity("cam1", "run1", "v1", "f1", "m1", 1000.0, "capture")
    b = FrameIdentity("cam1", "run1", "v1", "f1", "m1", 2000.0, "host")
    assert IDENTITY_FIELDS == (
        "camera_id", "run_id", "config_version", "frame_id", "material_id"
    )
    assert identity_matches(a, b) is True
    for field in IDENTITY_FIELDS:
        kwargs = {f: getattr(a, f) for f in IDENTITY_FIELDS}
        kwargs[field] = "other"
        other = FrameIdentity(**kwargs, t_capture_ms=1000.0, timestamp_kind="capture")
        assert identity_matches(a, other) is False


def test_l2_budget_defaults_and_aliases():
    default = L2Budget()
    assert default.max_crops_total == 4
    assert default.max_crop_pixels_fixed == 640 * 640
    assert default.max_crops == 4
    assert default.max_crop_pixels == 640 * 640

    custom = L2Budget(max_crops=2, max_crop_pixels=1280 * 720)
    assert custom.max_crops_total == 2
    assert custom.max_crops == 2
    assert custom.max_crop_pixels_fixed == 1280 * 720
    assert custom.max_crop_pixels == 1280 * 720


def test_l2_contract_records_and_protocol():
    ident = FrameIdentity("c", "r", "cfg", "f", "m", 10.0, "capture")
    unc = Uncertainty(frame_missing_prev=True, low_confidence=True)
    cand = RelationCandidate("s1", "o1", "holding", "spatial", 0.8, "v1", unc)
    tfm = CropTransform((0.1, 0.1, 0.4, 0.4), 0.15, (0.05, 0.05, 0.5, 0.5),
                        (10, 5, 110, 55), False, False, False)
    rec = CropRecord("crop:1", ident, tfm, ("s1", "o1"), (cand,), 1, None, None)
    assert rec.crop_id == "crop:1"
    assert rec.reason_candidates[0].relation == "holding"

    err = ModelUnavailable("missing weights", details={"k": 1}, missing=["a.pt"])
    assert err.code == "model_unavailable" and err.missing == ["a.pt"]
    iso = AdapterIsolated("closed")
    assert iso.code == "backend_isolated"

    with pytest.raises(NotImplementedError):
        L2RelationModel().infer(None, [], [], ())
