# -*- coding: utf-8 -*-
"""第 72 轮 · 条线 C：L2 净收益（换新素材，旧范围不当新证据）。

本轮做了什么
------------
p71 已扫过的范围（原宿主机的用户主目录（应用数据除外）、程序目录、UCF 素材、数据、
数据集目录与扩展盘根）不再重复当作新证据。本轮新扫：
  * 公共用户目录、程序数据目录、用户主目录下的应用数据（p71 明确跳过应用数据）、
    C:/logs、D:/Mr.X、D:/Safety、D:/tmp、D:/DeliveryOptimization、D:/MapData、
    D:/Program Files、D:/Program Files (x86)、D:/Program 的兄弟目录
    （p71 只走过 D:/Program/Zcode）；
  * 并对 C:/Users/{Videos,Downloads,Desktop,Pictures,Documents} 等目录做图像序列/数据集名
    探测（p71 只按视频 >=100KB 看过这些目录，从未找过图像数据集）。
  * 另外 p71 的视频扩展名清单没有 .webm，所以 D:/Program/Zcode/semantic-camera/web/
    下的 1080p 素材从未进过任何候选清单——这是本轮真正新增的命中。

本轮找到的合格素材
------------------
D:/Program/Zcode/semantic-camera/web/test_person.webm：原生 1920x1080、25fps、1464 帧，
仓库 docs/model-selection.md 记录其为 CC BY-SA 4.0 合规口径的本地测试素材（涩谷十字路口
街景）。判定过程：1fps 稀疏扫描定位 -> 逐帧（stride=1）复扫 -> 源帧 1033-1143 连续 111 帧
满足「同帧 >=2 个互不嵌套 person 框（框高 >=0.09H、两框 IoU < 0.2）」-> 切出源帧 1033 起
48 帧的原生切片（未缩放、未裁边、未改帧序），切片逐帧复核 47/48 帧达标、最长连续 47 帧，
大于门槛要求的 40 帧。

本文件做三件事
--------------
1. 计量框架（默认跑，桩数据）：用合成 A/B 事件库证明「裁图张数 / L2 自身开销 / 差分拆账 /
   墙钟差」能从头到尾贯通。桩数据不是证据，只证明计量算得准。
2. 记录断言（默认跑）：把 work/p72-cost-record.json 的检索范围、逐候选判定、素材门槛、
   历史墙钟差台账、禁用措辞、结论边界逐条钉成断言。
3. 真实门禁（默认 skip）：SCAM_P72_REAL=1 才跑真实 A/B。

直接跑（默认只跑桩 + 记录断言）：

    python tests/test_p72_cost_matched.py

真实门禁：

    SCAM_P72_REAL=1 python tests/test_p72_cost_matched.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import time

import pytest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

REPO = _REPO_ROOT

EVIDENCE_DIR = os.environ.get(
    "SCAM_P72_EVIDENCE",
    "/tmp/scam-dsh/p72-20261129-evidence")
NEW_SCOPE_SCAN = os.path.join(EVIDENCE_DIR, "p72-new-scope-scan.json")
PROGRAM_SCAN = os.path.join(EVIDENCE_DIR, "p72-program-scan.json")
NONPRIVATE_PROBE = os.path.join(EVIDENCE_DIR, "p72-nonprivate-probe.json")
SLICE_BUILD = os.path.join(EVIDENCE_DIR, "p72-slice-build.json")
DENSE_SCAN = os.path.join(EVIDENCE_DIR, "p72-dense-window-scan.json")
AB_RAW = os.path.join(EVIDENCE_DIR, "p72-ab-raw.json")
FRAMES_DIR = os.path.join(EVIDENCE_DIR, "frames")
EVIDENCE_LOG_DIR = os.path.join(EVIDENCE_DIR, "logs")

DETECTOR = os.path.join(REPO, "work", "detector-candidates",
                        "rtmdet-m-person.onnx")
DETECTOR_CLASSES = ["person"]

MIN_FRAME_PIXELS = 640 * 360

REAL_ENABLED = os.environ.get("SCAM_P72_REAL") == "1"

OUTPUT = os.path.join(REPO, "work", "p72-cost-record.json")
PRESERVED_DB = {
    "A": os.path.join(REPO, "work", "p72-cost-a-1.sqlite3"),
    "B": os.path.join(REPO, "work", "p72-cost-b-1.sqlite3"),
}
RUN_LOG = os.path.join(REPO, "work", "p72-cost-run.log")

#: p71 已经扫过的范围——本轮不得把它们当新证据。
P71_SCANNED_ROOTS = (
    "C:/Users/Mr.X（跳过 AppData）",
    "D:/Program/Zcode",
    "D:/UCF",
    "D:/data",
    "D:/datasets",
    "E:/",
)

PRIOR_P70_WALL_DELTAS_S = (27.134, 11.301, 12.599)
PRIOR_P69_WALL_DELTAS_S = (2.853, 0.271, 24.136, -4.688)
PRIOR_HISTORY_WALL_DELTAS_S = (60.6, -62.4, 12.9, 38.6)

FORBIDDEN_PHRASES = (
    "已经证明 L2 没有收益",
    "已经证明 L2 无收益",
    "已证明 L2 没有收益",
    "已证明 L2 无收益",
    "证明 L2 没有收益",
    "证明 L2 无收益",
    "L2 没有收益已被证明",
    "L2 无收益已被证明",
    "proves L2 has no benefit",
    "proven that L2 has no benefit",
)

VERDICT_PREFIXES = ("未观察到可核对增益", "观察到 ",
                  "本轮未观测到 L2 行为（skipped_no_boxes），净收益仍未观测")


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path):
    if not os.path.isfile(str(path)):
        return None
    with open(str(path), "r", encoding="utf-8") as handle:
        return json.load(handle)


SCAN_SKIP_KEYS = ("forbidden_phrase_scan", "forbidden_phrases")


def _strip_for_scan(value):
    if isinstance(value, dict):
        return {key: _strip_for_scan(item) for key, item in value.items()
                if key not in SCAN_SKIP_KEYS}
    if isinstance(value, (list, tuple)):
        return [_strip_for_scan(item) for item in value]
    return value


def scan_forbidden(value):
    """扫禁用措辞；返回命中列表（空 = 干净）。"""
    text = json.dumps(_strip_for_scan(value), ensure_ascii=False)
    return [phrase for phrase in FORBIDDEN_PHRASES if phrase in text]


def _float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _read_only(db_path):
    connection = sqlite3.connect(
        "file:%s?mode=ro" % (os.path.abspath(str(db_path)).replace("\\", "/"),),
        uri=True, timeout=30.0)
    connection.row_factory = sqlite3.Row
    return connection


def _payload(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


def collect_group(label, db_path, *, enhancement_enabled, l2_enabled, wall_s):
    """读回一组的事件库明细（事件 / 描述版本 / 调用尝试 / 观察）。"""
    connection = _read_only(db_path)
    try:
        run_row = connection.execute(
            "SELECT run_id, state, started_at, ended_at, frames FROM runs"
            " ORDER BY started_at LIMIT 1").fetchone()
        event_rows = connection.execute(
            "SELECT event_id, state, t_start, t_last, t_end FROM events"
            " ORDER BY t_start, event_id").fetchall()
        version_rows = connection.execute(
            "SELECT event_id, version, source, model_ref, text, payload"
            " FROM description_versions ORDER BY event_id, version").fetchall()
        attempt_rows = connection.execute(
            "SELECT event_id, outcome FROM understanding_attempts"
            " ORDER BY t_attempt, attempt_id").fetchall()
        object_rows = connection.execute(
            "SELECT observed_at FROM observations WHERE kind='object'").fetchall()
    finally:
        connection.close()

    versions_by_event = {}
    for row in version_rows:
        payload = _payload(row["payload"])
        layers = dict(payload.get("layers") or {})
        timings = dict(layers.get("timings_ms") or {})
        l2_block = dict(layers.get("l2") or {})
        l3_block = dict(layers.get("l3") or {})
        selection = dict(payload.get("selection") or {})
        request = dict(payload.get("request") or {})
        request_images = [item for item in (request.get("images") or ())
                          if isinstance(item, dict)]
        request_crops = [item for item in request_images
                         if str(item.get("kind")) == "crop"]
        versions_by_event.setdefault(row["event_id"], []).append({
            "version": int(row["version"]),
            "layer": payload.get("layer"),
            "kind": payload.get("kind"),
            "text": row["text"] or "",
            "timings_ms": {key: _float(value) for key, value in timings.items()},
            "l2": {"status": l2_block.get("status") or layers.get("l2_skip_reason"),
                   "relations": len(l2_block.get("relations") or ())},
            "l3": {"images": int(l3_block.get("images") or 0),
                   "crops": int(l3_block.get("crops") or 0),
                   "calls": int(layers.get("l3_calls") or 0),
                   "calls_field_present": "l3_calls" in layers},
            "gaps": [str(gap.get("kind")) for gap in (selection.get("gaps") or ())
                     if isinstance(gap, dict)],
            "request_images": len(request_images),
            "request_crops": len(request_crops),
            "source_frame_boxes": [int(frame.get("n_boxes") or 0)
                                   for frame in (payload.get("source_frames") or ())
                                   if isinstance(frame, dict)],
            "is_l4": payload.get("layer") == "l4",
        })

    events = []
    for row in event_rows:
        versions = versions_by_event.get(row["event_id"], [])
        l3_versions = [item for item in versions if not item["is_l4"]]
        cost = {"l1_ms": 0.0, "l2_ms": 0.0, "crop_ms": 0.0, "l3_ms": 0.0,
                "l4_ms": 0.0}
        for item in l3_versions:
            timings = item["timings_ms"]
            cost["l1_ms"] += _float(timings.get("l1"))
            cost["l2_ms"] += _float(timings.get("l2"))
            cost["crop_ms"] += _float(timings.get("crop"))
            cost["l3_ms"] += _float(timings.get("l3"))
            cost["l4_ms"] += _float(timings.get("l4"))
        cost = {key: round(value, 1) for key, value in cost.items()}
        events.append({"event_id": row["event_id"], "state": row["state"],
                       "l3_versions": len(l3_versions),
                       "l4_versions": len(versions) - len(l3_versions),
                       "cost": cost, "versions": versions})

    attempts = {}
    for row in attempt_rows:
        attempts[row["outcome"]] = attempts.get(row["outcome"], 0) + 1

    run_wall_s = None
    if run_row is not None and run_row["ended_at"] is not None:
        run_wall_s = round(_float(run_row["ended_at"])
                           - _float(run_row["started_at"]), 3)

    group = {
        "label": label,
        "db": os.path.abspath(str(db_path)),
        "wall_s": round(float(wall_s), 3),
        "run_wall_s": run_wall_s,
        "enhancement_enabled": bool(enhancement_enabled),
        "l2_enabled": bool(l2_enabled),
        "events": events,
        "attempts": attempts,
        "object_observations": {"total": len(object_rows)},
    }
    group["summary"] = summarize_group(group)
    return group


def _l3_versions_of(group):
    return [item for event in group["events"] for item in event["versions"]
            if not item["is_l4"]]


def _sum_versions(group, key):
    return round(sum(item["cost"][key] for item in group["events"]), 1)


def summarize_group(group):
    l3_versions = _l3_versions_of(group)
    l2_status_counts = {}
    l2_relations_total = 0
    for item in l3_versions:
        status = item["l2"]["status"]
        if status:
            l2_status_counts[status] = l2_status_counts.get(status, 0) + 1
            l2_relations_total += item["l2"]["relations"]
    boxes = [n for item in l3_versions for n in item["source_frame_boxes"]]
    return {
        "events": len(group["events"]),
        "l3_versions": len(l3_versions),
        "l4_versions": sum(event["l4_versions"] for event in group["events"]),
        "model_calls": sum(item["l3"]["calls"] for item in l3_versions),
        "l3_images_total": sum(item["l3"]["images"] for item in l3_versions),
        "crop_images_total": sum(item["l3"]["crops"] for item in l3_versions),
        "request_crops_total": sum(item["request_crops"] for item in l3_versions),
        "versions_with_crops": sum(1 for item in l3_versions
                                   if item["l3"]["crops"] > 0),
        "l1_ms_total": _sum_versions(group, "l1_ms"),
        "l2_ms_total": _sum_versions(group, "l2_ms"),
        "crop_ms_total": _sum_versions(group, "crop_ms"),
        "l3_ms_total": _sum_versions(group, "l3_ms"),
        "l4_ms_total": _sum_versions(group, "l4_ms"),
        "l2_status_counts": l2_status_counts,
        "l2_relations_total": l2_relations_total,
        "l2_ran": any(status in ("ok", "empty") for status in l2_status_counts),
        "handoff_frame_boxes": {"count": len(boxes),
                                "max": max(boxes) if boxes else 0,
                                "frames_with_two_or_more":
                                    sum(1 for n in boxes if n >= 2),
                                "values": boxes},
    }


def _decomposition(a, b):
    """墙钟增量拆账：L2 自身 + 裁图 + L3 变化 + L4（本地融合）+ 其余。"""
    a_sum, b_sum = a["summary"], b["summary"]
    delta_wall = round(b["wall_s"] - a["wall_s"], 3)
    parts = {
        "l2_self": round((b_sum["l2_ms_total"] - a_sum["l2_ms_total"]) / 1000.0, 3),
        "crop": round((b_sum["crop_ms_total"] - a_sum["crop_ms_total"]) / 1000.0, 3),
        "l3_change": round((b_sum["l3_ms_total"] - a_sum["l3_ms_total"]) / 1000.0, 3),
        "l4_local_fusion": round((b_sum["l4_ms_total"] - a_sum["l4_ms_total"]) / 1000.0, 3),
    }
    named = dict(parts)
    parts["other"] = round(delta_wall - sum(named.values()), 3)
    parts["delta_wall_s"] = delta_wall
    parts["sum_of_parts_s"] = round(sum(named.values()), 3)
    parts["closes"] = abs(delta_wall - (sum(named.values()) + parts["other"])) < 0.01
    return parts


def crop_closure_of(a, b):
    """裁图闭环判据：送出的裁图张数，不是 crop_ms。"""
    a_sum, b_sum = a["summary"], b["summary"]
    b_l3 = _l3_versions_of(b)
    per_version_ok = all(item["request_crops"] == item["l3"]["crops"]
                         for item in b_l3)
    block = {
        "criterion": ("组级 crop_images_total > 0 且每条 L3 版本 layers.l3.crops > 0 "
                      "且 request.images 里 kind=='crop' 的条目数 == layers.l3.crops；"
                      "只有 crop_ms != 0 不算闭环"),
        "a_crop_images_total": a_sum["crop_images_total"],
        "b_crop_images_total": b_sum["crop_images_total"],
        "b_request_crops_total": b_sum["request_crops_total"],
        "b_versions_with_crops": b_sum["versions_with_crops"],
        "b_crop_ms_total": b_sum["crop_ms_total"],
        "per_version_counts_match": bool(per_version_ok),
        "b_crop_count_matches_request": (b_sum["crop_images_total"]
                                         == b_sum["request_crops_total"]),
    }
    block["closed"] = bool(b_sum["crop_images_total"] > 0 and per_version_ok
                           and block["b_crop_count_matches_request"])
    if block["closed"]:
        block["reading"] = ("裁图闭环成立：B 组确实把 %d 张裁图送进了模型，"
                            "且发送清单与成本字段逐版本相等"
                            % (b_sum["crop_images_total"],))
    elif b_sum["crop_ms_total"] > 0:
        block["reading"] = ("裁图耗时非零（%.1f ms）但送出的裁图张数为 %d："
                            "这是「算了没送」，不是闭环"
                            % (b_sum["crop_ms_total"], b_sum["crop_images_total"]))
    else:
        block["reading"] = ("本轮 L2 没有产出可送的关系裁图（crop_ms=%.1f，"
                            "送出张数=0）：裁图闭环这一项仍开放"
                            % (b_sum["crop_ms_total"],))
    return block


def compare_groups(a, b):
    a_sum, b_sum = a["summary"], b["summary"]
    l2_share = round(100.0 * b_sum["l2_ms_total"] / (b["wall_s"] * 1000.0), 2) \
        if b["wall_s"] else None
    return {
        "delta": {"wall_s": round(b["wall_s"] - a["wall_s"], 3),
                  "wall_decomposition_s": _decomposition(a, b)},
        "l2_overhead": {
            "l2_ms_total_a": a_sum["l2_ms_total"],
            "l2_ms_total_b": b_sum["l2_ms_total"],
            "share_of_group_wall_pct": l2_share,
            "l2_share_meaningful": bool(b_sum["l2_ran"]),
        },
        "crop_closure": crop_closure_of(a, b),
        "l2_exercise": {"b_l2_executed": bool(b_sum["l2_ran"]),
                        "premise_two_or_more_boxes_observed":
                            bool(b_sum["handoff_frame_boxes"]["max"] >= 2)},
    }


def _stub_payload(*, layer, kind, timings, l2_status, l2_relations,
                  crops, images, calls, boxes):
    request_images = ([{"kind": "frame", "parent_frame_id": "f1"}] * int(images))
    request_images += ([{"kind": "crop", "parent_frame_id": "f1"}] * int(crops))
    return {
        "layer": layer,
        "kind": kind,
        "layers": {
            "timings_ms": timings,
            "l2": {"status": l2_status,
                   "relations": [{"subject": "person", "predicate": "next_to",
                                  "object": "person"}] * int(l2_relations)},
            "l3": {"images": int(images), "crops": int(crops)},
            "l3_calls": int(calls),
        },
        "selection": {"gaps": []},
        "request": {"images": request_images},
        "source_frames": [{"n_boxes": int(box)} for box in boxes],
    }


def build_stub_db(path, *, label, wall_s, with_l2):
    """造一个桩事件库：一张事件、两版 L3 描述（可选 L2/裁图）。"""
    from scam.event_store import EventStore

    if os.path.exists(path):
        os.remove(path)
    store = EventStore(path)
    now = time.time()
    try:
        store.conn.execute(
            "INSERT INTO runs (run_id, camera_id, mode, time_kind, state,"
            " started_at, ended_at, frames) VALUES (?,?,?,?,?,?,?,?)",
            ("run-" + label, "file-stub", "analyze", "media_relative",
             "completed", now, now + float(wall_s), 48))
        store.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start, t_last,"
            " t_end, end_reason, state, opened_by_observation, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("ev-" + label, "file-stub", "run-" + label, 1.0, 5.0, 6.0,
             "quiesce_timeout", "closed", "obs-stub-1", now, now))
        store.conn.execute(
            "INSERT INTO observations (observation_id, camera_id, run_id,"
            " observed_at, time_kind, kind, payload, received_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("obs-stub-1", "file-stub", "run-" + label, 1.0,
             "media_relative", "object", "{}", now))
        store.conn.execute(
            "INSERT INTO understanding_attempts (attempt_id, event_id,"
            " outcome, detail, model_ref, t_attempt) VALUES (?,?,?,?,?,?)",
            ("att-" + label, "ev-" + label, "ok", None, "stub", now))
        if with_l2:
            store.add_description(
                "desc-%s-1" % label, "ev-" + label, 1, "vlm",
                "描述：两人在人行横道上走。\n不确定：无", "confirmed",
                model_ref="stub", t_created=now,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 1200.0, "crop": 40.0,
                             "l3": 3000.0, "l4": 0.0},
                    l2_status="ok", l2_relations=1, crops=1, images=2,
                    calls=1, boxes=[2]))
            store.add_description(
                "desc-%s-2" % label, "ev-" + label, 2, "vlm",
                "描述：人行横道上有行人。\n不确定：无", "low",
                model_ref="stub", t_created=now + 1,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 0.0, "crop": 0.0,
                             "l3": 2000.0, "l4": 0.0},
                    l2_status="skipped_no_boxes", l2_relations=0, crops=0,
                    images=1, calls=1, boxes=[1]))
        else:
            store.add_description(
                "desc-%s-1" % label, "ev-" + label, 1, "vlm",
                "描述：人行横道上有人。\n不确定：无", "confirmed",
                model_ref="stub", t_created=now,
                payload=_stub_payload(
                    layer="l3", kind="observation",
                    timings={"l1": 0.0, "l2": 0.0, "crop": 0.0,
                             "l3": 3000.0, "l4": 0.0},
                    l2_status="layers_not_run", l2_relations=0, crops=0,
                    images=1, calls=1, boxes=[2]))
        store.conn.commit()
    finally:
        store.close()
    return path


@pytest.fixture(scope="module")
def stub_ab(tmp_path_factory):
    work = tmp_path_factory.mktemp("p72-cost-stub")
    db_a = str(work / "p72-stub-a.sqlite3")
    db_b = str(work / "p72-stub-b.sqlite3")
    build_stub_db(db_a, label="A", wall_s=10.0, with_l2=False)
    build_stub_db(db_b, label="B", wall_s=12.5, with_l2=True)
    a = collect_group("A", db_a, enhancement_enabled=False, l2_enabled=False,
                      wall_s=10.0)
    b = collect_group("B", db_b, enhancement_enabled=True, l2_enabled=True,
                      wall_s=12.5)
    return {"A": a, "B": b, "comparison": compare_groups(a, b)}


def test_measurement_reads_every_metric_from_event_db(stub_ab):
    """计量框架自检：每个数都能在事件库里找到出处，且互相印证。"""
    a, b = stub_ab["A"], stub_ab["B"]
    assert a["summary"]["l2_ms_total"] == 0.0
    assert a["summary"]["crop_images_total"] == 0
    assert a["summary"]["l2_status_counts"] == {"layers_not_run": 1}
    assert b["summary"]["l3_versions"] == 2
    assert b["summary"]["model_calls"] == 2
    assert b["summary"]["l2_ms_total"] == 1200.0
    assert b["summary"]["crop_ms_total"] == 40.0
    assert b["summary"]["l3_ms_total"] == 5000.0
    assert b["summary"]["crop_images_total"] == 1
    assert b["summary"]["request_crops_total"] == 1
    assert b["summary"]["l2_status_counts"] == {"ok": 1, "skipped_no_boxes": 1}
    assert b["summary"]["l2_ran"] is True
    assert b["summary"]["handoff_frame_boxes"]["max"] == 2
    assert b["summary"]["handoff_frame_boxes"]["values"] == [2, 1]


def test_wall_clock_delta_and_decomposition_close(stub_ab):
    """墙钟差 = B - A，拆账五段必须闭合。"""
    comparison = stub_ab["comparison"]
    assert comparison["delta"]["wall_s"] == pytest.approx(2.5, abs=1e-6)
    parts = comparison["delta"]["wall_decomposition_s"]
    assert parts["closes"] is True, parts
    assert parts["l2_self"] == 1.2
    assert parts["crop"] == 0.04
    assert parts["l3_change"] == 2.0
    assert parts["other"] == pytest.approx(-0.74, abs=1e-6)


def test_crop_closure_uses_sent_counts_not_crop_ms(stub_ab):
    """裁图闭环判据必须是送出张数，不是 crop_ms 非零。"""
    closure = stub_ab["comparison"]["crop_closure"]
    assert "不算闭环" in closure["criterion"]
    assert closure["b_crop_images_total"] == 1
    assert closure["b_request_crops_total"] == 1
    assert closure["per_version_counts_match"] is True
    assert closure["closed"] is True
    assert "送进了模型" in closure["reading"]


def test_l2_overhead_share_is_reported(stub_ab):
    """L2 开销占比（L2 自身 / B 组墙钟）必须有。"""
    overhead = stub_ab["comparison"]["l2_overhead"]
    assert overhead["share_of_group_wall_pct"] == pytest.approx(
        round(100.0 * 1200.0 / 12500.0, 2), abs=1e-6)
    assert overhead["l2_share_meaningful"] is True
    assert overhead["l2_ms_total_b"] >= overhead["l2_ms_total_a"]


def test_forbidden_phrase_scanner_actually_catches():
    """禁用措辞扫描器本身要有效（否则上面的干净结论没意义）。"""
    assert scan_forbidden({"verdict": "已证明 L2 无收益"})
    assert scan_forbidden({"verdict": "未观察到可核对增益"}) == []


@pytest.fixture(scope="module")
def record():
    payload = _load_json(OUTPUT)
    assert payload is not None, "缺少产物：%s" % (OUTPUT,)
    return payload


def test_record_schema(record):
    assert record["schema"] == "p72-cost-record/1"
    assert record["quality_evidence"] in (True, False)
    assert record["round"] == 72


def test_new_scope_is_different_from_p71(record):
    """本轮必须是换新素材：新扫目录与 p71 范围要分开写清楚。"""
    scope = record["material_search"]
    assert scope["not_rescanned"] == list(P71_SCANNED_ROOTS)
    new_roots = scope["new_roots"]
    assert len(new_roots) >= 10, new_roots
    scanned_names = {item["root"] for item in new_roots}
    for root in ("C:/Users/Public", "C:/ProgramData", "D:/Mr.X", "D:/Program"):
        assert root in scanned_names, (root, scanned_names)
    for item in new_roots:
        assert "root" in item and "exists" in item
    assert scope["difference_from_p71"]["old_ranges_not_used_as_new_evidence"] is True
    assert scope["difference_from_p71"]["webm_extension_was_missing_in_p71"] is True


def test_dataset_probe_recorded(record):
    """图像数据集探测要如实落盘（找到什么、没找到什么）。"""
    probe = record["material_search"]["dataset_probe"]
    assert probe["directories_probed"] >= 10
    assert isinstance(probe["image_sequences_found"], list)
    assert probe["conclusion"]


def test_every_candidate_has_a_reason_and_visual_evidence(record):
    """逐候选：判定理由 + 导帧证据路径都必须存在。"""
    verdicts = record["candidate_verdicts"]
    assert verdicts, "候选清单不能为空"
    for item in verdicts:
        assert item["tag"]
        assert item["disqualifier"] or item["qualified"]
        assert item["manual_reason"]
    qualified = [item for item in verdicts if item.get("qualified")]
    assert qualified, "本轮应当至少有一个合格候选（原生 1080p 两人同框）"
    for item in qualified:
        assert item["meets_native_resolution"] is True
        assert item["meets_two_person_stability"] is True
        assert item["frames_with_two_or_more"] >= 40
        assert item["longest_consecutive_run"] >= 40
        assert item["exported_frames"], "合格素材必须有人工目视导帧"
        for path in item["exported_frames"]:
            assert os.path.isfile(path), path


def test_material_gate_criteria_recorded(record):
    """素材门槛的三条判据必须逐条落盘（分辨率 / 两人 / 连续帧数）。"""
    gate = record["material_gate"]
    assert gate["criteria"]["native_min_pixels"] == MIN_FRAME_PIXELS
    assert gate["criteria"]["h_frac_min"] == 0.09
    assert gate["criteria"]["iou_max"] == 0.2
    assert gate["criteria"]["consecutive_frames_min"] == 40
    assert gate["criteria"]["conf_override"] is None
    assert gate["not_upscaled"]["method"].startswith("none")
    assert gate["passed"] is True
    sl = _load_json(SLICE_BUILD)
    assert sl is not None, SLICE_BUILD
    v = sl["slice_verification"]
    assert v["frames_scanned"] == 48
    assert v["frames_with_two_or_more"] >= 40
    assert v["longest_consecutive_run"] >= 40
    assert v["passed_40_frames"] is True


def test_ab_pairs_are_preserved_with_hashes(record):
    """A/B 库保留 + sha256；但本轮 L2 未执行，不能记成 L2 对照。"""
    ab = record["ab_comparison"]
    assert ab["produced"] is True, "本轮跑了一对 A/B"
    assert ab["pairs"] >= 1
    for pair in ab["pairs_detail"]:
        for label in ("A", "B"):
            item = pair["databases"][label]
            assert os.path.isfile(item["path"]), item
            assert item["sha256"] == _sha256_file(item["path"]), item
            assert item["verification"]["events"] >= 1
    # 核心诚实点：A 组 layers_not_run、B 组 skipped_no_boxes，两组 L2 都没跑。
    assert ab["l2_executed"] is False
    assert ab["l2_ms_total"] == {"A": 0.0, "B": 0.0}, ab["l2_ms_total"]
    assert ab["crop_images_total"] == {"A": 0, "B": 0}, ab["crop_images_total"]
    assert ab["a_group_l2_status"] == {"layers_not_run": 1}, ab["a_group_l2_status"]
    assert ab["b_group_l2_status"] == {"skipped_no_boxes": 1}, ab["b_group_l2_status"]
    assert ab["not_an_l2_contrast"]["is_l2_contrast"] is False
    assert ab["not_an_l2_contrast"]["left_open_not_fixed_this_round"] is True
    closure = ab["crop_closure"]
    assert "不算闭环" in closure["criterion"]
    assert closure["closed"] is False, "L2 没跑 -> 裁图闭环必须仍开放"
    assert ab["l2_overhead"]["share_of_group_wall_pct"] == 0.0
    assert ab["l2_overhead"]["l2_share_meaningful"] is False
    assert ab["delta"]["wall_decomposition_s"]["closes"] is True
    assert ab["delta"]["wall_delta_contains_l2"] is False


def test_wall_clock_this_round_numbers(record):
    """本轮墙钟 A=71.584 / B=77.257 / 差 5.673，且注明不含 L2。"""
    wall = record["wall_clock"]
    assert wall["this_round"]["A"] == pytest.approx(71.584, abs=1e-3)
    assert wall["this_round"]["B"] == pytest.approx(77.257, abs=1e-3)
    assert wall["this_round"]["delta_s"] == pytest.approx(5.673, abs=1e-3)
    assert "不含 L2" in wall["this_round_note"]


def test_development_violation_recorded(record):
    """受保护文件被改写这件事必须如实入账（含恢复后的 sha256）。"""
    dev = record["development_violation"]
    assert "p71-cost-record.json" in dev["what"]
    assert "6E8960D845856B11" in dev["what"] or "6E8960D845856B11" in dev["final_state"]
    assert "01:51:20" in dev["observed_by"]
    assert dev["guard_added"]
    # 恢复后必须真的回到钉住的字节。
    p71 = os.path.join(REPO, "work", "p71-cost-record.json")
    assert _sha256_file(p71).upper().startswith("6E8960D845856B11"), _sha256_file(p71)


def test_record_never_writes_protected_paths():
    """默认跑不许写受保护文件：目标路径必须不在清单里。"""
    protected = [
        os.path.join(REPO, "work", "p66-longrun-record.json"),
        os.path.join(REPO, "work", "p67-gain-record.json"),
        os.path.join(REPO, "work", "p68-quality-record.json"),
        os.path.join(REPO, "work", "p68-quality-verify.json"),
        os.path.join(REPO, "work", "p69-cost-record.json"),
        os.path.join(REPO, "work", "p70-cost-record.json"),
        os.path.join(REPO, "work", "p71-cost-record.json"),
        os.path.join(REPO, "work", "p71-gap-guarantee.json"),
        os.path.join(REPO, "work", "p71-quality-review.json"),
        os.path.join(REPO, "work", "p71-source-frame-v2.json"),
        os.path.join(REPO, "work", "p71-round.json"),
    ]
    target = os.path.abspath(OUTPUT)
    assert target not in {os.path.abspath(p) for p in protected}
    assert os.path.basename(target) == "p72-cost-record.json"


def test_wall_clock_ledger_keeps_every_number(record):
    """三段历史墙钟差必须逐值落盘，一个都不许丢。"""
    ledger = record["wall_clock_ledger"]
    assert ledger["p70_three_runs"] == list(PRIOR_P70_WALL_DELTAS_S)
    assert ledger["p69_four_runs"] == list(PRIOR_P69_WALL_DELTAS_S)
    assert ledger["history_four_pairs"] == list(PRIOR_HISTORY_WALL_DELTAS_S)
    assert ledger["must_not_be_dropped"] is True
    assert ledger["sign_instability"]["sign_unstable"] is True
    signs = {1 if value > 0 else -1
             for value in (ledger["p70_three_runs"] + ledger["p69_four_runs"]
                           + ledger["history_four_pairs"])}
    assert len(signs) > 1


def test_verdict_wording_and_boundaries(record):
    """结论措辞：只许未观察到可核对增益 / 观察到 X；禁用措辞为空。"""
    verdict = record["verdict"]["value"]
    assert verdict.startswith(VERDICT_PREFIXES), verdict
    assert "证明" not in verdict, verdict
    assert "无收益" not in verdict, verdict
    assert record["forbidden_phrase_scan"]["hits"] == []
    assert scan_forbidden(record) == []
    joined = " ".join(record["cannot_be_concluded_from_this"])
    assert "没测到" in joined or "没有测到" in joined
    assert "统计效力" in joined
    assert "生产级闭环" in joined
    split = record["delivery_split"]
    assert any("L2 净收益" in line for line in split["open"])
    assert ("不得宣布交付" in split["note"]
            or "不宣布交付门闭环" in split["note"]), split["note"]


def test_enhancement_default_and_detector_unchanged(record):
    """默认增强保持关闭；检测配置没被改。"""
    assert record["enhancement_default"]["enabled"] is False
    alignment = record["detector_alignment"]
    assert alignment["model_basename"] == "rtmdet-m-person.onnx"
    assert alignment["classes"] == DETECTOR_CLASSES
    assert alignment["conf_override"] is None
    assert alignment["unchanged_this_round"] is True


def test_evidence_logs_exist(record):
    """记录里引用的日志与导帧必须真的在磁盘上。"""
    logs = record["evidence_logs"]
    checked = 0
    for key, path in logs.items():
        if key == "note":
            continue
        assert os.path.isfile(path), (key, path)
        checked += 1
    assert checked >= 6, checked
    assert os.path.isdir(FRAMES_DIR)


def test_record_on_disk_matches_expectations(record):
    """落盘记录自洽：qualified 列表与逐候选一致。"""
    verdicts = record["candidate_verdicts"]
    qualified_tags = [item["tag"] for item in verdicts if item.get("qualified")]
    assert record["qualified_candidates"] == qualified_tags
    ab = record["ab_comparison"]
    if not ab["produced"]:
        assert ab["pairs"] == 0
        assert ab["why_not"]
    else:
        assert ab["pairs"] >= 1


@pytest.mark.slow
def test_real_ab_native_two_person_material(tmp_path):
    """真实 InternVL + 真实 relsgg L2 + 原生双人素材。"""
    if not REAL_ENABLED:
        pytest.skip("需要 SCAM_P72_REAL=1 才跑真实模型 A/B（默认只跑桩 + 记录断言）")
    slice_path = os.environ.get("SCAM_P72_SLICE")
    if not slice_path or not os.path.isfile(slice_path):
        pytest.skip("需要 SCAM_P72_SLICE 指向本轮原生切片")
    import cv2

    capture = cv2.VideoCapture(slice_path)
    width = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    capture.release()
    assert width * height >= MIN_FRAME_PIXELS, (width, height)
    record = _load_json(OUTPUT) or {}
    assert record.get("material_gate", {}).get("passed") is True
    raw = _load_json(AB_RAW)
    assert raw is not None, AB_RAW
    assert raw["detector"]["conf_override"] is None
    assert raw["crop_closure"]["closed"] is True
    assert raw["delta"]["wall_decomposition_s"]["closes"] is True


def main():
    """直接跑本文件：打印记录摘要；不跑真实模型。"""
    record = _load_json(OUTPUT)
    if record is None:
        print("[p72-cost] 缺少 %s；先跑生成脚本" % (OUTPUT,))
        return 1
    print("[p72-cost] schema=%s" % (record["schema"],))
    print("[p72-cost] evidence_class=%s" % (record["evidence_class"],))
    print("[p72-cost] qualified=%r" % (record["qualified_candidates"],))
    print("[p72-cost] ab_produced=%r pairs=%r"
          % (record["ab_comparison"]["produced"], record["ab_comparison"]["pairs"]))
    print("[p72-cost] verdict=%s" % (record["verdict"]["value"],))
    print("[p72-cost] forbidden_hits=%r" % (record["forbidden_phrase_scan"]["hits"],))
    return 0


if __name__ == "__main__":
    sys.exit(main())
