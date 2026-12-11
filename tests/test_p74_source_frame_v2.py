# -*- coding: utf-8 -*-
"""第 74 轮 · 条线 D：身份剩余开口的验证与登记（只验证，不改产品）。

本轮不新增产品行为；本文件把四件事锁成可复核的断言：

  1) 同刻多序号 —— 现有钉钟隔离件只证明代码路径。本轮用**隔离适配器**
     （同一采样时刻 3 帧）走真实 analyze_file，在生产库落出「同 observed_at、
     不同 frame_seq」的两条源帧。本文件同时断言：这是隔离适配器证据，
     **不是**现场录像，也没有 analyze_file 原生路径证据。
  2) 周期观察效果归因 —— 带/不带 periodic_observe_s 两组真实 analyze_file
     的读数（触发次数、对象观察条数）可复核；但**仍是 still_open**：
     没有额外检出归因、没有与不开启的重复对照。
  3) 无序号仍可退回 legacy_time_v1 —— 回退显式可见、status 四个回退计数可读；
     本轮实测回退数写清楚（生产三组 0，隔离探针 1）。
  4) 身份库是桩 —— p73/p72 身份库的 model_ref 都是 stub:，只作身份证据。

证据等级：真实 analyze_file + 真实 EventStore + 隔离适配器；provider 是桩，
因此本文件不证明检测精度 / 理解质量 / 成本。
"""

from __future__ import annotations

import json
import os

import pytest

EVID = r"/tmp/scam-dsh/p74-20261129-evidence"
RAW_JSON = os.path.join(EVID, "p74-d-identity-raw.json")
SAME_INSTANT_JSON = os.path.join(EVID, "p74-d-same-instant-v2.json")
WORK_RECORD = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "work", "p74-source-frame-v2.json")

MATCH_RULE_FRAME_SEQ = "exact_frame_seq"
SOURCE_ID_KIND_V2 = "frame_seq_v2"
SOURCE_ID_KIND_LEGACY = "legacy_time_v1"
FRAME_SEQ_SOURCE_CAPTURE = "capture_explicit"


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


# =====================================================================
# 0. 记录本身：schema 与「不宣布已解」的口径
# =====================================================================

def test_work_record_schema_and_scope():
    record = _load(WORK_RECORD)
    assert record["schema"] == "p74-source-frame-v2/1", record.get("schema")
    keys = [item["key"] for item in record["items"]]
    assert keys == ["same_instant_multi_sequence",
                    "periodic_observe_attribution",
                    "legacy_time_fallback_visible",
                    "identity_db_is_stub"], keys
    # 本轮只写测试与记录，产品文件由别的条线在改
    assert record["write_scope"]["product_files_touched"] == [], record["write_scope"]


def test_record_does_not_overclaim_still_open_items():
    record = _load(WORK_RECORD)
    by_key = {item["key"]: item for item in record["items"]}
    assert by_key["periodic_observe_attribution"]["status"] == "still_open"
    assert by_key["same_instant_multi_sequence"]["status"] == "closed_as_registered_gap"
    open_items = " ".join(record["still_open_overall"])
    assert "同刻多序号" in open_items, open_items
    assert "效果归因" in open_items, open_items


# =====================================================================
# 1. 同刻多序号：隔离适配器走真实 analyze_file，落在生产库
# =====================================================================

def test_same_instant_pairs_are_persisted_with_distinct_sequence():
    """同一采样时刻的两帧：在生产库里必须仍是两个不同身份。

    这是**隔离适配器**证据：真实文件分析每帧读帧时间必增，同刻造不出来。
    """
    record = _load(SAME_INSTANT_JSON)
    assert record["not_field_recording"] is True, record
    assert record["adapter"] == "isolated_same_instant_adapter", record
    pairs = record["same_instant_pairs"]
    assert len(pairs) == 1, pairs
    pair = pairs[0]
    assert pair["observed_at"] == 100.0, pair
    assert pair["frame_seq"] == [1, 2], pair
    assert pair["match_rule"] == [MATCH_RULE_FRAME_SEQ,
                                  MATCH_RULE_FRAME_SEQ], pair
    assert pair["frame_seq_source"] == [FRAME_SEQ_SOURCE_CAPTURE,
                                        FRAME_SEQ_SOURCE_CAPTURE], pair
    assert pair["source_id_kind"] == [SOURCE_ID_KIND_V2,
                                      SOURCE_ID_KIND_V2], pair
    # 两个 source_id 必须不同（同刻不合并）
    assert pair["source_id"][0] != pair["source_id"][1], pair


def test_same_instant_run_is_completed_by_real_analyze_file():
    """必须是真的跑过 analyze_file：run 完成、事件闭合、理解被调用两次。"""
    record = _load(SAME_INSTANT_JSON)
    run = record["run"]
    assert run["state"] == "completed", run
    assert run["frames"] == 3, run
    assert run["run_id"].startswith("analyze:"), run
    status = record["status_after_stop"]
    assert status["errors"] == [], status
    assert status["understanding"]["ok"] >= 1, status
    events = record["events"]
    assert len(events) == 1 and events[0]["state"] == "closed", events
    # close 版本的两帧都标了流末（证明走的是生产 close 路径）
    close_version = [v for v in record["versions"] if v["stage"] == "close"]
    assert len(close_version) == 1, record["versions"]
    for frame in close_version[0]["source_frames"]:
        assert frame["close_at_stream_end"] is True, frame


def test_same_instant_development_failure_is_recorded():
    """第一版失败（run_id 不符导致 close 不产生）必须留在记录里，不掩盖。"""
    record = _load(SAME_INSTANT_JSON)
    failure = record["development_failure_kept"]
    assert "run_id" in failure["what"], failure
    assert os.path.isfile(failure["log"]), failure["log"]


def test_no_native_same_instant_evidence_claim():
    """如实登记开口：没有 analyze_file 原生 / 现场的 同刻多序号证据。"""
    record = _load(WORK_RECORD)
    item = [i for i in record["items"]
            if i["key"] == "same_instant_multi_sequence"][0]
    assert "not_claimed" in item and item["not_claimed"], item
    joined = " ".join(item["not_claimed"])
    assert "现场" in joined, joined
    assert "原生" in joined, joined


# =====================================================================
# 2. 周期观察：两个读数可复核，但仍是 still_open（不做效果归因）
# =====================================================================

def test_periodic_trigger_count_and_object_observations_are_readable():
    record = _load(RAW_JSON)
    with_periodic = record["periodic"]["with_periodic"]
    without_periodic = record["periodic"]["without_periodic"]
    # 触发次数：开启组有、关闭组没有
    assert with_periodic["status_after_stop"]["periodic_observe_count"], \
        with_periodic["status_after_stop"]
    assert sum(with_periodic["status_after_stop"]
               ["periodic_observe_count"].values()) == 24, with_periodic
    assert without_periodic["status_after_stop"]["periodic_observe_count"] == {}, \
        without_periodic["status_after_stop"]
    # 对象观察条数：两组都要有读数（不能拿"没统计"当 0）
    assert with_periodic["object_observations"] > 0, with_periodic
    assert without_periodic["object_observations"] > 0, without_periodic
    assert with_periodic["run"]["state"] == "completed", with_periodic["run"]
    assert without_periodic["run"]["state"] == "completed", without_periodic["run"]


def test_periodic_difference_is_not_claimed_as_effect():
    """两组读数差 ≠ 效果证明：记录里必须写明缺什么。"""
    record = _load(WORK_RECORD)
    item = [i for i in record["items"]
            if i["key"] == "periodic_observe_attribution"][0]
    assert item["status"] == "still_open", item
    missing = " ".join(item["what_is_missing"])
    for keyword in ("额外检出", "门控跳过", "对照"):
        assert keyword in missing, (keyword, missing)
    assert item["not_claimed"], item


# =====================================================================
# 3. 无序号仍可退回 legacy_time_v1：显式可见 + 计数可读
# =====================================================================

def test_legacy_fallback_stays_explicit_and_counted():
    record = _load(RAW_JSON)
    probe = record["legacy_fallback"]
    legacy = probe["legacy_record"]
    assert legacy["source_id_kind"] == SOURCE_ID_KIND_LEGACY, legacy
    assert legacy["frame_seq"] is None, legacy
    assert legacy["frame_seq_source"] == "none", legacy
    # 时间形态的身份串仍然给出来（置 None 才是丢失可见性）
    assert legacy["source_id"].startswith("frame:camF:runF:"), legacy
    # 仍然是"判过"的结论，没有被降成 unmatched
    assert legacy["match_status"] != "unmatched", legacy
    before = probe["status_after_legacy"]
    assert before["legacy_time_fallbacks"] == {"camF": 1}, before
    assert before["legacy_time_fallback_total"] == 1, before
    assert before["legacy_time_fallback_ratio"] == 1.0, before
    assert before["source_frame_records_total"] == 1, before


def test_ring_lookup_reduces_fallback_ratio_this_round():
    """环里带序号的帧不回落：比率 1.0 → 0.5。"""
    record = _load(RAW_JSON)
    probe = record["legacy_fallback"]
    ring = probe["ring_record"]
    assert ring["source_id_kind"] == SOURCE_ID_KIND_V2, ring
    assert ring["frame_seq"] == 42, ring
    assert ring["frame_seq_source"] == "ring_lookup", ring
    after = probe["status_after_ring"]
    assert after["legacy_time_fallbacks"] == {"camF": 1}, after
    assert after["legacy_time_fallback_ratio"] == 0.5, after
    assert after["source_frame_records_total"] == 2, after


def test_this_round_production_fallback_counts_are_zero():
    """本轮三组真实 analyze_file 的回退数都是 0（0 也要写出来）。"""
    record = _load(RAW_JSON)
    groups = [
        record["periodic"]["with_periodic"],
        record["periodic"]["without_periodic"],
        record["same_instant"],
    ]
    for group in groups:
        status = group["status_after_stop"]
        assert status["legacy_time_fallbacks"] in ({}, {"file-07213e35": 0}), status
        assert status["legacy_time_fallback_total"] == 0, status
        assert status["legacy_time_fallback_ratio"] == 0.0, status
        assert status["source_frame_records_total"] >= 1, status


# =====================================================================
# 4. 身份库是桩：只作身份证据
# =====================================================================

def test_identity_dbs_are_stub_providers():
    record = _load(RAW_JSON)
    stub = record["identity_stub"]
    for tag in ("p73", "p72"):
        entry = stub[tag]
        refs = [row["model_ref"] for row in entry["description_model_refs"]]
        attempts = [row["model_ref"] for row in entry["attempt_model_refs"]]
        assert refs and all(str(r).startswith("stub:") for r in refs), entry
        assert attempts and all(str(r).startswith("stub:") for r in attempts), entry
    assert any("p73-d-identity" in str(row["model_ref"])
               for row in stub["p73"]["description_model_refs"]), stub["p73"]
    assert any("p72-d-identity" in str(row["model_ref"])
               for row in stub["p72"]["description_model_refs"]), stub["p72"]


def test_identity_dbs_are_not_quality_evidence():
    record = _load(WORK_RECORD)
    item = [i for i in record["items"] if i["key"] == "identity_db_is_stub"][0]
    assert item["status"] == "closed", item
    not_claimed = " ".join(item["not_claimed"])
    for keyword in ("检测精度", "理解质量", "成本"):
        assert keyword in not_claimed, (keyword, not_claimed)


# =====================================================================
# 5. 已接受口径没有被本轮改坏
# =====================================================================

def test_accepted_identity_dbs_unchanged():
    """p72 5/5 与 p73 carry_basis=frame_seq 仍在（本轮只读复核）。"""
    record = _load(WORK_RECORD)
    accepted = record["accepted_and_unchanged"]
    p72 = accepted["p72_identity_db"]
    assert p72["source_frames_total"] == 5, p72
    assert p72["match_rule"] == {MATCH_RULE_FRAME_SEQ: 5}, p72
    assert p72["frame_seq_source"] == {FRAME_SEQ_SOURCE_CAPTURE: 5}, p72
    assert p72["source_id_kind"] == {SOURCE_ID_KIND_V2: 5}, p72
    p73 = accepted["p73_identity_db"]
    assert p73["source_id_kind"] == {SOURCE_ID_KIND_V2: 6}, p73
    assert p73["carry_basis"].get("frame_seq") == 1, p73


def test_scope_declares_what_is_not_proven():
    record = _load(WORK_RECORD)
    not_proven = " ".join(record["not_proven"])
    for keyword in ("现场", "原生", "效果归因", "检测精度", "长跑"):
        assert keyword in not_proven, (keyword, not_proven)
