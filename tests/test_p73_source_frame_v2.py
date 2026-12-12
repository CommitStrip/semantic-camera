# -*- coding: utf-8 -*-
"""第 73 轮 · 条线 D：身份收剩余开口（不回改已接受部分）。

p72 已接受、本轮**不回改**的结论：
  生产库 5/5 源帧 match_rule=exact_frame_seq、frame_seq_source=capture_explicit、
  source_id_kind=frame_seq_v2。本轮只处理剩下的五个开口：

  1) 无序号时仍退回 legacy_time_v1（已知回退）——
     (a) 回退必须仍然显式可见（source_id_kind=legacy_time_v1，不冒充 v2）；
     (b) 增加**回退计数** legacy_time_fallbacks（status() 可读）；
     (c) 记录里说明为什么不能让这种情况直接 unmatched。
  2) 前向沿用仍有 sample_time_only 分支 ——
     (a) 触发条件写清； (b) carry_basis 真的落库可见； (c) 统计验收跑出现次数。
  3) _nearest_stale_match 回调可能只传 observed_at ——
     改成把**候选观察自己的** capture_batch/frame_seq 传进去，回退命中时
     内层规则是 exact_frame_seq 而不是 exact_ms；用测试锁住。
  4) _source_frame_records 的 docstring 仍写旧身份（(camera, run, 采样时刻)）——
     必须改成与实现一致：v2 优先、v1 回退、source_id_kind 标注。
  5) 周期性全画面观察缺现场计数 —— 只做**计数证据**，不重新实现能力。

验收口径（任务书要求）：**只看生产落库**的 match_rule / frame_seq_source /
source_id_kind；回放与单元探针只作补充证据。

证据等级：真实 analyze_file + 真实检测 + 真实 EventStore；provider 是桩，
因此本文件只证明身份与匹配，**不**证明检测精度 / 理解质量 / 成本。
"""

from __future__ import annotations

import json
import os
import time

import numpy as np
import pytest

from scam.l1_material import (
    MATCH_RULE_FALLBACK_MS,
    MATCH_RULE_FRAME_SEQ,
    match_source_frame,
)
from scam.understanding_worker import _nearest_stale_match

EVID = r"/tmp/scam-dsh/p73-20261129-evidence"
IDENTITY_JSON = os.path.join(EVID, "p73-d-identity.json")
IDENTITY_DB = os.path.join(EVID, "p73-d-identity.db")

FRAME_W, FRAME_H = 640, 360


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _frame(seed=0):
    """一张 640x360 合成帧：只为满足生产入口的最小像素门槛。"""
    arr = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    arr[:] = seed % 251
    return arr


# =====================================================================
# 1. 生产落库：身份三字段（验收口径）
# =====================================================================

def test_production_identity_fields_are_all_v2():
    """生产库每条源帧：规则/序号来源/标识种类都必须是 v2 口径。

    p72 的"已接受部分"（5/5 exact_frame_seq）不能被本轮改坏；本轮新增的
    关闭理解入口（流末帧）也必须走同一口径。
    """
    record = _load(IDENTITY_JSON)
    frames = record["source_frames"]
    assert len(frames) >= 5, frames
    for frame in frames:
        assert frame["source_id_kind"] == "frame_seq_v2", frame
        assert frame["frame_seq_source"] == "capture_explicit", frame
        assert frame["frame_seq"] is not None, frame
        assert frame["frame_key_v2"], frame
        assert frame["match_rule"] in (MATCH_RULE_FRAME_SEQ,
                                      "carry_forward_stale"), frame
        # 任何一条都不能退回时间形态
        assert "legacy_time_v1" not in (frame["source_id_kind"],), frame
    counts = record["source_id_kind_counts"]
    assert counts.get("frame_seq_v2", 0) == len(frames), counts
    assert "legacy_time_v1" not in counts, counts
    assert record["frame_seq_source_counts"].get("capture_explicit", 0) == len(frames)


def test_production_no_time_fallback_frames():
    """验收跑里没有一帧靠时间：回退计数必须是 0（不是"没统计"）。"""
    record = _load(IDENTITY_JSON)
    status = record["status_after_stop"]
    assert status["legacy_time_fallbacks"] in ({}, {"file-07213e35": 0}), status
    assert status["legacy_time_fallback_total"] == 0, status
    assert status["source_frame_records_total"] == record["source_frames_total"], status


# =====================================================================
# 2. 第 1 处（a）：v1 回退仍然显式可见，绝不冒充 v2
# =====================================================================

def test_legacy_fallback_is_explicit_not_disguised_as_v2():
    """没有序号且环里也取不到：必须 legacy_time_v1 + fallback_exact_ms。

    这就是"回退仍然可见"的锁：raw 里既有身份种类，也有匹配规则，两者都要
    说明"这一帧是靠时间判的"。同时它**不能**被当成 unmatched——
    (c) 的理由见记录：直接 unmatched 会把"没有身份"误报成"不是同帧"。
    """
    record = _load(IDENTITY_JSON)
    legacy = record["fallback_probe"]["legacy_record"]
    assert legacy["source_id_kind"] == "legacy_time_v1", legacy
    assert legacy["frame_seq"] is None, legacy
    assert legacy["frame_seq_source"] == "none", legacy
    # 时间形态的身份串仍然给出来，不置 None（置 None 才是丢失可见性）
    assert legacy["source_id"].startswith("frame:camF:runF:"), legacy
    # 仍是"判过、且确实同帧"的结论：没有被降级成 unmatched
    assert legacy["match_rule"] == MATCH_RULE_FALLBACK_MS, legacy
    assert legacy["match_status"] == "confirmed", legacy
    assert legacy["facts"], legacy


# =====================================================================
# 3. 第 1 处（b）：回退计数在 status() 可读（还剩多少帧在靠时间）
# =====================================================================

def test_status_exposes_legacy_time_fallback_counter():
    record = _load(IDENTITY_JSON)
    probe = record["fallback_probe"]
    after_legacy = probe["status_after_legacy"]
    assert after_legacy["legacy_time_fallbacks"] == {"camF": 1}, after_legacy
    assert after_legacy["legacy_time_fallback_total"] == 1, after_legacy
    assert after_legacy["source_frame_records_total"] == 1, after_legacy
    assert after_legacy["legacy_time_fallback_ratio"] == 1.0, after_legacy
    # 后来那一帧由帧环取回序号（v2），比率随之下降——计数不是"一次性快照"
    after_ring = probe["status_after_ring"]
    assert after_ring["legacy_time_fallback_total"] == 1, after_ring
    assert after_ring["source_frame_records_total"] == 2, after_ring
    assert after_ring["legacy_time_fallback_ratio"] == 0.5, after_ring


def test_status_fields_exist_without_any_delivery(tmp_path):
    """运行时刚起来、还没交付过源帧：字段必须在，比率是 None 而不是 0.0。

    0.0 会被读成"零回退"="已收口"，那是把"没统计"说成"没问题"。
    """
    from scam.nvr_runtime import ConvergenceRuntime

    runtime = ConvergenceRuntime([{"id": "cam-empty", "source": "synthetic"}],
                                 event_db=str(tmp_path / "empty.db"))
    try:
        status = runtime.status()
        assert status["legacy_time_fallbacks"] == {}, status
        assert status["legacy_time_fallback_total"] == 0, status
        assert status["source_frame_records_total"] == 0, status
        assert status["legacy_time_fallback_ratio"] is None, status
    finally:
        runtime.stop()


def test_ring_lookup_reduces_legacy_fallbacks():
    """第 1 处"进一步减少回退"：环里带着序号时按帧对象同一性取回，回退不涨。"""
    record = _load(IDENTITY_JSON)
    ring = record["fallback_probe"]["ring_record"]
    assert ring["frame_seq_source"] == "ring_lookup", ring
    assert ring["source_id_kind"] == "frame_seq_v2", ring
    assert ring["frame_seq"] == 42, ring
    # 覆盖率：2 条交付记录里 1 条靠环取回序号，回退率从 1.0 降到 0.5
    probe = record["fallback_probe"]
    assert probe["status_after_ring"]["legacy_time_fallback_ratio"] == 0.5, probe


# =====================================================================
# 4. 第 2 处：前向沿用（carry_forward_stale）的判据来源
# =====================================================================

def test_carry_basis_is_persisted_in_payload():
    """(b) carry_basis / carry_match_rule / carry_from_frame_seq 必须落库。

    p72 只把 carry_basis 放进内存 match 字典，payload 里查不到——本轮补上。
    断言读的是**生产 worker 落库的描述 payload**，不是 helper 返回值。
    """
    record = _load(IDENTITY_JSON)
    probe = record["carry_probe"]["with_frame_seq"]
    carried = probe["carried_entries"]
    assert carried, probe["source_frames"]
    entry = carried[0]
    assert entry["carry_basis"] == "frame_seq", entry
    assert entry["carry_match_rule"] == MATCH_RULE_FRAME_SEQ, entry
    assert entry["carry_from_frame_seq"] == 5, entry
    # 同一条记录的外层规则仍然是既有契约名
    outer = [f for f in probe["source_frames"]
             if f["match_status"] == "carried_forward"][0]
    assert outer["match_rule"] == "carry_forward_stale", outer


def test_sample_time_only_is_labelled_and_persisted():
    """(a)(b) 候选里一条序号都没有时才走 sample_time_only，并且落库可见。

    触发条件是死的：目标帧没有采集序号，或候选观察里一条序号都没有。
    这里连身份带观察一起造，确认：carry_basis=sample_time_only、
    carry_match_rule=exact_ms（内层确实退回时间）、carry_from_frame_seq=None。
    """
    record = _load(IDENTITY_JSON)
    probe = record["carry_probe"]["without_frame_seq"]
    carried = probe["carried_entries"]
    assert carried, probe["source_frames"]
    entry = carried[0]
    assert entry["carry_basis"] == "sample_time_only", entry
    assert entry["carry_match_rule"] == "exact_ms", entry
    assert entry["carry_from_frame_seq"] is None, entry


def test_acceptance_run_sample_time_only_count_is_reported():
    """(c) 本轮验收跑里 sample_time_only 出现几次——0 次也必须写出来。"""
    record = _load(IDENTITY_JSON)
    assert "sample_time_only_in_acceptance_run" in record, sorted(record)
    assert record["sample_time_only_in_acceptance_run"] == 0, record
    # 该跑里确实发生过一次前向沿用，而且它是按序号挑的
    counts = record["carry_basis_counts"]
    assert counts.get("sample_time_only", 0) == 0, counts
    assert counts.get("frame_seq", 0) == record["carry_forward_stale_frames"], counts
    assert record["carry_forward_stale_frames"] >= 1, record


# =====================================================================
# 5. 第 3 处：_nearest_stale_match 必须把候选自己的 v2 身份传下去
# =====================================================================

def _observation(*, camera="cam1", run="run1", at=1000.0, batch=None, seq=None):
    entry = {
        "camera_id": camera, "run_id": run, "kind": "object",
        "observed_at": at, "object_ref": "p1",
        "payload": json.dumps({"bbox": [0.1, 0.1, 0.2, 0.3], "cls": "person"}),
    }
    if batch is not None:
        entry["capture_batch"] = batch
    if seq is not None:
        entry["frame_seq"] = seq
    return entry


def test_nearest_stale_match_passes_candidate_identity():
    """回退命中时内层规则必须是 exact_frame_seq，不是 exact_ms。

    p72 这里只传 observed_at，候选明明有序号也只能按毫秒匹配；于是落库的
    内层规则看起来像"还在靠时间"。本用例直接锁住这个行为。
    """
    sees = [_observation(at=1000.0, batch="run1", seq=5)]
    result = _nearest_stale_match(match_source_frame, sees,
                                  camera_id="cam1", run_id="run1",
                                  before=(10, 1002.0))
    assert result is not None, "前向沿用应当命中"
    stale_at, match, stale_seq, rule, basis = result
    assert stale_at == 1000.0, result
    assert basis == "frame_seq", result
    assert stale_seq == 5, result
    assert rule == "carry_forward_stale", result
    assert match["status"] == "matched", match
    # 关键断言：内层规则是 v2，不是 exact_ms
    assert match["rule"] == MATCH_RULE_FRAME_SEQ, match


def test_nearest_stale_match_time_only_branch_is_reachable():
    """目标帧没有序号时，(seq, at) 元组仍然可用（旧写法在这里永远返回 None）。

    p72 的实现先 float(before)，元组必定 TypeError → 直接 return None，
    两个分支都成了死代码；本用例锁住"元组形式确实能走通"。
    """
    sees = [_observation(at=1000.0)]        # 候选没有序号
    result = _nearest_stale_match(match_source_frame, sees,
                                  camera_id="cam1", run_id="run1",
                                  before=(10, 1002.0))
    assert result is not None, "元组形式的 before 不应被当成坏输入"
    stale_at, match, stale_seq, rule, basis = result
    assert basis == "sample_time_only", result
    assert stale_seq is None, result
    # 内层确实是时间规则（候选没有序号，只能这样），但外层如实标了 sample_time_only
    assert match["rule"] == "exact_ms", match
    assert match["status"] == "matched", match


def test_nearest_stale_match_scalar_before_still_works():
    """旧的标量 before 仍可用（不破坏既有调用与既有测试）。"""
    sees = [_observation(at=1000.0, batch="run1", seq=5)]
    result = _nearest_stale_match(match_source_frame, sees,
                                  camera_id="cam1", run_id="run1",
                                  before=1002.0)
    assert result is not None, result
    assert result[4] == "sample_time_only", result   # 没有目标序号 → 按时间
    assert result[1]["rule"] == MATCH_RULE_FRAME_SEQ, result[1]


def test_nearest_stale_match_does_not_take_future_or_other_scope():
    """纪律不变：只取更早、只取同 camera/run。"""
    sees = [_observation(at=1000.0, batch="run1", seq=5),
            _observation(at=1005.0, batch="run1", seq=9),      # 未来
            _observation(camera="cam2", at=999.0, batch="run2", seq=4)]
    result = _nearest_stale_match(match_source_frame, sees,
                                  camera_id="cam1", run_id="run1",
                                  before=(10, 1002.0))
    assert result is not None, result
    assert result[2] == 5, result      # 只能是被挑中的那一条
    assert result[0] == 1000.0, result


def test_real_db_carry_uses_v2_inner_rule():
    """真实库补充证据：候选自身带序号时，内层规则 exact_frame_seq。"""
    record = _load(IDENTITY_JSON)
    real = record["nearest_stale_on_real_db"]
    with_seq = real["with_candidate_identity"]
    assert with_seq["basis"] == "frame_seq", real
    assert with_seq["inner_rule"] == MATCH_RULE_FRAME_SEQ, real
    assert with_seq["carry_from_frame_seq"] is not None, real
    # 把候选序号全部拿掉之后，才轮到 sample_time_only + exact_ms
    without = real["without_any_sequence"]
    assert without["basis"] == "sample_time_only", real
    assert without["inner_rule"] == "exact_ms", real


# =====================================================================
# 6. 第 4 处：_source_frame_records 的 docstring 与实现一致
# =====================================================================

def test_source_frame_records_docstring_matches_implementation():
    """docstring 不能再写"身份由 (camera, run, 采样时刻) 组成"。"""
    from scam.nvr_runtime import ConvergenceRuntime

    doc = ConvergenceRuntime._source_frame_records.__doc__ or ""
    assert "v2" in doc, doc
    assert "legacy_time_v1" in doc, doc
    assert "source_id_kind" in doc, doc
    assert "frame_seq_source" in doc, doc
    # 旧说法必须消失（那是 p72 之前的口径，与实现矛盾）
    assert "身份由 (camera, run, 采样时刻) 组成" not in doc, doc
    assert "采样时刻) 组成" not in doc, doc


# =====================================================================
# 7. 第 5 处：周期性全画面观察的现场计数（只做计数证据，不重新实现）
# =====================================================================

def test_periodic_observe_trigger_count_from_real_config_run():
    """真实配置（periodic_observe_s>0 的 venue）走 analyze_file：触发次数可读。

    能力已接调度、默认关闭；本轮只补**现场计数**证据，不碰实现。
    """
    record = _load(IDENTITY_JSON)
    periodic = record["periodic_observe"]
    configured = periodic["configured_periodic_observe_s"] or {}
    assert configured, periodic
    assert all(float(v) > 0 for v in configured.values()), configured
    counts = periodic["trigger_count_by_camera"] or {}
    assert counts, periodic
    assert periodic["trigger_total"] == sum(int(v) for v in counts.values())
    assert periodic["trigger_total"] > 0, periodic
    # status() 里能读到同一份计数（不是只留在对象属性上）
    status = record["status_after_stop"]
    assert status["periodic_observe_s"] == configured, status
    assert status["periodic_observe_count"] == counts, status


# =====================================================================
# 8. 口径声明：不证明什么
# =====================================================================

def test_scope_declares_what_is_not_proven():
    record = _load(IDENTITY_JSON)
    text = json.dumps(record.get("not_proven") or [], ensure_ascii=False)
    for item in ("检测精度", "理解质量", "L2/成本"):
        assert item in text, (item, text)

# =====================================================================
# 9. 交付记录：五处 closed/still_open + 回退计数 + not_a_claim
# =====================================================================

WORK_JSON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "work", "p73-source-frame-v2.json")


def test_work_record_has_five_items_and_counters():
    """work/p73-source-frame-v2.json：schema、五处状态、回退计数、not_a_claim。"""
    if not os.path.isfile(WORK_JSON):
        pytest.skip("缺少交付记录：%s" % (WORK_JSON,))
    with open(WORK_JSON, encoding="utf-8") as handle:
        record = json.load(handle)
    assert record["schema"] == "p73-source-frame-v2/1", record.get("schema")
    items = record["five_items"]
    assert [item["id"] for item in items] == [1, 2, 3, 4, 5], items
    for item in items:
        assert item["status"] in ("closed", "still_open"), item
        assert item["id"] in (1, 2, 3, 4, 5), item
    # 回退计数必须写进记录（不是只在 status() 里）
    fallback = record["legacy_time_fallback"]
    assert "legacy_time_fallbacks" in fallback["acceptance_run"], fallback
    assert fallback["acceptance_run"]["legacy_time_fallback_total"] == 0, fallback
    # 为什么不能直接 unmatched（第 1 处 (c)）
    assert "误报" in fallback["why_not_unmatched"], fallback["why_not_unmatched"]
    # sample_time_only 出现次数（0 次也要写）
    assert record["carry_forward"]["sample_time_only_in_acceptance_run"] == 0, record
    # 生产库实测数字
    prod = record["production_db"]
    assert prod["source_frames_total"] == len(prod["source_frames"]), prod
    assert prod["source_id_kind_counts"] == {"frame_seq_v2": prod["source_frames_total"]}, prod
    # 不宣布交付门闭环：not_a_claim 必须非空且明确
    assert record["not_a_claim"], record
    assert "不是" in record["not_a_claim"], record["not_a_claim"]
    assert record["not_proven"], record

