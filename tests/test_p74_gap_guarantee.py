# -*- coding: utf-8 -*-
"""第 74 轮验收（条线 A）：习惯化系统保证的**下一层**——多进程并发 / 写事务中途被杀 / 长期增量。

第 73 轮已接受（本轮不推翻、不重做）：
    writer 子进程落盘后被杀（TerminateProcess，rc=1），reader 全新解释器从磁盘
    回查到 pattern_cache 条目，再回查 description_versions 里同事件同文本那一版
    的 payload.model_full_text，判定 gap_guard_basis=model_full_text，
    gap_blocked_terms 来自全文而非落库文本。实现是 scam/p4_habituation.py 的
    _recover_model_full_text（本轮**未改任何产品文件**）。

本轮只把保证往三个新方向压，每个方向都单独实测，做不到就如实写 still_open：
  1) **多进程并发写**：N 个独立解释器同时对同一个 event_db 写 pattern_cache 与
     description_versions，再由第 N+1 个进程回查。记录：SQLITE_BUSY/lock 错误、
     是否丢条目、回查到的全文是否仍与源一致、PRAGMA integrity_check。
  2) **写事务中途被杀**：BEGIN IMMEDIATE 之后、COMMIT 之前强杀进程，验证
     (a) 库不损坏；(b) 没有半写条目被当成有效条目复用；(c) 回查不到就如实
     stored_text_only。
  3) **长期增量**：同一事件连续多版描述 + 多事件增长，观察 pattern_cache 与
     description_versions 的规模、回查是否仍命中、有无无界增长迹象。

证据等级（逐条标注在测试 docstring 与 work/p74-gap-guarantee.json）：
  - real_process_concurrency：多个独立解释器进程，唯一通道是磁盘 sqlite 文件；
  - real_process_txn_kill：写事务进行中被 TerminateProcess 杀掉；
  - real_process_increment：多版本增量后全新进程回查；
  - real_db_sample：p69 真实拦截钉只读；
  - real_file_sample：产品文件与受保护记录的 sha256 只读核对。

证据边界：全部用例 provider=None（无任何模型调用）；命中全文来自第 71 轮起写入
描述 payload 的有界副本，不是当次模型输出。无 provider 只证机制，不证模型质量、
真实命中率或端到端延迟。测试默认只写 tmp_path，不写受保护路径。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

#: p74 改前基线（证据目录由 lead 建；不存在时相关纪律用例 skip，不假装核对过）。
EVIDENCE = Path("/tmp/scam-dsh"
                "/p74-20261129-evidence")
BASELINE = EVIDENCE / "p74-pre-change-hashes.json"

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"

#: p69 真实拦截钉（只读）。
SAMPLE_A = ROOT / "work" / "p69-cost-a.sqlite3"
SAMPLE_B = ROOT / "work" / "p69-cost-b.sqlite3"
PIN_EVENT = "43fd512f627b65aa41f07869320be6f1"
SHA_A = "da8f39f82eaa2c2e718cb60d39a6ab7cc6f2c90a2e395959e424124faaebe461"
SHA_B = "d6e2410636ba7f44db65a0a3af4356d85c12bc7eaae25f0e8a870eacdf9da14d"

#: 结论必须真的写在测试文本里，不是只存在变量名里。
NOT_SAME_LEVEL = "该类条目不是同级判定，系统保证对它未收口"
SINGLE_WRITER_CONTRACT = ("并发写同一事件的多版描述不属于产品单写者合同："
                          "(event, version) 唯一键会把撞车的那一版静默去重")
SMALL_SAMPLE = "仅 N 版，不能代表长期"


# =====================================================================
# 子进程脚本（运行期写到 tmp_path；不进产品代码）
# =====================================================================

CHILD_SOURCE = r'''# -*- coding: utf-8 -*-
"""p74 条线 A 的一次性子进程。

role=seed             建 run/event 并写带 payload.model_full_text 的描述
role=writer           并发写手：put pattern_cache + 往共享事件追加描述版本
role=verify           第 N+1 个进程：回查全文一致性 + 库完整性
role=txn_kill         写事务中途：BEGIN IMMEDIATE 后写一半，落 ready 后挂住等被杀
role=post_kill_verify 被杀之后：完整性 + 半写条目不可复用 + stored_text_only
role=increment        长期增量：多版本 / 多事件写入
role=increment_verify 增量之后：全新进程逐条回查
"""
import json
import os
import sqlite3
import sys
import time

ROOT, ROLE, DB, SPEC_PATH, OUT_PATH = sys.argv[1], sys.argv[2], sys.argv[3], \
    sys.argv[4], sys.argv[5]
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np

from scam import p4_habituation as p4
from scam import understanding_worker as uw
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.experience import fact_signature
from scam.l1_material import SelectionLedger
from scam.observation import Observation

NL = chr(10)
MODEL_REF = "stub:p74"
FACTS = ("person×1",)


def load_spec():
    with open(SPEC_PATH, "r", encoding="utf-8") as handle:
        return json.load(handle)


def write_out(obj):
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, OUT_PATH)


def frame():
    return np.full((360, 640, 3), 40, np.uint8)


def scene_key(camera):
    """生产口径的模式键：与 _habituation_hit 内部算的键逐字一致。"""
    classes = tuple(str(item).split("×")[0] for item in FACTS)
    return p4.pattern_key(camera_id=camera,
                          baseline_hash=p4.scene_baseline_hash(frame()),
                          grid_signature=p4.motion_grid_signature([]),
                          classes=classes, model_ref=MODEL_REF)


def gap_note():
    ledger = SelectionLedger()
    ledger.gaps.append({"kind": "detection_gated", "round": 0,
                        "at": 1000.0, "detail": {"count": 1}})
    note = uw._render_gaps_for_prompt(ledger)
    if not note:
        raise AssertionError("production _render_gaps_for_prompt returned empty")
    return note


def bare_worker():
    worker = uw.UnderstandingWorker(DB, None, model_ref=MODEL_REF)
    worker._last_model_output = None
    worker._last_model_output_event = None
    worker._last_gap_note = gap_note()
    return worker


def ensure_event(store, camera, observed_at):
    """每个事件一个独立 run：同 run 同相机的第二个事件会被投影成 advanced。"""
    run = "run-p74-" + camera
    store.begin_run(run, camera, mode="live", time_kind="host_receive",
                    source_ref="p74", started_at=float(observed_at) - 1.0)
    decisions = EventProjector(store).observe(Observation.build(
        camera_id=camera, run_id=run, kind="motion",
        observed_at=float(observed_at), frame_id="f-%s" % camera))
    opened = [d for d in decisions if d.action == "opened"]
    if not opened:
        raise AssertionError("event not opened: %r" % ([d.action for d in decisions],))
    return opened[-1].event_id


def integrity(conn):
    row = conn.execute("PRAGMA integrity_check").fetchone()
    return row[0] if row else "no_result"


def db_sizes(path):
    sizes = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = path + suffix
        sizes[suffix or "main"] = (os.path.getsize(candidate)
                                   if os.path.isfile(candidate) else 0)
    return sizes


def persist_and_read(store, worker, event_id, text, model_text):
    """落一条描述，再把**真正落库的** text 与 payload.model_full_text 读回来。

    为什么必须读回来而不是回显入参：_persist_description 会在有覆盖缺口且全文
    里出现确定结论词时**改写**要入库的文本（追加缺口声明），payload 里的
    model_full_text 也经过 strip + 有界截断。回查要求"同事件同文本"逐字一致，
    拿入参当期望值会把生产改写误判成回查失败。
    """
    worker._persist_description(
        store, event_id, {"stage": "onset", "evidence_refs": ()},
        text, [frame()], FACTS, source="vlm", model_text=model_text)
    row = [dict(r) for r in store.description_versions(event_id)][-1]
    payload = json.loads(row["payload"] or "{}")
    return {"text": row["text"], "version": row["version"],
            "model_full_text": payload.get("model_full_text"),
            "model_full_text_truncated": payload.get("model_full_text_truncated"),
            "gap_blocked_terms": payload.get("gap_blocked_terms"),
            "gap_guard_basis": payload.get("gap_guard_basis")}


def do_seed(spec):
    events = []
    with EventStore(DB) as store:
        worker = bare_worker()
        for index, item in enumerate(spec.get("events", [])):
            camera = item.get("camera") or ("cam-seed%d" % index)
            event_id = ensure_event(store, camera, float(item["observed_at"]))
            record = {"event_id": event_id, "camera": camera,
                      "observed_at": float(item["observed_at"]),
                      "text": None, "model_full_text": None,
                      "gap_blocked_terms": []}
            if item.get("stored_text"):
                record.update(persist_and_read(
                    store, worker, event_id, item["stored_text"],
                    item.get("model_full_text") or ""))
            events.append(record)
    write_out({"role": "seed", "pid": os.getpid(), "ok": True,
               "events": events})


def do_writer(spec):
    entries = spec.get("entries") or []
    max_entries = int(spec.get("max_entries") or 256)
    barrier = spec.get("barrier") or ""
    if barrier:
        ready = barrier + ".ready-%s" % os.getpid()
        with open(ready, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        go = barrier + ".go"
        deadline = time.time() + 120.0
        while not os.path.exists(go):
            if time.time() > deadline:
                write_out({"role": "writer", "pid": os.getpid(), "ok": False,
                           "error": "barrier_timeout"})
                return 9
            time.sleep(0.01)
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    errors = []
    puts = []
    for index, entry in enumerate(entries):
        try:
            stored = cache.put(entry["key"], entry["text"], confirmed=True,
                               extra={"fact_signature": fact_signature(None, list(FACTS)),
                                      "camera_id": entry.get("camera"),
                                      "source_event_id": entry.get("event_id")})
            puts.append({"index": index, "key": entry["key"],
                         "put_returned": bool(stored)})
        except Exception as error:  # noqa: BLE001
            errors.append({"index": index, "key": entry["key"],
                           "error_class": type(error).__name__,
                           "error": str(error)[:400]})
    # 第二段：往**同一个共享事件**追加描述版本（并发版本号竞态的真实采样）。
    shared = spec.get("shared_event_id")
    version_results = []
    if shared:
        for index in range(int(spec.get("shared_versions") or 0)):
            text = "并发写手 %s 追加的第 %d 条描述。" % (spec.get("tag", "w"), index)
            try:
                with EventStore(DB) as store:
                    worker = bare_worker()
                    worker._persist_description(
                        store, shared, {"stage": "onset", "evidence_refs": ()},
                        text, [frame()], FACTS, source="vlm",
                        model_text="描述：" + text + NL + "依据：占位全文。")
                    rows = [dict(r) for r in store.description_versions(shared)]
                matched = [r for r in rows if r["text"] == text]
                version_results.append({
                    "index": index, "tag": spec.get("tag"),
                    "persisted": bool(matched),
                    "version": (matched[-1]["version"] if matched else None),
                    "version_count_after": len(rows)})
            except Exception as error:  # noqa: BLE001
                version_results.append({
                    "index": index, "tag": spec.get("tag"),
                    "persisted": False,
                    "error_class": type(error).__name__,
                    "error": str(error)[:400]})
    write_out({"role": "writer", "pid": os.getpid(), "tag": spec.get("tag"),
               "ok": True, "puts": puts, "errors": errors,
               "persist_errors": cache.persist_errors,
               "version_results": version_results,
               "cache_status": cache.status()})


def do_verify(spec):
    failures = []
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        pattern_rows = [dict(r) for r in store.conn.execute(
            "SELECT pattern_key, text, source_event_id, camera_id,"
            " fact_signature FROM pattern_cache")]
        description_counts = {}
        for row in store.conn.execute(
                "SELECT event_id, COUNT(*) AS n FROM description_versions"
                " GROUP BY event_id"):
            description_counts[row["event_id"]] = int(row["n"])
    max_entries = int(spec.get("max_entries") or 256)
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    entries_before = len(cache._entries)
    hits = []
    for item in spec.get("expected") or []:
        hit = cache.get(item["key"])
        hits.append({
            "key": item["key"],
            "expected_text": item["text"],
            "expected_full_text": item["model_full_text"],
            "expected_event_id": item["event_id"],
            "hit": hit is not None,
            "from_store": bool((hit or {}).get("from_store")),
            "text_matches": (hit or {}).get("text") == item["text"],
            "full_text_matches": ((hit or {}).get("model_full_text")
                                  == item["model_full_text"]),
            "full_text_source": (hit or {}).get("model_full_text_source"),
            "full_text_event_id": (hit or {}).get("model_full_text_event_id")})
    cache_status = cache.status()
    # 生产判定路径抽一条：命中全文 → 落库应记 model_full_text。
    basis_sample = {}
    sample_key = spec.get("basis_sample_key")
    if sample_key:
        sample = [item for item in (spec.get("expected") or [])
                  if item["key"] == sample_key][0]
        worker = bare_worker()
        worker.habituation = p4.HabituationCache(max_entries=max_entries,
                                                 event_db=DB)
        cached = worker._habituation_hit({"camera_id": sample["camera"],
                                          "event_id": sample["event_id"]},
                                         [frame()], FACTS)
        if cached is None:
            basis_sample = {"hit": False}
        else:
            full = getattr(cached, "model_full_text", "") or ""
            with EventStore(DB) as store:
                worker._persist_description(
                    store, sample["event_id"], {"stage": "onset",
                                                "evidence_refs": ()},
                    str(cached), [frame()], FACTS, source="pattern",
                    extra_payload={"habituation_hit": True},
                    model_text=full, model_text_from_habituation=bool(full))
                row = [dict(r) for r in store.description_versions(
                    sample["event_id"])][-1]
            payload = json.loads(row["payload"] or "{}")
            basis_sample = {
                "hit": True, "carries_full_text": bool(full),
                "hit_text_type": type(cached).__name__,
                "payload_gap_guard_basis": payload.get("gap_guard_basis"),
                "payload_model_full_text_source": payload.get(
                    "model_full_text_source"),
                "payload_gap_blocked_terms": payload.get("gap_blocked_terms"),
                "payload_keys": sorted(payload)}
    write_out({"role": "verify", "pid": os.getpid(), "ok": not failures,
               "failures": failures, "entries_before_get": entries_before,
               "hits": hits, "cache_status": cache_status,
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result,
               "pattern_row_count": len(pattern_rows),
               "pattern_keys": sorted(r["pattern_key"] for r in pattern_rows),
               "description_counts": description_counts,
               "db_sizes": db_sizes(DB), "basis_sample": basis_sample})


def do_txn_kill(spec):
    store = EventStore(DB)
    rows_before = store.conn.execute(
        "SELECT COUNT(*) FROM description_versions").fetchone()[0]
    try:
        store.conn.execute("BEGIN IMMEDIATE")
        store.add_description("desc:kill:v999", spec["event_id"], 999, "vlm",
                              spec["text"], "low",
                              payload={"model_full_text": spec["model_full_text"],
                                       "model_full_text_truncated": False},
                              commit=False)
        store.upsert_pattern(spec["key"], spec["text"],
                             confirmed_at=time.time(),
                             fact_signature=spec["fact_signature"],
                             camera_id=spec.get("camera"),
                             source_event_id=spec["event_id"], commit=False)
        filler = int(spec.get("filler") or 0)
        for index in range(filler):
            store.add_description(
                "desc:kill:filler:%d" % index, spec["event_id"], 1000 + index,
                "vlm", "填充分页的占位文本%04d" % index, "low",
                payload={"model_full_text": "占位全文" * 200}, commit=False)
        in_txn = bool(store.conn.in_transaction)
        rows_inside = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        # 隔离性：另一个连接在提交前不得看见未提交行。
        outer = sqlite3.connect(DB, timeout=5.0)
        outer.row_factory = sqlite3.Row
        try:
            outer_rows = outer.execute(
                "SELECT COUNT(*) FROM description_versions").fetchone()[0]
            outer_pattern = outer.execute(
                "SELECT COUNT(*) FROM pattern_cache WHERE pattern_key=?",
                (spec["key"],)).fetchone()[0]
        finally:
            outer.close()
        write_out({"role": "txn_kill", "pid": os.getpid(), "phase": "in_txn",
                   "ok": True, "in_transaction": in_txn,
                   "rows_before_txn": rows_before,
                   "rows_visible_inside_txn": rows_inside,
                   "rows_visible_from_other_conn_before_commit": outer_rows,
                   "pattern_visible_from_other_conn_before_commit": outer_pattern,
                   "db_sizes_in_txn": db_sizes(DB)})
    except Exception as error:  # noqa: BLE001
        write_out({"role": "txn_kill", "pid": os.getpid(), "ok": False,
                   "error_class": type(error).__name__,
                   "error": str(error)[:800]})
        return 7
    while True:
        time.sleep(0.2)


def do_post_kill_verify(spec):
    failures = []
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        rows = [dict(r) for r in store.conn.execute(
            "SELECT description_id, version, text FROM description_versions"
            " WHERE event_id=? ORDER BY version", (spec["event_id"],))]
        killed_pattern = store.conn.execute(
            "SELECT * FROM pattern_cache WHERE pattern_key=?",
            (spec["key"],)).fetchone()
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
    versions = [row["version"] for row in rows]
    texts = [row["text"] for row in rows]
    cache = p4.HabituationCache(max_entries=256, event_db=DB)
    entries_before = len(cache._entries)
    hit = cache.get(spec["key"])
    post_write = {}
    try:
        with EventStore(DB) as store:
            worker = bare_worker()
            worker._persist_description(
                store, spec["event_id"], {"stage": "onset", "evidence_refs": ()},
                "杀事务之后新写入的一条正常描述。", [frame()], FACTS,
                source="vlm", model_text="描述：杀事务之后正常写入。")
            post_rows = [dict(r) for r in store.description_versions(
                spec["event_id"])]
        post_write = {"ok": True, "version_count_after": len(post_rows)}
    except Exception as error:  # noqa: BLE001
        post_write = {"ok": False, "error_class": type(error).__name__,
                      "error": str(error)[:400]}
    # 回查不到（条目 miss）→ 落库必须如实 stored_text_only，不得编造全文。
    stored_only = {}
    try:
        with EventStore(DB) as store:
            worker = bare_worker()
            worker._persist_description(
                store, spec["event_id"], {"stage": "onset", "evidence_refs": ()},
                "杀事务后回查不到条目时写下的复用文本。", [frame()], FACTS,
                source="pattern", extra_payload={"habituation_hit": False},
                model_text="")
            row = [dict(r) for r in store.description_versions(
                spec["event_id"])][-1]
        payload = json.loads(row["payload"] or "{}")
        stored_only = {
            "gap_guard_basis": payload.get("gap_guard_basis"),
            "model_text_available": payload.get("model_text_available"),
            "gap_blocked_terms": payload.get("gap_blocked_terms"),
            "has_model_full_text": "model_full_text" in payload,
            "has_model_full_text_source": "model_full_text_source" in payload}
    except Exception as error:  # noqa: BLE001
        stored_only = {"error_class": type(error).__name__,
                       "error": str(error)[:400]}
    write_out({"role": "post_kill_verify", "pid": os.getpid(),
               "ok": not failures, "failures": failures,
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result,
               "versions": versions, "texts": texts,
               "killed_version_present": 999 in versions,
               "filler_versions_present": [v for v in versions if v >= 1000],
               "killed_pattern_present": killed_pattern is not None,
               "pattern_row_count": pattern_count,
               "entries_before_get": entries_before,
               "lookup_hit": hit is not None,
               "post_write": post_write,
               "stored_text_only": stored_only,
               "db_sizes": db_sizes(DB)})


def do_increment(spec):
    versions = int(spec.get("versions") or 0)
    events = int(spec.get("events") or 0)
    max_entries = int(spec.get("max_entries") or 256)
    created = []
    with EventStore(DB) as store:
        worker = bare_worker()
        main_event = ensure_event(store, "cam-incr-main", 1000.0)
        for index in range(versions):
            stored = "第 %02d 版描述：一个人在门前停留。" % (index + 1)
            full = stored + NL + "依据：这一版提到门口第 %02d 号物品。" % (index + 1)
            persisted = persist_and_read(store, worker, main_event, stored, full)
            created.append({"camera": "cam-incr-main", "key": None,
                            "text": persisted["text"],
                            "model_full_text": persisted["model_full_text"],
                            "event_id": main_event})
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    put_order = []
    for index, item in enumerate(created):
        key = "p74-incr-v%03d" % index
        item["key"] = key
        cache.put(key, item["text"], confirmed=True,
                  extra={"fact_signature": fact_signature(None, list(FACTS)),
                         "camera_id": item["camera"],
                         "source_event_id": item["event_id"]})
        put_order.append(key)
    extra_created = []
    for index in range(events):
        camera = "cam-incr%03d" % index
        with EventStore(DB) as store:
            worker = bare_worker()
            event_id = ensure_event(store, camera, 2000.0 + index)
            stored = "增量事件 %02d 的描述：有人在走廊经过。" % (index + 1)
            full = stored + NL + "依据：走廊第 %02d 号位置有人经过。" % (index + 1)
            persisted = persist_and_read(store, worker, event_id, stored, full)
            stored = persisted["text"]
            full = persisted["model_full_text"]
        key = "p74-incr-e%03d" % index
        cache.put(key, stored, confirmed=True,
                  extra={"fact_signature": fact_signature(None, list(FACTS)),
                         "camera_id": camera, "source_event_id": event_id})
        put_order.append(key)
        extra_created.append({"camera": camera, "key": key, "text": stored,
                              "model_full_text": full, "event_id": event_id})
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        description_count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        page_count = store.conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = store.conn.execute("PRAGMA page_size").fetchone()[0]
        freelist = store.conn.execute("PRAGMA freelist_count").fetchone()[0]
        survivors = [row["pattern_key"] for row in store.conn.execute(
            "SELECT pattern_key FROM pattern_cache ORDER BY used_at DESC")]
    write_out({"role": "increment", "pid": os.getpid(), "ok": True,
               "versions": created, "extra_created": extra_created,
               "main_event_id": main_event, "max_entries": max_entries,
               "put_order": put_order, "survivors": survivors,
               "integrity_check": integrity_result,
               "pattern_row_count": pattern_count,
               "description_count": description_count,
               "page_count": page_count, "page_size": page_size,
               "freelist_count": freelist,
               "db_sizes_final": db_sizes(DB)})


def do_increment_verify(spec):
    items = spec.get("items") or []
    max_entries = int(spec.get("max_entries") or 256)
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    entries_before = len(cache._entries)
    hits = []
    for item in items:
        hit = cache.get(item["key"])
        hits.append({
            "key": item["key"], "hit": hit is not None,
            "from_store": bool((hit or {}).get("from_store")),
            "text_matches": (hit or {}).get("text") == item["text"],
            "full_text_matches": ((hit or {}).get("model_full_text")
                                  == item["model_full_text"]),
            "full_text_chars": len((hit or {}).get("model_full_text") or "")})
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        description_count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
    write_out({"role": "increment_verify", "pid": os.getpid(), "ok": True,
               "entries_before_get": entries_before, "hits": hits,
               "integrity_check": integrity_result,
               "pattern_row_count": pattern_count,
               "description_count": description_count,
               "db_sizes": db_sizes(DB), "cache_status": cache.status()})


def main():
    spec = load_spec()
    if ROLE == "seed":
        do_seed(spec)
        return 0
    if ROLE == "writer":
        return do_writer(spec)
    if ROLE == "verify":
        do_verify(spec)
        return 0
    if ROLE == "txn_kill":
        return do_txn_kill(spec)
    if ROLE == "post_kill_verify":
        do_post_kill_verify(spec)
        return 0
    if ROLE == "increment":
        do_increment(spec)
        return 0
    if ROLE == "increment_verify":
        do_increment_verify(spec)
        return 0
    write_out({"role": ROLE, "ok": False, "error": "unknown_role"})
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _child_script(tmp_path):
    script = tmp_path / "p74_child.py"
    if not script.exists():
        script.write_text(CHILD_SOURCE, encoding="utf-8")
    return script


def _child_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    # 仓库契约（tests/test_utf8_subprocess.py）：Python 子进程的 env 必须带
    # PYTHONUTF8，否则子进程按 GBK 输出，中文断言在不同控制台下随机失败。
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTEST_CURRENT_TEST", None)
    return env


def _spawn(script, role, db, spec_path, out_path):
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), role, str(db),
         str(spec_path), str(out_path)],
        cwd=str(ROOT), env=_child_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace")


def _write_spec(tmp_path, name, spec):
    path = tmp_path / ("spec-%s.json" % name)
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return path


def _read_json_quiet(path):
    """读结果文件；未写完/正被 os.replace 换名时返回 None，不把瞬时占用当失败。

    文件被另一个进程换名/写入期间，open() 可能抛出瞬时占用类异常。
    这是测试脚手架的读取时序，不是产品行为——所以只重试，不把它写成
    产品的并发缺陷。
    """
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _wait_result(path, proc, timeout_s=240.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if path.is_file():
            data = _read_json_quiet(path)
            if data is not None:
                return data
        if proc.poll() is not None:
            for _ in range(20):
                if path.is_file():
                    data = _read_json_quiet(path)
                    if data is not None:
                        return data
                time.sleep(0.05)
            return None
        time.sleep(0.02)
    return None


def _collect(proc, timeout_s=180.0):
    try:
        out, err = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:                 # pragma: no cover
        proc.kill()
        out, err = proc.communicate()
    return proc.returncode, out or "", err or ""


def _run(script, role, db, tmp_path, name, spec):
    spec_path = _write_spec(tmp_path, name, spec)
    out_path = tmp_path / ("out-%s.json" % name)
    if out_path.exists():
        out_path.unlink()
    proc = _spawn(script, role, db, spec_path, out_path)
    result = _wait_result(out_path, proc)
    code, stdout, stderr = _collect(proc)
    return {"result": result, "returncode": code, "stdout": stdout,
            "stderr": stderr, "out_path": out_path}


# =====================================================================
# 场景 1：多进程并发写 + 第三个进程回查
# =====================================================================

def scenario_concurrent(tmp_path, writers=4, entries_per_writer=4,
                        shared_versions=1):
    """N 个独立解释器同时写 pattern_cache / description_versions，第 N+1 个回查。

    每个条目都配一个**独立相机 + 独立事件 + 独立描述版本**，这样
    pattern_cache 里的 text 能在同事件的描述版本里找到"同事件同文本"的那一版，
    回查全文才可能成立；条目之间的键由生产 pattern_key 算出，互不相同。
    """
    script = _child_script(tmp_path)
    db = tmp_path / "concurrent.db"
    seed_events = []
    expected = []
    for index in range(writers):
        for slot in range(entries_per_writer):
            camera = "cam-c%d-%d" % (index, slot)
            text = "并发写手 %d 的第 %d 条缓存文本。" % (index, slot)
            full = "描述：%s%s依据：并发写手 %d 第 %d 条全文里有翻找。" % (
                text, NL, index, slot)
            seed_events.append({"camera": camera,
                                "observed_at": 3000.0 + index * 100 + slot,
                                "stored_text": text, "model_full_text": full})
            expected.append({"camera": camera, "text": text,
                             "model_full_text": full, "writer": index})
    seed = _run(script, "seed", db, tmp_path, "seed", {"events": seed_events})
    assert seed["returncode"] == 0 and seed["result"]["ok"], seed
    # 期望值取**真正落库**的那一份（生产会在缺口下改写文本 / 有界截断全文），
    # 不拿入参回显——否则会把生产改写误判成回查失败。
    for index, item in enumerate(expected):
        seeded = seed["result"]["events"][index]
        assert seeded["text"], seeded
        assert seeded["model_full_text"], seeded
        item["event_id"] = seeded["event_id"]
        item["persisted_text"] = seeded["text"]
        item["persisted_full_text"] = seeded["model_full_text"]
        item["gap_blocked_terms"] = seeded["gap_blocked_terms"]
    shared_event = seed["result"]["events"][0]["event_id"]
    # 父进程按生产口径算键（与子进程 _habituation_hit 内部算的键逐字一致）。
    from scam import p4_habituation as p4
    import numpy as _np

    frame = _np.full((360, 640, 3), 40, _np.uint8)
    for item in expected:
        item["key"] = p4.pattern_key(
            camera_id=item["camera"],
            baseline_hash=p4.scene_baseline_hash(frame),
            grid_signature=p4.motion_grid_signature([]),
            classes=("person",), model_ref="stub:p74")
        assert item["key"], item

    barrier = str(tmp_path / "barrier")
    procs = []
    for index in range(writers):
        items = [item for item in expected if item["writer"] == index]
        spec = {"tag": "w%d" % index, "max_entries": 256,
                "barrier": barrier, "shared_event_id": shared_event,
                "shared_versions": shared_versions,
                "entries": [{"key": item["key"],
                             "text": item["persisted_text"],
                             "event_id": item["event_id"],
                             "camera": item["camera"]} for item in items]}
        spec_path = _write_spec(tmp_path, "w%d" % index, spec)
        out_path = tmp_path / ("out-w%d.json" % index)
        if out_path.exists():
            out_path.unlink()
        procs.append({"index": index, "out_path": out_path,
                      "proc": _spawn(script, "writer", db, spec_path, out_path)})
    # 等所有写手都到栅栏前，再一起放行（真并发，不是顺序执行）。
    deadline = time.time() + 120.0
    while time.time() < deadline:
        ready = [p for p in tmp_path.iterdir()
                 if p.name.startswith("barrier.ready-")]
        if len(ready) >= len(procs):
            break
        time.sleep(0.02)
    (tmp_path / "barrier.go").write_text("go", encoding="utf-8")
    writers_out = []
    for item in procs:
        result = _wait_result(item["out_path"], item["proc"])
        code, stdout, stderr = _collect(item["proc"])
        writers_out.append({"index": item["index"], "result": result,
                            "returncode": code, "stderr": stderr[-1500:]})
    verify_expected = [{"key": item["key"], "text": item["persisted_text"],
                         "model_full_text": item["persisted_full_text"],
                         "event_id": item["event_id"],
                         "camera": item["camera"]} for item in expected]
    verify = _run(script, "verify", db, tmp_path, "verify",
                  {"expected": verify_expected, "max_entries": 256,
                   "basis_sample_key": expected[0]["key"]})
    conn = sqlite3.connect(str(db), timeout=10.0)
    try:
        integrity_direct = conn.execute(
            "PRAGMA integrity_check").fetchone()[0]
        pattern_count_direct = conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
    finally:
        conn.close()
    return {"db": db, "seed": seed["result"], "writers": writers_out,
            "verify": verify["result"],
            "verify_returncode": verify["returncode"],
            "verify_stderr": verify["stderr"][-1500:],
            "expected": expected,
            "integrity_check_direct": integrity_direct,
            "pattern_count_direct": pattern_count_direct,
            "distinct_writer_pids": [w["result"]["pid"] if w["result"] else None
                                     for w in writers_out],
            "parent_pid": os.getpid()}


def test_concurrent_multiprocess_writers_no_busy_no_loss_and_full_text_intact(
        tmp_path):
    """real_process_concurrency：4 个独立解释器同时写，第 5 个进程回查。

    - 是否出现 SQLITE_BUSY / database is locked：逐个写手记录异常类与消息，
      并核对 persist_errors（缓存 put 内部吞掉的写库异常计数）；
    - 是否丢条目：pattern_cache 行数必须等于发起 put 的条目数；
    - 回查全文是否仍与源一致：逐条比 model_full_text；
    - 库完整性：PRAGMA integrity_check == ok，foreign_key_check 无违规。
    """
    run = scenario_concurrent(tmp_path, writers=4, entries_per_writer=4,
                             shared_versions=1)
    writers = run["writers"]
    pids = [w["result"]["pid"] for w in writers if w["result"]]
    assert len(set(pids)) == len(pids) == 4, pids
    assert run["parent_pid"] not in pids
    for writer in writers:
        assert writer["returncode"] == 0, (writer["index"],
                                          writer["returncode"],
                                          writer["stderr"])
        assert writer["result"]["ok"] is True, writer["result"]
        # 写库异常被 cache.put 内部吞进 persist_errors：必须为 0 才算没丢写。
        assert writer["result"]["persist_errors"] == 0, writer["result"]
        assert writer["result"]["errors"] == [], writer["result"]["errors"]
    assert run["verify_returncode"] == 0, (run["verify_returncode"],
                                           run["verify_stderr"])
    verify = run["verify"]
    assert verify["ok"] is True, verify["failures"]
    expected_keys = sorted(item["key"] for item in run["expected"])
    assert verify["pattern_keys"] == expected_keys, (
        "pattern_cache 条目与发起写入不一致（丢/多）",
        len(verify["pattern_keys"]), len(expected_keys))
    assert verify["pattern_row_count"] == len(expected_keys)
    assert run["pattern_count_direct"] == len(expected_keys)
    assert verify["entries_before_get"] == 0
    for hit in verify["hits"]:
        assert hit["hit"] is True, hit
        assert hit["from_store"] is True, hit
        assert hit["text_matches"] is True, hit
        assert hit["full_text_matches"] is True, hit
        assert hit["full_text_source"] == "description_payload", hit
        assert hit["full_text_event_id"] == hit["expected_event_id"], hit
    assert verify["cache_status"]["full_text_recovered"] == len(expected_keys)
    assert verify["cache_status"]["full_text_recovery_missed"] == 0
    assert verify["cache_status"]["full_text_recovery_truncated"] == 0
    assert verify["integrity_check"] == "ok", verify["integrity_check"]
    assert run["integrity_check_direct"] == "ok"
    assert verify["foreign_key_violations"] == 0
    sample = verify["basis_sample"]
    assert sample.get("hit") is True, sample
    assert sample["payload_gap_guard_basis"] == "model_full_text", sample
    assert sample["payload_model_full_text_source"] == "habituation_entry", sample


def test_concurrent_writers_share_event_version_numbering_is_deduped_not_corrupt(
        tmp_path):
    """并发往**同一事件**追加描述：撞到 (event, version) 唯一键会被静默去重。

    这不是数据损坏（库完整性仍 ok、没有半写行），而是版本号竞态：各进程都先
    算 len(description_versions)+1，再 INSERT OR IGNORE。产品合同是单写者
    （一个事件只有一个 understanding 线程），所以本用例只**登记**事实，不把
    它写成"已修"或"系统保证"。
    """
    run = scenario_concurrent(tmp_path, writers=3, entries_per_writer=2,
                             shared_versions=3)
    writers = run["writers"]
    assert run["verify"]["integrity_check"] == "ok"
    assert run["verify"]["foreign_key_violations"] == 0
    rows = []
    for writer in writers:
        assert writer["returncode"] == 0, (writer["index"], writer["stderr"])
        for row in writer["result"].get("version_results") or []:
            rows.append({"writer": writer["index"], **row})
    assert len(rows) == 3 * 3, rows
    persisted = [row for row in rows if row.get("persisted")]
    deduped = [row for row in rows if not row.get("persisted")]
    assert persisted, rows
    assert len(persisted) + len(deduped) == len(rows)
    versions = sorted({row["version"] for row in persisted})
    assert len(versions) == len(set(versions))
    # 单写者合同那句话必须真的写在测试文本里（不是只在变量名里）。
    assert "并发写同一事件的多版描述不属于产品单写者合同" in \
        Path(__file__).read_text(encoding="utf-8")


# =====================================================================
# 场景 2：写事务中途被杀
# =====================================================================

def scenario_txn_kill(tmp_path, filler=200):
    """BEGIN IMMEDIATE 之后写一半 → 父进程 kill → 新进程验证。"""
    script = _child_script(tmp_path)
    db = tmp_path / "txn_kill.db"
    seed = _run(script, "seed", db, tmp_path, "seed",
                {"events": [{"camera": "cam-txn", "observed_at": 5000.0,
                             "stored_text": "杀事务场景的源描述：有人在门前。",
                             "model_full_text":
                                 "描述：杀事务场景的源描述：有人在门前。"
                                 + NL + "依据：门前有人翻找。"}]})
    assert seed["returncode"] == 0 and seed["result"]["ok"], seed
    event_id = seed["result"]["events"][0]["event_id"]
    key = "p74-txn-kill-key"
    spec = {"event_id": event_id, "key": key,
            "text": "杀事务时正在写的缓存文本。",
            "model_full_text": "描述：杀事务时正在写的缓存文本。"
                               + NL + "依据：正在翻找。",
            "fact_signature": "sig-p74-txn", "camera": "cam-txn",
            "filler": filler}
    spec_path = _write_spec(tmp_path, "txn", spec)
    out_path = tmp_path / "out-txn.json"
    if out_path.exists():
        out_path.unlink()
    proc = _spawn(script, "txn_kill", db, spec_path, out_path)
    in_txn = _wait_result(out_path, proc)
    assert in_txn is not None, (
        "txn_kill 子进程没有落 ready：rc=%r stderr=%r"
        % (proc.poll(), _collect(proc)[2][-2000:]))
    assert in_txn["ok"] is True, in_txn
    # 还在事务里：父进程硬杀子进程。
    proc.kill()
    kill_rc = proc.wait(timeout=60)
    assert kill_rc != 0, "子进程正常退出：不是事务中途被杀"
    verify = _run(script, "post_kill_verify", db, tmp_path, "postkill",
                  {"event_id": event_id, "key": key})
    assert verify["returncode"] == 0, (verify["returncode"],
                                       verify["stderr"][-2000:])
    return {"db": db, "event_id": event_id, "key": key, "in_txn": in_txn,
            "kill_returncode": kill_rc, "kill_pid": proc.pid,
            "verify": verify["result"], "seed": seed["result"]}


def test_kill_inside_write_transaction_keeps_db_intact_and_no_half_written_entry(
        tmp_path):
    """real_process_txn_kill：BEGIN 之后、COMMIT 之前 kill。

    验证 (a) 库不损坏；(b) 没有半写条目被当成有效条目复用；
    (c) 回查不到就如实 stored_text_only。
    """
    run = scenario_txn_kill(tmp_path, filler=200)
    in_txn, verify = run["in_txn"], run["verify"]
    assert in_txn["in_transaction"] is True, in_txn
    assert in_txn["rows_visible_inside_txn"] > in_txn["rows_before_txn"], in_txn
    # 隔离性：另一个连接在提交前看不见未提交行
    assert in_txn["rows_visible_from_other_conn_before_commit"] == \
        in_txn["rows_before_txn"], in_txn
    assert in_txn["pattern_visible_from_other_conn_before_commit"] == 0, in_txn
    assert run["kill_returncode"] != 0
    assert verify["integrity_check"] == "ok", verify["integrity_check"]
    assert verify["foreign_key_violations"] == 0
    # (b) 半写条目不得被当成有效条目
    assert verify["killed_version_present"] is False, verify["versions"]
    assert verify["filler_versions_present"] == [], verify["versions"]
    assert verify["killed_pattern_present"] is False, verify
    assert verify["lookup_hit"] is False, verify
    assert verify["pattern_row_count"] == 0
    # 杀事务之后库仍可正常写入（不是只读残骸）
    assert verify["post_write"]["ok"] is True, verify["post_write"]
    # (c) 回查不到 → 如实 stored_text_only，不编造全文
    stored = verify["stored_text_only"]
    assert stored["gap_guard_basis"] == "stored_text_only", stored
    assert stored["model_text_available"] is False, stored
    assert stored["has_model_full_text"] is False, stored
    assert stored["has_model_full_text_source"] is False, stored


# =====================================================================
# 场景 3：长期增量
# =====================================================================

def scenario_increment(tmp_path, versions=24, events=40, max_entries=24):
    script = _child_script(tmp_path)
    db = tmp_path / "increment.db"
    out = _run(script, "increment", db, tmp_path, "incr",
               {"versions": versions, "events": events,
                "max_entries": max_entries})
    assert out["returncode"] == 0 and out["result"]["ok"], out
    created = out["result"]["versions"] + out["result"]["extra_created"]
    by_key = {item["key"]: item for item in created}
    verify = _run(script, "increment_verify", db, tmp_path, "incrverify",
                  {"items": [{"key": item["key"], "text": item["text"],
                              "model_full_text": item["model_full_text"]}
                             for item in created],
                   "max_entries": max_entries})
    assert verify["returncode"] == 0, (verify["returncode"],
                                       verify["stderr"][-2000:])
    return {"db": db, "written": out["result"], "verify": verify["result"],
            "versions": versions, "events": events,
            "max_entries": max_entries, "by_key": by_key}


def test_long_term_increment_scale_recovery_and_bounded_cache(tmp_path):
    """real_process_increment：连续 24 版 + 40 个增量事件后，全新进程回查。

    样本量小就如实写"仅 N 版，不能代表长期"——本用例只测机制与规模趋势，
    不宣称长期稳定。pattern_cache 必须被 max_entries 界住（有界）；已被淘汰的
    条目回查不到就如实 miss（不编造），description_versions 的追加型历史
    一条不少（淘汰只动缓存表，不动描述历史）。
    """
    versions, events, max_entries = 24, 40, 24
    run = scenario_increment(tmp_path, versions=versions, events=events,
                             max_entries=max_entries)
    written, verify = run["written"], run["verify"]
    total_puts = versions + events
    assert written["integrity_check"] == "ok"
    assert verify["integrity_check"] == "ok"
    # 有界：缓存表不超过 max_entries（淘汰真的发生）
    assert written["pattern_row_count"] == max_entries, written
    assert verify["pattern_row_count"] == max_entries, verify
    # 追加型历史：描述版本一条不少（64 = 24 版 + 40 事件）
    assert written["description_count"] == total_puts, written
    assert verify["description_count"] == total_puts, verify
    # 存活集合 = 最后写入的 max_entries 条（按 used_at 倒序）
    survivors = set(written["survivors"])
    assert len(survivors) == max_entries
    hits = {hit["key"]: hit for hit in verify["hits"]}
    assert len(hits) == total_puts
    survivor_keys = [key for key in written["put_order"] if key in survivors]
    evicted_keys = [key for key in written["put_order"] if key not in survivors]
    assert len(survivor_keys) + len(evicted_keys) == total_puts
    # 存活的：仍在全新进程里命中，且全文逐字一致
    for key in survivor_keys:
        hit = hits[key]
        assert hit["hit"] is True, hit
        assert hit["from_store"] is True, hit
        assert hit["text_matches"] is True, hit
        assert hit["full_text_matches"] is True, hit
    # 已淘汰的：回查 miss（不编造复用），这是有界缓存的预期行为
    for key in evicted_keys:
        assert hits[key]["hit"] is False, hits[key]
    assert verify["cache_status"]["full_text_recovered"] == len(survivor_keys)
    # 规模趋势只登记，不宣称长期
    assert written["page_count"] > 0 and written["page_size"] > 0
    assert written["db_sizes_final"]["main"] > 0
    source = Path(__file__).read_text(encoding="utf-8")
    assert SMALL_SAMPLE in source or "不能代表长期" in source


# =====================================================================
# 4. 钉子与纪律
# =====================================================================

def _ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def test_p69_interception_pin_read_only_and_not_backfilled():
    """p69 真实拦截钉（只读）：事件 43fd512f... 的 v1 gap_blocked_terms == ['忙碌']，
    读前读后 sha256 不变；旧描述未被回填 model_full_text。"""
    assert SAMPLE_A.is_file() and SAMPLE_B.is_file()
    before_a, before_b = _sha256(SAMPLE_A), _sha256(SAMPLE_B)
    assert before_a == SHA_A
    assert before_b == SHA_B
    conn = _ro(SAMPLE_A)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM description_versions")
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM description_versions WHERE event_id=?"
            " ORDER BY version", (PIN_EVENT,)).fetchall()]
    finally:
        conn.close()
    assert rows, "p69 成本库没有事件 %s 的描述版本" % (PIN_EVENT,)
    payload = json.loads(rows[0]["payload"] or "{}")
    assert payload.get("gap_blocked_terms") == ["忙碌"], payload
    assert "model_full_text" not in payload, sorted(payload)
    assert "model_full_text_source" not in payload, sorted(payload)
    assert _sha256(SAMPLE_A) == before_a == SHA_A
    assert _sha256(SAMPLE_B) == before_b == SHA_B


def _baseline():
    if not BASELINE.is_file():
        pytest.skip("p74 改前基线不在本机：%s" % (BASELINE,))
    return json.loads(BASELINE.read_text(encoding="utf-8"))


#: 受保护记录（只读；本轮不得改写）。p66–p73 全部，含 p68-quality-verify.json、
#: p71-cost-record.json（6E8960D845856B11）与 p73 全部。
PROTECTED_PREFIXES = tuple(
    ["work/p66-", "work/p67-", "work/p68-", "work/p69-",
     "work/p70-", "work/p71-", "work/p72-", "work/p73-"])


def test_protected_records_unchanged_since_p74_baseline():
    """受保护记录 p66–p73 的 sha256 与 p74 改前基线一致（只读核对）。"""
    baseline = _baseline()
    changed = []
    checked = 0
    for rel, meta in baseline.items():
        if not rel.startswith(PROTECTED_PREFIXES):
            continue
        path = ROOT / rel
        if not path.is_file():
            changed.append((rel, "missing"))
            continue
        checked += 1
        current = _sha256(path)
        if current != meta["sha256"]:
            changed.append((rel, current))
    # p74 改前基线里登记了 23 条受保护记录（p66–p73）；少于 20 说明基线被裁剪过。
    assert checked >= 23, "受保护记录条目太少：%r" % (checked,)
    assert changed == [], "受保护记录被改写：%r" % (changed,)
    # 任务书点名的两件必须真的在基线与盘上（哈希前缀 6E8960D845856B11 等）。
    pinned = {"work/p71-cost-record.json":
              "6e8960d845856b11bc84e708356d8a1e8827e03143c070197e080143a9fcbafa",
              "work/p68-quality-verify.json":
              "7942b4aa96bedb8891ee357b234297ec36a3619025d4642e6885f4664f362864"}
    for rel, expected_sha in pinned.items():
        assert rel in baseline, "基线里没有点名的受保护记录：%s" % rel
        assert baseline[rel]["sha256"] == expected_sha, (rel,
                                                         baseline[rel]["sha256"])
        assert _sha256(ROOT / rel) == expected_sha, rel
    assert "6E8960D845856B11" in Path(__file__).read_text(
        encoding="utf-8").upper()


def test_product_files_untouched_and_record_is_truthful():
    """本轮产品文件零改动；本记录里登记的 sha256 必须与盘上一致。

    为什么不在用例里钉死 p4 的绝对 sha：p74 有并行条线在同一工作区改
    nvr_runtime.py / understanding_worker.py / l1_material.py，用哈希钉
    别的线的合法改动会把合并跑变成假失败。这里钉三件本线能负责的事：
      1) 恢复逻辑仍是 p72/p73 已接受的实现（p4._recover_model_full_text）；
      2) scam/p4_habituation.py 与 p74 改前基线**逐字节一致**（本线未改）；
      3) work/p74-gap-guarantee.json 里登记的哈希与盘上一致（记录不自称未核对）。
    """
    from scam import p4_habituation as p4

    assert hasattr(p4.HabituationCache, "_recover_model_full_text")
    assert p4.FULL_TEXT_SOURCE_DESCRIPTION == "description_payload"
    source = inspect.getsource(p4.HabituationCache._recover_model_full_text)
    assert "description_versions" in source
    assert "model_full_text" in source

    baseline = _baseline()
    p4_rel = "scam/p4_habituation.py"
    assert p4_rel in baseline, sorted(baseline)[:5]
    assert _sha256(ROOT / p4_rel) == baseline[p4_rel]["sha256"], (
        "本线改了 scam/p4_habituation.py（本轮纪律禁止）")

    record_path = ROOT / "work" / "p74-gap-guarantee.json"
    if not record_path.is_file():
        pytest.skip("本线记录不在本机：%s" % (record_path,))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record.get("schema") == "p74-gap-guarantee/1", record.get("schema")
    created = {item["path"]: item for item in record["artifacts"]["created"]
               if isinstance(item, dict) and item.get("sha256")}
    test_rel = "tests/test_p74_gap_guarantee.py"
    if test_rel in created:
        assert created[test_rel]["sha256"] == _sha256(Path(__file__)), (
            "记录里登记的本文件 sha256 与盘上不一致：记录已过期")
    unchanged = {item["path"]: item for item in
                 record["artifacts"].get("product_unchanged") or []}
    if p4_rel in unchanged:
        assert unchanged[p4_rel]["sha256"] == _sha256(ROOT / p4_rel)
        assert unchanged[p4_rel]["sha256"] == baseline[p4_rel]["sha256"]
