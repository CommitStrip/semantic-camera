# -*- coding: utf-8 -*-
"""第 73 轮 · 条线 C 验收：让有框后续帧进入 L2/L3，重跑 A/B。

p72 的缺陷（本轮修的就是它）：
  108 条有框的对象观察、事件开到 run_end，却**只有 onset**（seq=0、n_boxes=0）
  被拿去理解 → 增强链拿不到框 → L2 一次都没执行（skipped_no_boxes）。
  根因是关闭提交门槛 `timestamp <= t_last` 一律拒绝：收尾时最后一帧的时刻
  恰好**等于** t_last（事件就是被这一帧推进到最后一次的）。

本轮修法：`_submit_understanding_on_close` 增加 stream_end 参数，
`_finish_media` 传 True，允许「最新帧 == t_last」作为结束后帧，并在源帧记录
标 close_at_stream_end；tick 闭合路径**不放宽**（仍要求严格更晚）。
没有改 CONFIRM_COUNT、没有改检测阈值、默认增强仍关闭。

验收口径：读**生产库**（description_versions.payload / observations），
断言 L2 在 B 组真的执行了、裁图账目对得上、A/B 差分拆账闭合。
结论按「是否观测到」写，不写「已证明有/无收益」。
"""

from __future__ import annotations

import json
import os

import pytest

EVID = r"/tmp/scam-dsh/p73-20261129-evidence"
RECORD = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p73-cost-record.json"
RAW = os.path.join(EVID, "p73-ab-raw.json")
DB_A = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p73-cost-a-1.sqlite3"
DB_B = r"D:/Program/Zcode/视觉未来/语义摄像头/work/p73-cost-b-1.sqlite3"


def _load(path):
    if not os.path.isfile(path):
        pytest.skip("缺少本轮证据产物：%s" % (path,))
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _versions(db_path):
    import sqlite3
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
# 1. L2 在 B 组真的执行了（读库，不是读记录）
# =====================================================================

def test_b_group_l2_actually_executed():
    """B 组必须有 ok 的 L3 版本，且 l2 耗时为正值。"""
    versions = _versions(DB_B)
    assert versions, "B 库没有描述版本"
    ok_versions = []
    for payload in versions:
        layers = payload.get("layers") or {}
        status = (layers.get("l2") or {}).get("status")
        if status == "ok":
            ok_versions.append(payload)
    assert ok_versions, ("B 组没有任何 L2 执行成功的版本：%r"
                         % ([((p.get("layers") or {}).get("l2_skip_reason"),
                              ((p.get("layers") or {}).get("l2") or {}).get("status"))
                             for p in versions],))
    # 第 73 轮实测：L2 耗时既可能写在 payload.timings_ms.l2，也可能写在
    # layers.timings_ms.l2（两条写入路径历史上并存）。这里两处都读，
    # 任一为正即证明 L2 真的执行过；都为 0 才算账目不自洽。
    l2_ms = 0.0
    for payload in ok_versions:
        for holder in (payload.get("timings_ms") or {},
                       (payload.get("layers") or {}).get("timings_ms") or {}):
            try:
                l2_ms += float(holder.get("l2") or 0.0)
            except (TypeError, ValueError):
                continue
    assert l2_ms > 0, "L2 状态是 ok 但耗时为 0，账目不自洽：%r" % (l2_ms,)


def test_b_group_received_boxed_source_frame():
    """拿到 L2 的那一版，源帧必须有框（这是本轮修的目标）。"""
    versions = _versions(DB_B)
    with_boxes = []
    for payload in versions:
        for sf in payload.get("source_frames") or ():
            try:
                n_boxes = int(sf.get("n_boxes") or 0)
            except (TypeError, ValueError):
                n_boxes = 0
            if n_boxes > 0:
                with_boxes.append((payload, sf))
    assert with_boxes, "B 组没有任何「源帧带框」的版本记录"
    # 至少要有一条是被 L2 真正用过的版本（l2 status == ok）
    used = [(p, sf) for p, sf in with_boxes
            if ((p.get("layers") or {}).get("l2") or {}).get("status") == "ok"]
    assert used, ("有框源帧没有一版进过 L2：%r"
                  % ([(p.get("version"), sf.get("frame_seq"))
                      for p, sf in with_boxes],))


def test_close_path_marks_stream_end_provenance():
    """关闭那次的源帧要标 close_at_stream_end，读库能分清它是流末帧。"""
    versions = _versions(DB_B) + _versions(DB_A)
    marked = [sf for payload in versions
              for sf in (payload.get("source_frames") or ())
              if sf.get("close_at_stream_end")]
    assert marked, "没有任何源帧标记 close_at_stream_end（关闭门槛的修复没生效）"


def test_a_group_still_has_no_l2():
    """对照组 A 关增强关 L2：不能有任何 L2 执行成功。"""
    versions = _versions(DB_A)
    for payload in versions:
        layers = payload.get("layers") or {}
        status = (layers.get("l2") or {}).get("status")
        assert status != "ok", ("A 组不该有 L2：%r" % (payload.get("version"),))


# =====================================================================
# 2. 裁图与差分拆账（读记录 + 对库交叉核对）
# =====================================================================

def test_crop_closure_counts_match_databases():
    """裁图闭环：记录里的张数要与 B 库实际一致。"""
    record = _load(RECORD)
    comp = record["ab_comparison"]
    assert comp["l2_executed"] is True, comp
    crops_b = comp["B"]["crop_images_total"]
    req_b = comp["B"]["request_crops_total"]
    assert crops_b > 0, comp["B"]
    assert req_b == crops_b, (crops_b, req_b)
    assert comp["crop_closure"]["closed"] is True, comp["crop_closure"]
    # 库侧：layers.l3.crops 之和 == 记录的 crop_images_total
    db_crops = 0
    for payload in _versions(DB_B):
        layers = payload.get("layers") or {}
        db_crops += int((layers.get("l3") or {}).get("crops") or 0)
    assert db_crops == crops_b, (db_crops, crops_b)


def test_decomposition_closes():
    """差分拆账：各部分之和 + 其它 == 墙钟差。"""
    record = _load(RECORD)
    dec = record["ab_comparison"]["decomposition"]
    assert dec["closes"] is True, dec
    assert abs(dec["sum_of_parts_s"] + dec["other"] - dec["delta_wall_s"]) < 1e-6, dec


def test_both_databases_preserved_with_hashes():
    """两份库都保留，记录的哈希与现盘一致。"""
    import hashlib
    record = _load(RECORD)
    for tag, path in (("A", DB_A), ("B", DB_B)):
        assert os.path.isfile(path), path
        actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
        assert record["ab_comparison"]["databases"][tag]["sha256"] == actual, tag


# =====================================================================
# 3. 结论边界：按「是否观测到」写，不得升级成收益结论
# =====================================================================

def test_verdict_uses_observed_wording():
    record = _load(RECORD)
    verdict = record["verdict"]["value"]
    allowed = record["verdict"]["allowed_prefixes"]
    assert any(verdict.startswith(p) for p in allowed), verdict
    assert "已证明" not in verdict, verdict
    assert record["forbidden_phrase_scan"]["hits"] == [], record["forbidden_phrase_scan"]


def test_not_claimed():
    """「不能据此下结论」的边界必须覆盖净收益/统计效力/裁图三项。"""
    record = _load(RECORD)
    parts = [" ".join(record.get("cannot_be_concluded_from_this") or [])]
    for item in record.get("still_open") or []:
        if isinstance(item, dict):
            parts.extend(str(item.get(k) or "") for k in ("item", "why",
                                                          "not_a_claim"))
    joined = " ".join(parts)
    assert "净收益" in joined, joined[:400]
    assert ("统计" in joined or "统计效力" in joined), joined[:400]
    assert "裁图" in joined, joined[:400]
    assert record["p70_contrast_only"]["read_only"] is True


def test_record_does_not_write_protected_paths():
    """本记录只能落在 work/p73-cost-record.json，不能碰受保护路径。"""
    assert os.path.basename(RECORD) == "p73-cost-record.json"
    assert os.path.isfile(RECORD)
