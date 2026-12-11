# -*- coding: utf-8 -*-
"""第 74 轮 · 条线 C 验收：让**事件过程中有框的帧**真正进入 L2/L3 源帧。

p73 已接受（不回改）：stream_end 关闭放行；那一次 B 组 L2 真的跑过
（3718 ms / 关系 10 / 送出 1 张图）。但只修了关闭那一次，且关闭时拿的是
「峰值帧 + 结束帧」——两者都可能没有已确认对象观察（p73 实测 seq=36 没有框）。

本轮修法：读帧线程记住「最近一次真的检出对象框的帧」（_last_boxed），
关闭时把它**放在源帧列表最后一位**（worker 的 handoff 以 records[-1] 为主取框），
并标 close_source="last_boxed_frame" / boxed_frame_objects=N。

验收只看生产库：description_versions.payload.source_frames 与 layers.l2。
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

EVID = r"/tmp/scam-dsh/p74-20261129-evidence"
RECORD = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p74-cost-record.json"
DB_A = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p74-cost-a-1.sqlite3"
DB_B = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p74-cost-b-1.sqlite3"


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _versions(db_path):
    con = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"),
                          uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [json.loads(row["payload"] or "{}")
                for row in con.execute(
                    "SELECT payload FROM description_versions ORDER BY version")]
    finally:
        con.close()


# =====================================================================
# 1. 关闭源帧必须是「过程中有框的帧」，且框真的落在它上面
# =====================================================================

def test_close_source_is_the_boxed_frame():
    """B 库关闭那次提交：最后一条源帧必须是 last_boxed_frame 且带框。"""
    versions = _versions(DB_B)
    assert versions, "B 库没有描述版本"
    marked = []
    for payload in versions:
        srcs = payload.get("source_frames") or []
        for idx, sf in enumerate(srcs):
            if sf.get("close_source") == "last_boxed_frame":
                marked.append((payload.get("kind"), idx, len(srcs), sf))
    assert marked, ("没有任何源帧标 close_source=last_boxed_frame：%r"
                    % ([ [s.get("frame_seq") for s in (p.get("source_frames") or [])]
                         for p in versions],))
    for _kind, idx, total, sf in marked:
        # handoff 以 records[-1] 取框，所以它必须是最后一条
        assert idx == total - 1, ("有框帧不在最后一位，handoff 会取错帧："
                                  "%r/%r" % (idx, total))
        assert int(sf.get("n_boxes") or 0) > 0, sf
        assert int(sf.get("boxed_frame_objects") or 0) > 0, sf


def test_l2_received_boxes_in_b_group():
    """B 组必须有一版 L2 status=ok，且其源帧带框。"""
    versions = _versions(DB_B)
    ok = [p for p in versions
          if ((p.get("layers") or {}).get("l2") or {}).get("status") == "ok"]
    assert ok, ("B 组没有任何 L2 执行成功的版本：%r"
                % ([[((p.get("layers") or {}).get("l2") or {}).get("status"),
                      (p.get("layers") or {}).get("l2_skip_reason")]
                     for p in versions],))
    boxed_ok = [p for p in ok
                if any(int(sf.get("n_boxes") or 0) > 0
                       for sf in (p.get("source_frames") or ()))]
    assert boxed_ok, "L2 跑过的版本里没有一条源帧带框"


def test_a_group_has_no_l2():
    """对照组 A 关增强关 L2：不能有 L2 执行成功。"""
    for payload in _versions(DB_A):
        status = ((payload.get("layers") or {}).get("l2") or {}).get("status")
        assert status != "ok", payload.get("version")


def test_source_frames_are_deduplicated():
    """同一帧对象不能在关闭源帧里出现两次（p73 实测 seq=47 出现过两遍）。"""
    versions = _versions(DB_B) + _versions(DB_A)
    for payload in versions:
        seqs = [sf.get("frame_seq") for sf in (payload.get("source_frames") or ())
                if sf.get("frame_seq") is not None]
        assert len(seqs) == len(set(seqs)), ("关闭源帧里有重复序号：%r" % (seqs,))


# =====================================================================
# 2. 裁图：先承认本轮落库的是整幅图，不是紧框
# =====================================================================

def test_crop_claim_is_not_upgraded():
    """裁图只能按「落库事实」写：不得因为 crop 条目存在就宣布裁图闭环。

    p73 实测落库的 crop 条目 region 是 [0,0,1920,1080]（整幅），不是紧框，
    且请求侧与证据表哈希不一致。本轮记录必须如实登记这一点。
    """
    record = _load(RECORD)
    crop = record.get("crop_truth") or {}
    assert crop, "记录缺少 crop_truth 段（必须如实登记裁图实况）"
    # 第 74 轮实测：region 是 [51,754,584,1080]，**不是**整幅 1920x1080
    # （p73 那次才是整幅）。所以断言点改成「要么整幅、要么区域裁切，
    # 但两种情况都必须承认 tight_box=False 且不能当闭环」。
    assert crop.get("region_is_full_frame") is False, crop
    assert crop.get("region") == [51, 754, 584, 1080], crop.get("region")
    assert crop.get("tight_box") is False, crop
    assert crop.get("request_vs_evidence_hash_mismatch") is True, crop
    assert crop.get("production_closure") is False, crop
    joined = json.dumps(record, ensure_ascii=False)
    # 「不得升级」要按**肯定式**判：记录里允许出现「不构成生产级裁图闭环」
    # 这类否定句（那正是如实登记），只禁止把它当结论说出来。
    phrase = "生产级裁图闭环"
    idx = joined.find(phrase)
    while idx != -1:
        prefix = joined[max(0, idx - 12):idx]
        negated = any(token in prefix for token in
                      ("不构成", "不能", "不得", "不算", "非", "不是", "不可"))
        assert negated, (
            "记录里出现了肯定式的「%s」：…%s…" % (phrase, joined[max(0, idx - 40):idx + 20]))
        idx = joined.find(phrase, idx + 1)


# =====================================================================
# 3. 结论边界：净收益方向未定，不得升级
# =====================================================================

def test_verdict_says_direction_undetermined():
    record = _load(RECORD)
    verdict = record["verdict"]["value"]
    assert "方向未定" in verdict, verdict
    assert "已证明" not in verdict, verdict
    assert record["forbidden_phrase_scan"]["hits"] == [], record["forbidden_phrase_scan"]


def test_databases_preserved_and_written_after_final_code():
    """两份库都保留，且库的写盘时间要晚于（或等于）本轮最后一次产品改动。"""
    import hashlib
    record = _load(RECORD)
    for tag, path in (("A", DB_A), ("B", DB_B)):
        assert os.path.isfile(path), path
        actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
        assert record["ab_comparison"]["databases"][tag]["sha256"] == actual, tag
    stamps = record.get("provenance") or {}
    assert stamps.get("dbs_written_after_final_code") is True, stamps


def test_enhancement_default_still_off():
    record = _load(RECORD)
    assert record["enhancement_default"]["enabled"] is False
