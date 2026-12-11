# -*- coding: utf-8 -*-
"""第 75 轮 · 条线 D：身份剩余开口的**登记**（不回改已接受部分，不宣布闭环）。

本文件把四件事锁成可复核断言，每件事都带 status 与 not_a_claim：

  1) 同刻多序号 —— 没有原生媒体时钟 / 现场生产库证据。p74 的隔离适配器只
     证明代码路径（同 observed_at、不同 frame_seq 能落两条源帧），障碍是
     「文件分析每读一帧，帧时间必增」。本轮只读复述 + 复算，不改产品去造证据。
  2) 周期观察 —— 复述 p74 读数（开启 24 次触发 / 28 条对象观察 / 79.15s；
     关闭 0 次 / 26 条 / 55.45s），并明确「差 2 不能算效果归因」；列出还缺什么。
  3) legacy_time_v1 回退 —— 回退仍显式可见、status 四个回退计数仍可读；
     给出本轮实测回退数。
  4) 身份库是桩 —— p72/p73 的 model_ref 都是 stub:，只作身份证据。

证据等级：本轮**不新增**产品行为；读数来自 p74 生产库的只读复算与本轮重跑
（真检测器 + 桩理解），不证明检测精度 / 理解质量 / 成本 / 长跑。
"""

from __future__ import annotations

import json
import os

import pytest

WORK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORD = os.path.join(WORK, "work", "p75-source-frame-v2.json")
E75 = r"/tmp/scam-dsh/p75-20261129-evidence"
RECOUNT = os.path.join(E75, "logs", "p75_recount.json")
REREAD = os.path.join(E75, "p75-d-reread-raw.json")
FACTS = os.path.join(E75, "p75-d-native-clock-facts.json")

MATCH_RULE_FRAME_SEQ = "exact_frame_seq"
SOURCE_ID_KIND_V2 = "frame_seq_v2"
SOURCE_ID_KIND_LEGACY = "legacy_time_v1"
FRAME_SEQ_SOURCE_CAPTURE = "capture_explicit"
STATUSES = {"closed", "still_open", "closed_as_registered_gap"}


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _item(record, key):
    for item in record["items"]:
        if item["key"] == key:
            return item
    raise AssertionError("记录里没有 %s 项" % (key,))


# ---------------------------------------------------------------- 0 记录本身

def test_record_schema_status_vocabulary_and_scope():
    record = _load(RECORD)
    assert record["schema"] == "p75-source-frame-v2/1", record.get("schema")
    keys = [item["key"] for item in record["items"]]
    assert keys == ["same_instant_multi_sequence",
                    "periodic_observe_attribution",
                    "legacy_time_fallback_visible",
                    "identity_db_is_stub"], keys
    for item in record["items"]:
        assert item["status"] in STATUSES, item
        # 每一项都必须带 not_a_claim，且不是空列表
        assert isinstance(item["not_a_claim"], list) and item["not_a_claim"], item
    # 本轮只写测试与记录
    assert record["write_scope"]["product_files_touched"] == [], record["write_scope"]
    assert "not_design_closed" in record, record.keys()


def test_record_registers_openings_instead_of_closing_them():
    record = _load(RECORD)
    by_key = {item["key"]: item for item in record["items"]}
    # 同刻：登记为「已登记开口」，不是 closed
    assert by_key["same_instant_multi_sequence"]["status"] == \
        "closed_as_registered_gap", by_key["same_instant_multi_sequence"]
    # 周期观察：仍然开
    assert by_key["periodic_observe_attribution"]["status"] == "still_open"
    joined = " ".join(record["still_open_overall"])
    assert "同刻多序号" in joined, joined
    assert "效果归因" in joined, joined


# ------------------------------------------------- 1 同刻多序号（登记开口）

def test_same_instant_has_no_native_clock_or_field_evidence():
    """必须写明：没有原生媒体时钟 / 现场生产库证据。"""
    record = _load(RECORD)
    item = _item(record, "same_instant_multi_sequence")
    evidence = json.dumps(item, ensure_ascii=False)
    for keyword in ("原生媒体时钟", "现场", "隔离适配器"):
        assert keyword in evidence, (keyword, evidence[:400])
    # 该项不得声称已闭环
    assert item["status"] != "closed", item


def test_same_instant_facts_are_restated_as_checkable_numbers():
    """p74 隔离件的事实复述：哪两帧、什么 observed_at、什么 frame_seq。"""
    record = _load(RECORD)
    item = _item(record, "same_instant_multi_sequence")
    facts = item["p74_isolated_adapter_to_restate"]
    assert facts["observed_at"] == 100.0, facts
    assert facts["frame_seq"] == [1, 2], facts
    assert facts["match_rule"] == [MATCH_RULE_FRAME_SEQ, MATCH_RULE_FRAME_SEQ], facts
    assert facts["frame_seq_source"] == [FRAME_SEQ_SOURCE_CAPTURE,
                                         FRAME_SEQ_SOURCE_CAPTURE], facts
    assert facts["source_id_kind"] == [SOURCE_ID_KIND_V2, SOURCE_ID_KIND_V2], facts
    assert facts["source_id"][0] != facts["source_id"][1], facts
    assert facts["not_field_recording"] is True, facts


def test_same_instant_obstacle_is_file_frame_time_increases():
    """障碍要写清楚：文件分析读帧时间必增，所以原生产不出同刻。"""
    record = _load(RECORD)
    item = _item(record, "same_instant_multi_sequence")
    obstacle = json.dumps(item["obstacle"], ensure_ascii=False)
    assert "必增" in obstacle or "单调" in obstacle, obstacle


def test_same_instant_recount_of_p74_db_matches_declared_frames():
    """只读复算 p74 同刻库：三条源帧都在 observed_at=100.0。"""
    recount = _load(RECOUNT)
    same = recount["same_instant"]
    seqs = same["observed_at_to_frame_seqs"]
    assert list(seqs.keys()) == ["100.0"], seqs
    assert seqs["100.0"] == [0, 1, 2], seqs
    assert same["counts"]["source_id_kind"] == {SOURCE_ID_KIND_V2: 3}, same["counts"]
    assert same["counts"]["match_rule"] == {MATCH_RULE_FRAME_SEQ: 3}, same["counts"]


def test_native_file_run_observed_at_strictly_increases():
    """对照：真实 analyze_file 原生路径下，每条采集序号只有一个采样时刻且时间递增。

    判读口径必须按 (frame_seq -> observed_at) 重建时间轴：同一个 frame_seq 会
    出现在多个 description version 里（onset / close 各一条），按行顺序去重会
    把「同一序号出现两次」误读成「同一时刻两个序号」。
    """
    facts = _load(FACTS)
    run = facts["native_run"]
    assert run["run"]["state"] == "completed", run["run"]
    # 没有「同一 observed_at 不同 frame_seq」——这就是原生路径造不出同刻的读数
    assert run["same_observed_at_with_different_frame_seq"] == {}, run
    assert run["conflicting_seq_times"] == [], run
    assert run["axis_strictly_increasing"] is True, run
    assert run["n_frames_in_axis"] >= 4, run


def test_retracted_misread_is_kept_and_labelled():
    """本轮第一版把「同一序号跨 version」误读成「同刻异序」；该读数必须作废并留痕。"""
    raw = _load(REREAD)
    clock = raw["native_clock"]
    # 作废读数确实长这样（按行去重 → 看到重复时刻 + 非单调）
    assert clock["any_duplicate_observed_at"] is True, clock
    assert clock["monotonic_increasing"] is False, clock
    # 记录里必须写明这段作废、并给出正确判读
    record = _load(RECORD)
    item = _item(record, "same_instant_multi_sequence")
    retracted = item["reread_raw_misread_retracted"]
    assert "作废" in retracted["disposition"], retracted
    assert "frame_seq" in retracted["why_wrong"], retracted


def test_this_round_isolated_adapter_is_still_isolated():
    """本轮修正版同刻件仍标 isolated / not_field_recording，不冒充现场。"""
    facts = _load(FACTS)
    same = facts["same_instant_v2"]
    assert same["not_field_recording"] is True, same
    assert same["adapter"] == "isolated_same_instant_adapter", same
    assert same["run"]["state"] == "completed", same["run"]
    pairs = same["same_instant_pairs"]
    assert len(pairs) == 1, pairs
    assert pairs[0]["observed_at"] == 100.0, pairs
    assert pairs[0]["frame_seq"] == [1, 2], pairs


def test_first_attempt_that_only_persisted_one_frame_is_kept():
    """本轮第一版适配器 run_id 不符 → 只落 1 条 onset 源帧；如实留在记录里。

    这一条**不**被读成「同刻对存在」：单帧根本没有第二条可比。
    """
    raw = _load(REREAD)
    same = raw["same_instant"]
    seqs = same["observed_at_to_frame_seqs"]
    assert list(seqs.keys()) == ["100.0"], seqs
    assert seqs["100.0"] == [0], seqs
    assert same["source_frames_total"] == 1, same["source_frames_total"]
    record = _load(RECORD)
    item = _item(record, "same_instant_multi_sequence")
    failure = item["development_failure_kept"]
    assert "run_id" in failure["what"], failure
    assert "1 条 onset" in failure["effect"], failure


# ------------------------------------------------- 2 周期观察（仍开放）

def test_periodic_readouts_match_p74_recorded_numbers():
    """复算 p74 两组库：28 vs 26 条对象观察、24 vs 0 次触发、0 vs 24 次门控跳过。"""
    recount = _load(RECOUNT)
    declared = recount["p74_declared"]
    got = recount["recomputed"]

    assert declared["with_periodic"]["periodic_trigger_total"] == 24, declared
    assert declared["without_periodic"]["periodic_trigger_total"] == 0, declared
    assert declared["with_periodic"]["object_observations"] == 28, declared
    assert declared["without_periodic"]["object_observations"] == 26, declared
    assert declared["with_periodic"]["wall_s"] == 79.15, declared
    assert declared["without_periodic"]["wall_s"] == 55.45, declared

    # 独立复算必须与声明一致
    assert got["with_periodic"]["object_observations"] == 28, got["with_periodic"]
    assert got["without_periodic"]["object_observations"] == 26, got["without_periodic"]
    # 门控跳过：开启组的周期观察把门控跳过来了
    assert got["with_periodic"]["ledger_gated_skips_total"] == 0, got["with_periodic"]
    assert got["without_periodic"]["ledger_gated_skips_total"] == 24, got["without_periodic"]


def test_periodic_two_row_difference_is_not_effect_attribution():
    record = _load(RECORD)
    item = _item(record, "periodic_observe_attribution")
    assert item["status"] == "still_open", item
    delta = item["readouts"]["object_observations_delta"]
    assert delta == 2, item["readouts"]
    joined = json.dumps(item, ensure_ascii=False)
    assert "不能算效果归因" in joined or "不是效果" in joined, joined[:400]
    missing = " ".join(item["what_is_missing"])
    for keyword in ("额外检出", "门控跳过", "n>=2", "长跑"):
        assert keyword in missing, (keyword, missing)


def test_periodic_rerun_this_round_keeps_the_same_shape():
    """本轮重跑：开启组有触发计数、关闭组为空；两组都跑完且有对象观察。"""
    raw = _load(REREAD)
    with_p = raw["periodic"]["with_periodic"]
    without_p = raw["periodic"]["without_periodic"]
    assert with_p["run"]["state"] == "completed", with_p["run"]
    assert without_p["run"]["state"] == "completed", without_p["run"]
    assert sum((with_p["status_after_stop"]["periodic_observe_count"] or {}).values()) > 0, with_p
    assert without_p["status_after_stop"]["periodic_observe_count"] == {}, without_p
    assert with_p["object_observations"] > 0, with_p
    assert without_p["object_observations"] > 0, without_p
    # 重跑不得被当成新的效果证据：记录里必须仍是 still_open
    record = _load(RECORD)
    assert _item(record, "periodic_observe_attribution")["status"] == "still_open"


# ------------------------------------------------- 3 legacy_time_v1 回退

def test_legacy_fallback_stays_explicit_and_counters_readable():
    record = _load(RECORD)
    item = _item(record, "legacy_time_fallback_visible")
    fields = item["counter_fields"]
    for name in ("legacy_time_fallbacks", "legacy_time_fallback_total",
                 "legacy_time_fallback_ratio", "source_frame_records_total"):
        assert name in fields, (name, fields)
    joined = json.dumps(item, ensure_ascii=False)
    assert SOURCE_ID_KIND_LEGACY in joined, joined[:300]


def test_legacy_visibility_probe_this_round_reads_four_counters():
    """本轮只读探针：无序号帧仍显式 legacy_time_v1，四个计数都可读。"""
    raw = _load(REREAD)
    probe = raw["legacy_visibility"]
    legacy = probe["legacy_record"]
    assert legacy["source_id_kind"] == SOURCE_ID_KIND_LEGACY, legacy
    assert legacy["frame_seq"] is None, legacy
    assert legacy["frame_seq_source"] == "none", legacy
    assert legacy["source_id"].startswith("frame:camF:runF:"), legacy
    before = probe["status_after_legacy"]
    assert before["legacy_time_fallbacks"], before
    assert before["legacy_time_fallback_total"] >= 1, before
    assert before["legacy_time_fallback_ratio"] is not None, before
    assert before["source_frame_records_total"] >= 1, before
    # 环里带序号的帧不回落，比率被摊薄而不是被清零
    after = probe["status_after_ring"]
    assert probe["ring_record"]["source_id_kind"] == SOURCE_ID_KIND_V2, probe["ring_record"]
    assert probe["ring_record"]["frame_seq"] == 42, probe["ring_record"]
    assert after["legacy_time_fallback_ratio"] < before["legacy_time_fallback_ratio"], (before, after)


def test_this_round_measured_fallback_count_is_recorded():
    """本轮实测回退数：生产 analyze_file 组为 0，只读探针为 1（不得含糊）。"""
    record = _load(RECORD)
    item = _item(record, "legacy_time_fallback_visible")
    measured = item["measured_this_round"]
    assert measured["production_analyze_file_total"] == 0, measured
    assert measured["isolated_probe_total"] == 1, measured
    assert measured["probe_ratio_after_ring"] < measured["probe_ratio_before_ring"], measured


def test_legacy_zero_is_not_read_as_capability_removed():
    record = _load(RECORD)
    item = _item(record, "legacy_time_fallback_visible")
    joined = " ".join(item["not_a_claim"])
    assert "删除" in joined or "没触发" in joined, joined


# ------------------------------------------------- 4 身份库是桩

def test_identity_dbs_are_stub_only_by_recount():
    recount = _load(RECOUNT)
    for tag in ("p72", "p73"):
        entry = recount["identity"][tag]
        refs = [row["model_ref"] for row in entry["description_model_refs"]]
        attempts = [row["model_ref"] for row in entry["attempt_model_refs"]]
        assert refs and all(str(r).startswith("stub:") for r in refs), entry
        assert attempts and all(str(r).startswith("stub:") for r in attempts), entry
    # payload 里没有第二处 model_ref，可读的模型标识只有那两列的 stub:
    assert recount["identity"]["p72"]["rows_with_payload_model_ref"] == 0
    assert recount["identity"]["p73"]["rows_with_payload_model_ref"] == 0


def test_identity_stub_item_carries_not_a_claim():
    record = _load(RECORD)
    item = _item(record, "identity_db_is_stub")
    joined = " ".join(item["not_a_claim"])
    for keyword in ("检测精度", "理解质量", "成本"):
        assert keyword in joined, (keyword, joined)


def test_accepted_identity_readouts_unchanged_by_this_line():
    """已接受部分只读复核：p72 5/5，p73 5 exact + 1 carry_forward_stale。"""
    recount = _load(RECOUNT)
    p72 = recount["identity"]["p72"]
    assert p72["source_frames_total"] == 5, p72["source_frames_total"]
    assert p72["counts"]["match_rule"] == {MATCH_RULE_FRAME_SEQ: 5}, p72["counts"]
    assert p72["counts"]["frame_seq_source"] == {FRAME_SEQ_SOURCE_CAPTURE: 5}, p72["counts"]
    assert p72["counts"]["source_id_kind"] == {SOURCE_ID_KIND_V2: 5}, p72["counts"]

    p73 = recount["identity"]["p73"]
    assert p73["source_frames_total"] == 6, p73["source_frames_total"]
    # 注意：不是 6/6 exact_frame_seq
    assert p73["counts"]["match_rule"] == {MATCH_RULE_FRAME_SEQ: 5,
                                           "carry_forward_stale": 1}, p73["counts"]
    assert p73["counts"]["source_id_kind"] == {SOURCE_ID_KIND_V2: 6}, p73["counts"]
    assert p73["counts"]["carry_basis"] == {"none": 5, "frame_seq": 1}, p73["counts"]


def test_record_scope_declares_what_is_not_proven():
    record = _load(RECORD)
    not_proven = " ".join(record["not_proven"])
    for keyword in ("同刻", "效果归因", "检测精度", "理解质量", "长跑"):
        assert keyword in not_proven, (keyword, not_proven)
