"""对象引用身份解析失败回归：文件分析 / 实时 / 跨相机 / 跨运行。

失败回归背景（2026-11-15 实测）：
    文件分析运行的身份是 camera_id="file-<hex8>"、run_id="analyze:<hex16>"
    （见 scam/win11_convergence.py:analyze_run_identity），对象观察的引用
    由 convergence_detection 拼成 "{camera_id}:{run_id}:{track_id}"。
    object_ref_camera_run 只认 "run:<camera>:<digits>" 与"简单 run_id"两种
    形态，analyze 形态落到回退分支被截成 "analyze"，与真实 run_id
    "analyze:<hex16>" 永不相等 → L4Stage._check_material_identity 抛
    FusionIdentityRejected，文件分析里凡带对象观察的事件都产不出 L4。

本文件覆盖四类：文件分析、实时模式、跨相机、跨运行。跨相机/跨运行的
拒绝是**红线**，必须继续拒绝（不放宽身份校验）。
"""

from __future__ import annotations

import pytest

from scam.win11_l4 import L4Stage
from scam.win11_l4_contract import FusionIdentityRejected, object_ref_camera_run

ANALYZE_CAM = "file-693b85cd"
ANALYZE_RUN = "analyze:693b85cdef0dbf16"
LIVE_CAM = "tpl"
LIVE_RUN = "run:tpl:1794737291393"


# ---- 一、解析器：文件分析形态必须解出完整 run_id -------------------------------

def test_analyze_run_id_parsed_in_full():
    """文件分析的对象引用必须解出完整 "analyze:<hex16>"，不能截成 "analyze"。"""
    ref = "%s:%s:1" % (ANALYZE_CAM, ANALYZE_RUN)
    assert object_ref_camera_run(ref) == (ANALYZE_CAM, ANALYZE_RUN)


def test_analyze_run_id_with_high_track_index():
    """track 号不是个位数时同样要正确（不能靠"取前两段"碰巧对上）。"""
    ref = "%s:%s:17" % (ANALYZE_CAM, ANALYZE_RUN)
    assert object_ref_camera_run(ref) == (ANALYZE_CAM, ANALYZE_RUN)


def test_analyze_hex_digest_is_not_truncated():
    """换个 digest 也要解出完整值，证明不是针对某个样例硬编码。"""
    ref = "file-00000000:analyze:0123456789abcdef:3"
    assert object_ref_camera_run(ref) == ("file-00000000",
                                          "analyze:0123456789abcdef")


def test_live_run_id_still_parsed():
    """实时形态回归：不能被新分支破坏。"""
    assert object_ref_camera_run("%s:%s:1" % (LIVE_CAM, LIVE_RUN)) == (
        LIVE_CAM, LIVE_RUN)


def test_simple_run_id_still_parsed():
    assert object_ref_camera_run("cam1:run1:track:7") == ("cam1", "run1")


def test_plain_and_empty_refs_still_return_none():
    assert object_ref_camera_run("ref1") is None
    assert object_ref_camera_run("") is None


def test_legacy_run_id_parsed():
    """历史导入的运行标识也是 "{prefix}:{hex16}" 形态。"""
    ref = "file-abc12345:legacy:0123456789abcdef:1"
    assert object_ref_camera_run(ref) == ("file-abc12345",
                                          "legacy:0123456789abcdef")


# ---- 二、L4 身份复核：文件分析模式必须放行 -------------------------------------

def _fusion_input(camera_id, run_id, window_id, object_refs):
    from scam.p3_fusion import build_fusion_input
    event = {"event_id": window_id, "camera_id": camera_id,
             "run_id": run_id}
    observations = [{"object_ref": ref, "time_kind": "media"}
                    for ref in object_refs]
    return build_fusion_input(event=event, observations=observations,
                              config_version="convergence-v1")


def test_analyze_object_ref_fuses_successfully():
    """文件分析 + 带对象引用 → 必须能融合（这正是本缺陷的失败点）。"""
    obj_ref = "%s:%s:1" % (ANALYZE_CAM, ANALYZE_RUN)
    fus = _fusion_input(ANALYZE_CAM, ANALYZE_RUN, "evt-analyze", [obj_ref])
    assert fus is not None
    stage = L4Stage(ANALYZE_CAM, ANALYZE_RUN, "convergence-v1")
    version = stage.fuse(fus)
    assert version is not None
    assert stage.snapshot()["identity_rejected"] == 0


def test_live_object_ref_fuses_successfully():
    """实时模式 + 带对象引用 → 融合成功（回归）。"""
    obj_ref = "%s:%s:1" % (LIVE_CAM, LIVE_RUN)
    fus = _fusion_input(LIVE_CAM, LIVE_RUN, "evt-live", [obj_ref])
    stage = L4Stage(LIVE_CAM, LIVE_RUN, "convergence-v1")
    assert stage.fuse(fus) is not None
    assert stage.snapshot()["identity_rejected"] == 0


# ---- 三、跨相机 / 跨运行：必须继续拒绝（红线，不放宽） ---------------------------

def test_cross_camera_object_ref_rejected():
    """别的相机的对象引用 → 仍然拒绝，不放宽。"""
    foreign = "file-ffffffff:%s:1" % (ANALYZE_RUN,)
    fus = _fusion_input(ANALYZE_CAM, ANALYZE_RUN, "evt-x", [foreign])
    stage = L4Stage(ANALYZE_CAM, ANALYZE_RUN, "convergence-v1")
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(fus)
    assert stage.snapshot()["identity_rejected"] == 1


def test_cross_run_object_ref_rejected():
    """同相机、不同运行的对象引用 → 仍然拒绝，不放宽。"""
    foreign = "%s:analyze:ffffffffffffffff:1" % (ANALYZE_CAM,)
    fus = _fusion_input(ANALYZE_CAM, ANALYZE_RUN, "evt-y", [foreign])
    stage = L4Stage(ANALYZE_CAM, ANALYZE_RUN, "convergence-v1")
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(fus)
    assert stage.snapshot()["identity_rejected"] == 1


def test_cross_mode_object_ref_rejected():
    """把实时形态的引用塞进文件分析的窗口 → 同样拒绝。"""
    foreign = "%s:%s:1" % (LIVE_CAM, LIVE_RUN)
    fus = _fusion_input(ANALYZE_CAM, ANALYZE_RUN, "evt-z", [foreign])
    stage = L4Stage(ANALYZE_CAM, ANALYZE_RUN, "convergence-v1")
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(fus)


def test_analyze_ref_rejected_for_live_window():
    """反向：文件分析形态的引用塞进实时窗口 → 拒绝（不是单向放行）。"""
    foreign = "%s:%s:1" % (ANALYZE_CAM, ANALYZE_RUN)
    fus = _fusion_input(LIVE_CAM, LIVE_RUN, "evt-w", [foreign])
    stage = L4Stage(LIVE_CAM, LIVE_RUN, "convergence-v1")
    with pytest.raises(FusionIdentityRejected):
        stage.fuse(fus)


def test_unparseable_ref_is_not_treated_as_mismatch():
    """解不出的引用（不可判）既不伪造拒绝也不伪造放行：不参与身份比对。"""
    fus = _fusion_input(ANALYZE_CAM, ANALYZE_RUN, "evt-u", ["opaque-ref-9"])
    stage = L4Stage(ANALYZE_CAM, ANALYZE_RUN, "convergence-v1")
    assert stage.fuse(fus) is not None
    assert stage.snapshot()["identity_rejected"] == 0
