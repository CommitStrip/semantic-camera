"""L4 融合输入必须来自真实材料，身份缺失不得伪造。"""

from __future__ import annotations

from scam.p3_fusion import build_fusion_input, describe_input


def _event(**extra):
    base = {"event_id": "e1", "camera_id": "cam1", "run_id": "run1"}
    base.update(extra)
    return base


def test_missing_event_returns_none():
    assert build_fusion_input(event=None, observations=[],
                              config_version="v1") is None


def test_missing_identity_field_returns_none():
    for field in ("event_id", "camera_id", "run_id"):
        broken = _event()
        broken.pop(field)
        assert build_fusion_input(event=broken, observations=[],
                                  config_version="v1") is None, field
    assert build_fusion_input(event=_event(), observations=[],
                              config_version=None) is None


def test_identity_comes_from_event_only():
    fusion = build_fusion_input(
        event=_event(), observations=[], config_version="cfg-3",
        l2_candidates=[], l3_branches=[])
    assert fusion.camera_id == "cam1"
    assert fusion.run_id == "run1"
    assert fusion.config_version == "cfg-3"
    assert fusion.window_id == "e1"


def test_object_refs_collected_and_deduplicated():
    observations = [
        {"object_ref": "cam1:run1:obj-1", "time_kind": "host_receive"},
        {"object_ref": "cam1:run1:obj-1", "time_kind": "host_receive"},
        {"object_ref": "cam1:run1:obj-2", "time_kind": "source_capture"},
        {"object_ref": None, "time_kind": "host_receive"},
    ]
    fusion = build_fusion_input(event=_event(), observations=observations,
                                config_version="cfg")
    assert len(fusion.l1_object_refs) == 2
    assert set(fusion.clock_kinds) == {"host_receive", "source_capture"}


def test_no_object_refs_is_empty_not_fabricated():
    fusion = build_fusion_input(event=_event(), observations=[],
                                config_version="cfg")
    assert fusion.l1_object_refs == ()


def test_failures_and_gaps_propagate_verbatim():
    fusion = build_fusion_input(
        event=_event(), observations=[], config_version="cfg",
        failures=("l2_timeout",), gaps=("pre_frame_missing",))
    assert fusion.failures == ("l2_timeout",)
    assert fusion.gaps == ("pre_frame_missing",)


def test_describe_input_reports_built_false_for_none():
    assert describe_input(None) == {"built": False}


def test_describe_input_counts():
    fusion = build_fusion_input(
        event=_event(),
        observations=[{"object_ref": "a", "time_kind": "host_receive"}],
        config_version="cfg", failures=("f1",), gaps=("g1", "g2"))
    described = describe_input(fusion)
    assert described["built"] is True
    assert described["l1_object_refs"] == 1
    assert described["failures"] == 1
    assert described["gaps"] == 2
