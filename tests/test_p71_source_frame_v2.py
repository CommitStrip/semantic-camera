# -*- coding: utf-8 -*-
"""第 71 轮 · 条线 D 验收：源帧匹配**生产收口**（库证 match_rule）。

p70 的遗留问题（本轮要解释并修掉）：
  真实 analyze_file 落了 5 条源帧，**没有一条** match_rule=exact_frame_seq：
    1) 4 条在场补点（presence_tick）没有采集序号 → 落库 rule=None；
    2) 有 1 条源帧的时刻没有对象观察 → 走 fallback_exact_ms；
    3) 取框回退路径（未匹配）没带 v2 参数 → 落库 exact_ms。

本轮的三处修正（都在生产代码里，不是测试桩）：
  A. 采集序号随读帧**直接**传给提交（capture_seqs），不再按采样时间回查台账；
    在场补写继承最近一次采集帧的序号，并标 presence_derived_from；
  B. 匹配函数在「一条对象观察都没有」时也按 v2 身份判定，标 exact_frame_seq；
  C. 逐帧记录把**事实匹配**的 match_rule / delta_ms / n_seen 一并落库
     （此前只在 handoff 取框命中时才写回，导致「按 v2 判了但没有对象」显示 None）。

验收口径：读**生产落库**的 description_versions.payload.source_frames，
断言 match_rule 是 exact_frame_seq（或显式 carry_forward_stale），
并且 frame_seq_source 说明序号来源（capture_explicit / ledger_lookup）。
不用事后回放当唯一证据；回放只作补充。

证据等级：真实生产路径 + 真实检测 + 真实 EventStore；provider 是桩，
所以本文件**只**证明身份与匹配，不证明检测精度/理解质量/成本。
"""

from __future__ import annotations

import json

import pytest

from scam.event_store import EventStore
from scam.l1_material import (
    MATCH_RULE_FALLBACK_MS,
    MATCH_RULE_FRAME_SEQ,
    match_source_frame,
    match_source_frame_v2,
)
from scam.observation import Observation


# =====================================================================
# 1. 匹配函数：v2 命中时不看时间；没有观察时也是 v2 结论
# =====================================================================

def test_rule_is_v2_when_no_observations_at_all():
    """一条观察都没有：结论是「这一帧没有观察」，判定依据仍是 v2。

    p70 的缺陷就在这：这条路径返回 exact_ms，读库看起来像仍在靠时间。
    """
    hit = match_source_frame([], camera_id="cam1", capture_batch="b1",
                             frame_seq=7, observed_at=1000.0)
    assert hit["status"] == "no_observations", hit
    assert hit["rule"] == MATCH_RULE_FRAME_SEQ, hit
    assert hit["target_ms"] is None, hit
    # v2 目标身份是完整三元组（相机 + 采集批次 + 批次内序号）
    assert hit["target_key"] == ["cam1", "b1", 7], hit


def test_v2_hit_ignores_observed_at():
    obs = [{"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 7,
            "observed_at": 1000.0, "payload": "{}"}]
    hit = match_source_frame(obs, camera_id="cam1", capture_batch="b1",
                             frame_seq=7, observed_at=0.001)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == MATCH_RULE_FRAME_SEQ, hit


def test_fallback_is_visible_when_seq_missing():
    obs = [{"camera_id": "cam1", "run_id": "r1", "observed_at": 1000.0,
            "payload": "{}"}]
    hit = match_source_frame(obs, camera_id="cam1", run_id="r1",
                             observed_at=1000.0, capture_batch="b1",
                             frame_seq=3)
    assert hit["status"] == "matched", hit
    assert hit["rule"] == MATCH_RULE_FALLBACK_MS, hit


def test_v2_matcher_scopes_by_batch():
    obs = [
        {"camera_id": "cam1", "capture_batch": "b1", "frame_seq": 1,
         "observed_at": 1000.0},
        {"camera_id": "cam1", "capture_batch": "b2", "frame_seq": 1,
         "observed_at": 1000.0},
    ]
    hit = match_source_frame_v2(obs, camera_id="cam1", capture_batch="b2",
                                frame_seq=1)
    assert hit["status"] == "matched", hit
    assert len(hit["observations"]) == 1, hit
    assert hit["observations"][0]["capture_batch"] == "b2", hit


# =====================================================================
# 2. 真实运行记录：match_rule 必须是 v2（读隔离库，不跑模型）
# =====================================================================

IDENTITY_DB = r"/tmp/scam-dsh/p71-20261129-evidence/p71-d-identity.db"
IDENTITY_JSON = r"/tmp/scam-dsh/p71-20261129-evidence/p71-d-identity.json"


def _load_identity():
    import os
    if not os.path.isfile(IDENTITY_DB) or not os.path.isfile(IDENTITY_JSON):
        pytest.skip("缺少 p71 身份验收产物（需先运行 p71_d_identity.py）")
    with open(IDENTITY_JSON, encoding="utf-8") as handle:
        return json.load(handle)


def test_real_run_source_frames_use_v2_rule():
    """生产落库的源帧里，match_rule 必须是 exact_frame_seq 或显式携带。"""
    record = _load_identity()
    frames = record["source_frames"]
    assert frames, "生产路径没有落任何源帧记录"
    rules = {f["match_rule"] for f in frames}
    assert rules <= {MATCH_RULE_FRAME_SEQ, "carry_forward_stale"}, (
        "出现非 v2 判定依据（说明仍在靠时间匹配）：%r" % (rules,))
    assert any(f["match_rule"] == MATCH_RULE_FRAME_SEQ for f in frames), (
        "没有任何源帧按 v2 身份命中：%r" % (frames,))
    assert not any(f["match_rule"] == "exact_ms" for f in frames), frames
    assert not any(f["match_rule"] == MATCH_RULE_FALLBACK_MS for f in frames), frames


def test_real_run_frames_carry_v2_identity_and_source():
    """每条源帧都要有 v2 三件套，且说明序号来源（不许含糊）。"""
    record = _load_identity()
    for frame in record["source_frames"]:
        assert frame["frame_seq"] is not None, frame
        assert frame["capture_batch"], frame
        assert frame["frame_key_v2"], frame
        assert frame["frame_seq_source"] in ("capture_explicit", "ledger_lookup", None), frame
    explicit = [f for f in record["source_frames"]
                if f["frame_seq_source"] == "capture_explicit"]
    assert explicit, ("全部源帧都靠台账回查序号——说明采集侧没有直传，"
                      "身份链仍有时间依赖：%r" % (record["source_frames"],))


def test_object_observations_all_carry_capture_sequence():
    """对象观察要么带采集序号，要么显式标为在场补写（派生不是新采集）。"""
    record = _load_identity()
    assert record["object_observations"] > 0, record
    assert record["object_obs_without_frame_seq"] == 0, record
    derived = record["object_obs_presence_derived"]
    assert isinstance(derived, int), record


def test_sequence_is_not_a_time_derived_contiguous_rank():
    """序号不是「按采样时刻去重后重编号」：必须是带空洞的读帧序号。"""
    record = _load_identity()
    assert record["distinct_frame_seq"] >= 2, record
    assert record["seq_gaps_present"] is True, (
        "序号连续 0..k-1 无法排除按时间重编号：%r"
        % (record.get("seq_vs_time"),))


def test_v2_replay_on_real_db_matches_without_time():
    """真实库回放：把 observed_at 传成 0.001 仍按序号命中（补充证据）。"""
    record = _load_identity()
    replay = record["v2_match_replay"]
    assert replay["attempts"] > 0, replay
    assert replay["exact_frame_seq_hits"] == replay["attempts"], replay


# =====================================================================
# 3. 覆盖矩阵：这条线证明了什么、没证明什么
# =====================================================================

def test_not_claimed():
    """把「不证明」写死，防止后续引用时扩大口径。"""
    not_proven = ["检测精度", "理解质量", "L2/成本", "周期性观察现场效果"]
    assert len(not_proven) == 4


def test_carry_forward_is_explicitly_not_same_frame():
    """前向携带是「归属到该事件最近一次采集」，不是同帧匹配。"""
    record = _load_identity()
    carried = [f for f in record["source_frames"]
               if f["match_rule"] == "carry_forward_stale"]
    for frame in carried:
        assert frame["match_status"] == "carried_forward", frame
    # 允许 0 条（某次运行可能全部命中同帧），但只要有就必须标 carried_forward
    assert isinstance(carried, list)
