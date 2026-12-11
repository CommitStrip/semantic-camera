# -*- coding: utf-8 -*-
"""第 75 轮 · 条线 C 验收：隔离 A/B 里让**过程中**有框的中间版本进入 L2/L3。

p74 已接受（不回改）：关闭提交带最近有框帧并放末位、按帧对象同一性去重。
p74 的措辞错误（本轮纠正）：不能写成「过程中有框的帧已进入 L2」——
p74 只有关闭那一次带上了有框帧，且那一帧本来就是结束帧（seq=47），
现盘只有 onset 与 close 两版理解。

本轮做法：**只在隔离 A/B 脚本的 venue 配置里**显式打开 l3.incremental，
产品默认值（incremental.enabled=False）不动；增量提交时把「最近一次有框的
帧」附在源帧末位（handoff 以 records[-1] 主取框）。

验收只看生产库：description_versions.payload 的 source_frames 与 layers.l2。
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

EVID = r"/tmp/scam-dsh/p75-20261129-evidence"
RECORD = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p75-cost-record.json"
DB_A = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p75-cost-a-1.sqlite3"
DB_B = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p75-cost-b-1.sqlite3"
CODE = r"D:/Program/Zcode/视觉未来/语义摄像头/scam/nvr_runtime.py"


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _versions(db_path):
    con = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    con.row_factory = sqlite3.Row
    try:
        out = []
        for row in con.execute(
                "SELECT version, payload FROM description_versions ORDER BY version"):
            out.append((row["version"], json.loads(row["payload"] or "{}")))
        return out
    finally:
        con.close()


# =====================================================================
# 1. 过程中（非关闭）版本真的进了 L2
# =====================================================================

def test_mid_event_version_reached_l2():
    """B 组必须有一个**非关闭**版本，源帧带框且 L2 status=ok。"""
    rows = _versions(DB_B)
    assert rows, "B 库没有描述版本"
    hits = []
    for version, payload in rows:
        layers = payload.get("layers") or {}
        l2 = layers.get("l2") or {}
        if l2.get("status") != "ok":
            continue
        srcs = payload.get("source_frames") or []
        boxed = [s for s in srcs if int(s.get("n_boxes") or 0) > 0]
        is_close = any(s.get("close_source") == "last_boxed_frame" for s in srcs)
        if boxed and not is_close:
            hits.append((version, boxed))
    assert hits, ("没有任何「过程中且带框」的版本进入 L2：%r"
                  % ([[(v, ((p.get("layers") or {}).get("l2") or {}).get("status"),
                        [s.get("n_boxes") for s in (p.get("source_frames") or [])])
                       for v, p in rows]],))
    for version, boxed in hits:
        assert any(int(s.get("n_boxes") or 0) > 0 for s in boxed), version


def test_close_version_still_carries_boxed_frame():
    """关闭版本仍要带最近有框帧（p74 已接受机制不许回改坏）。"""
    rows = _versions(DB_B)
    closed = [(v, p) for v, p in rows
              if any(s.get("close_source") == "last_boxed_frame"
                     for s in (p.get("source_frames") or ()))]
    assert closed, "关闭版本里没有 close_source=last_boxed_frame 的源帧"
    for version, payload in closed:
        srcs = payload.get("source_frames") or []
        marked = [s for s in srcs if s.get("close_source") == "last_boxed_frame"]
        assert marked[-1] is srcs[-1], ("有框帧不在末位，handoff 会取错帧：v%s" % version)
        assert int(marked[-1].get("n_boxes") or 0) > 0, marked[-1]


def test_a_group_has_no_l2():
    """对照组 A 关增强关 L2：不能有 L2 执行成功。"""
    for version, payload in _versions(DB_A):
        status = ((payload.get("layers") or {}).get("l2") or {}).get("status")
        assert status != "ok", version


def test_incremental_default_is_still_off_in_product():
    """产品默认值必须仍是关闭：本轮只在隔离 venue 打开增量。"""
    with open(CODE, encoding="utf-8") as handle:
        source = handle.read()
    assert 'cfg_incremental.get("enabled", False)' in source, (
        "产品里增量默认值被改了：本轮的验证前提不成立")
    record = _load(RECORD)
    assert record["what_changed_this_round"]["default_untouched"] is True
    assert record["enhancement_default"]["enabled"] is False


# =====================================================================
# 2. 裁图按盘上实况：非紧框、哈希不一致、生成数≠送审数
# =====================================================================

def test_crop_truth_matches_disk():
    """裁图必须按 region 的 [x1,y1,x2,y2] 口径登记，且不得升级。"""
    record = _load(RECORD)
    crop = record["crop_truth"]
    assert crop["tight_box"] is False, crop
    assert crop["production_closure"] is False, crop
    assert crop["request_vs_evidence_hash_mismatch"] is True, crop
    per = crop["per_version"]
    assert len(per) >= 2, per
    for item in per:
        region = item["region_xyxy"]
        assert len(region) == 4, item
        w, h = item["size_wh"]
        assert region[2] - region[0] == w, item
        assert region[3] - region[1] == h, item
        assert item["tight_box"] is False, item
    gen = crop["l2_generated_vs_l3_sent"]
    assert gen["l2_generated_total"] >= gen["l3_sent_total"], gen


def test_crop_counts_match_databases():
    """记录里的裁图张数要与 B 库实际一致。"""
    record = _load(RECORD)
    comp = record["ab_comparison"]
    assert comp["l2_executed"] is True, comp
    db_crops = 0
    for _v, payload in _versions(DB_B):
        layers = payload.get("layers") or {}
        db_crops += int((layers.get("l3") or {}).get("crops") or 0)
    assert db_crops == comp["B"]["crop_images_total"], (db_crops, comp["B"])


# =====================================================================
# 3. 结论边界与时效
# =====================================================================

def test_verdict_is_direction_undetermined():
    record = _load(RECORD)
    verdict = record["verdict"]["value"]
    assert "方向未定" in verdict, verdict
    assert "已证明" not in verdict, verdict
    assert record["forbidden_phrase_scan"]["hits"] == [], record["forbidden_phrase_scan"]


def test_databases_are_after_final_code():
    import hashlib
    record = _load(RECORD)
    for tag, path in (("A", DB_A), ("B", DB_B)):
        assert os.path.isfile(path), path
        actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
        assert record["ab_comparison"]["databases"][tag]["sha256"] == actual, tag
    assert record["provenance"]["dbs_written_after_final_code"] is True, (
        record["provenance"],)


def test_p74_wording_corrected_in_record():
    """记录里必须显式纠正 p74 的措辞错误，避免下一轮又写错。"""
    record = _load(RECORD)
    fix = record["correction_to_p74_wording"]
    assert "过程中有框的帧已进入 L2" in fix["wrong"], fix
    assert fix["actual"], fix
    joined = json.dumps(record, ensure_ascii=False)
    # 允许出现该措辞，但只能出现在纠正段（否定语境）里
    assert joined.count("过程中有框的帧已进入 L2") == 1, "该错误措辞只应出现在纠正段"
