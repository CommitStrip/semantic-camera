"""真实 L4 融合接入：身份严格、状态如实标注。"""

from __future__ import annotations

from scam.p3_fusion_runner import make_l4_fuser, render_version
from scam.l4_stage import L4Stage


def _context(event=None, **extra):
    base = {"event": event or {"event_id": "e1", "camera_id": "cam1",
                               "run_id": "run1"},
            "observations": [{"object_ref": "cam1:run1:o1",
                              "time_kind": "host_receive"}],
            "l3_branches": (), "failures": (), "gaps": ()}
    base.update(extra)
    return base


def test_real_fuse_produces_text():
    stage = L4Stage("cam1", "run1", "cfg1")
    fuser = make_l4_fuser(stage, config_version="cfg1")
    result = fuser(_context(), None)
    assert result and result.text, "真实 L4 应产出可读记录"
    assert stage.snapshot()["fused"] == 1


def test_missing_identity_returns_none_without_fusing():
    stage = L4Stage("cam1", "run1", "cfg1")
    fuser = make_l4_fuser(stage, config_version="cfg1")
    result = fuser(_context(event={"event_id": "e1"}), None)
    assert result is None
    assert stage.snapshot()["fused"] == 0


def test_identity_mismatch_propagates_rejection():
    """身份不符必须让 L4 拒绝，由 pipeline 记为失败，不得静默出结果。"""
    stage = L4Stage("cam1", "run1", "cfg1")
    fuser = make_l4_fuser(stage, config_version="cfg1")
    mismatched = _context(event={"event_id": "e1", "camera_id": "camX",
                                 "run_id": "run1"})
    try:
        fuser(mismatched, None)
    except Exception as exc:
        assert type(exc).__name__ == "FusionIdentityRejected"
    else:
        raise AssertionError("身份不符不得融合")
    assert stage.snapshot()["identity_rejected"] == 1


def test_partial_status_is_labeled():
    stage = L4Stage("cam1", "run1", "cfg1")
    fuser = make_l4_fuser(stage, config_version="cfg1")
    result = fuser(_context(), None)
    version = stage.versions()[-1]
    # 内部状态枚举不再进正文：用户看到的是"材料不全"，枚举值留在版本里。
    if str(version.status) not in ("complete", "ok"):
        assert "材料不全" in result.text
        # 状态枚举只留在结构化版本里，不进正文。
        assert "融合状态" not in result.text
        assert str(version.status) not in result.text
    # 记录本身带着可追溯的状态与版本号。
    assert result.status == str(version.status)
    assert result.version_id == version.version_id


def test_render_version_none_when_no_items():
    class Empty:
        items = ()
        status = "complete"

    assert render_version(Empty()) is None


def test_render_marks_uncertain_certainty():
    class Item:
        kind = "inference"
        text = "人员手持杯子"
        certainty = "model_inferred"

    class Version:
        items = (Item(),)
        status = "ok"

    rendered = render_version(Version())
    # 确定性标注放句尾且说人话，枚举名不进正文。
    assert "model_inferred" not in rendered
    assert "（模型推断）" in rendered
