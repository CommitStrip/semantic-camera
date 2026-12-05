"""按相机覆盖 VUS 感知参数：拼错的键必须拒绝，而不是静默忽略。

VUS 的默认参数是为讲座/长视频调的。监控场景需要按相机校准（夜间噪点、树影、
远处小目标），但"能填什么"必须被校验——否则写错一个键名，看起来配了、实际
还在跑默认值，这种静默失效最难查。
"""

import pytest

from scam.vus_adapter import VusContractError, validate_pipeline_config


def test_unknown_key_is_rejected():
    with pytest.raises(VusContractError) as exc:
        validate_pipeline_config({"motion_thres": 20})
    assert "未知参数" in str(exc.value)


def test_valid_keys_are_passed_through_with_type_coercion():
    clean = validate_pipeline_config({"motion_thresh": 20.0,
                                      "fast_scale": 0.25})
    assert clean == {"motion_thresh": 20, "fast_scale": 0.25}
    assert isinstance(clean["motion_thresh"], int)


def test_out_of_range_is_rejected():
    with pytest.raises(VusContractError) as exc:
        validate_pipeline_config({"fast_scale": 2.0})
    assert "超出范围" in str(exc.value)


def test_bool_is_not_accepted_as_number():
    with pytest.raises(VusContractError):
        validate_pipeline_config({"motion_thresh": True})


def test_integer_key_rejects_fraction():
    with pytest.raises(VusContractError) as exc:
        validate_pipeline_config({"motion_confirm_frames": 1.5})
    assert "必须为整数" in str(exc.value)


def test_empty_config_means_vus_defaults():
    assert validate_pipeline_config(None) is None
    assert validate_pipeline_config({}) is None


def test_venue_validation_surfaces_bad_camera_vus():
    from scam.config import validate_venue
    venue = {"cameras": [{"id": "cam1", "source": "0",
                          "detector": {"engine": "none"},
                          "vus": {"not_a_real_key": 1}}]}
    errors = validate_venue(venue)
    assert any("cam1" in e and "未知参数" in e for e in errors)


def test_notify_push_policy_values():
    from scam.config import validate_venue
    base = {"cameras": [{"id": "cam1", "source": "0",
                         "detector": {"engine": "none"}}]}
    for good in ("auto", "all", "objects", "rules"):
        venue = dict(base, notify={"push": good})
        assert not [e for e in validate_venue(venue) if "push" in e]
    venue = dict(base, notify={"push": "sometimes"})
    assert any("notify.push" in e for e in validate_venue(venue))
