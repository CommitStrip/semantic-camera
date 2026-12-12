# -*- coding: utf-8 -*-
"""第 75 轮验收（条线 A）：习惯化系统保证——**只扩证据范围**，不升级为系统保证已收口。

第 72–74 轮已接受（本轮不推翻、不重做）：
    - 重建后回查 pattern_cache.source_event_id → description_versions 同事件同文本
      那一版 payload.model_full_text，判定 gap_guard_basis=model_full_text；
    - 真实进程 kill 再起（writer 子进程 ls TerminateProcess 后被全新解释器读到）；
    - 4 写手 16 条并发写全落、0 BUSY；
    - 写事务「BEGIN 之后、COMMIT 之前」被杀（回滚干净、无半写泄漏、stored_text_only）；
    - 24 版 / 40 事件小样本增量（pattern_cache 有界 24、description_versions 64）。

本轮只把证据范围往四个方向扩，做不到就如实写 still_open（见 work/p75-gap-guarantee.json）：
  1) **更大规模并发**：12 个独立解释器写手（栅栏同时放行）写 36 条 pattern_cache
     + 24 次共享事件版本追加；记录 BUSY/lock 错误数、丢失数、integrity_check、耗时。
  2) **更贴近 COMMIT 的被杀点**：用 sqlite3 set_trace_callback 在 COMMIT **语句本身**
     前后打点（比第 74 轮「写完、提交前」更精确的定位），并在边界上采样若干延迟，
     逐个记录 WAL 文件状态与 integrity_check。
  3) **更长增量**：120 版 + 40 事件（共 160 次 put），两组 max_entries（24 / 256），
     观察 pattern_cache 是否仍被 max_entries 界住、description_versions 是否线性增长、
     回查命中率。
  4) **description_versions 保留期**：读代码确认有没有保留/清理路径，再用事件保留期
     级联删除实测「清理后回查行为」——这条会退化，必须如实登记。

证据等级（逐条标注在用例 docstring 与 work/p75-gap-guarantee.json）：
  - real_process_concurrency：多个独立解释器进程，唯一通道是磁盘 sqlite 文件；
  - real_process_commit_boundary_kill：在 COMMIT 语句打点后被杀，含边界采样；
  - real_process_increment：160 次写入后全新进程回查；
  - real_process_retention_cascade：事件保留期级联删除后全新进程回查；
  - real_write_isolated_db：L4 无同级文本不判定（可再读回归）；
  - real_db_sample：p69 真实拦截钉只读；
  - real_file_sample：产品文件与受保护记录的 sha256 只读核对。

证据边界：全部用例 provider=None（无任何模型调用）；命中全文来自第 71 轮起写入
描述 payload 的有界副本，不是当次模型输出。无 provider 只证机制，不证模型质量、
真实命中率或端到端延迟。测试默认只写 tmp_path，不写受保护路径；只有显式设置
P75_EVIDENCE_DIR 时才把测量结果另存一份到证据目录 logs/。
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

#: 本轮证据目录（由 lead 建；不存在时证据另存与基线核对用例 skip，不假装核对过）。
EVIDENCE = Path(os.environ.get(
    "P75_EVIDENCE_DIR",
    "/tmp/scam-dsh/p75-20261129-evidence"))
BASELINE = EVIDENCE / "p75-baseline.json"

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"

#: p69 真实拦截钉（只读）。
SAMPLE_A = ROOT / "work" / "p69-cost-a.sqlite3"
SAMPLE_B = ROOT / "work" / "p69-cost-b.sqlite3"
PIN_EVENT = "43fd512f627b65aa41f07869320be6f1"
SHA_A = "da8f39f82eaa2c2e718cb60d39a6ab7cc6f2c90a2e395959e424124faaebe461"
SHA_B = "d6e2410636ba7f44db65a0a3af4356d85c12bc7eaae25f0e8a870eacdf9da14d"

#: 结论必须真的写在测试文本里，不是只存在变量名里。
SINGLE_WRITER_CONTRACT = ("并发写同一事件的多版描述不属于产品单写者合同："
                          "(event, version) 唯一键会把撞车的那一版静默去重")
NO_RETENTION_OF_ITS_OWN = ("description_versions 自己没有保留期：它随事件存在，"
                           "只有事件被保留期级联删除时才跟着消失")
RETENTION_DEGRADES_FULL_TEXT = ("事件被保留期清理后，pattern_cache 条目仍在、仍能命中，"
                                "但同级全文已随事件消失——该条目从此只能 stored_text_only")
NOT_SAME_LEVEL = "该类条目不是同级判定，系统保证对它未收口"
BOUNDARY_SAMPLING = ("边界采样只能报告「每个延迟下最终是提交了还是回滚了」，"
                     "无法证明杀点落在 SQLite 内部提交帧写入的那几条指令之间")


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _evidence(name, payload):
    """把测量结果另存一份到证据目录 logs/（只在目录存在时写；不写受保护路径）。"""
    logs = EVIDENCE / "logs"
    if not logs.is_dir():
        return None
    path = logs / ("%s.json" % name)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1,
                               default=str), encoding="utf-8")
    return path


# =====================================================================
# 子进程脚本（运行期写到 tmp_path；不进产品代码）
# =====================================================================

CHILD_SOURCE = r'''# -*- coding: utf-8 -*-
"""p75 条线 A 的一次性子进程。

role=seed               建 run/event 并写带 payload.model_full_text 的描述
role=writer             并发写手：put pattern_cache + 往共享事件追加描述版本
role=verify             第 N+1 个进程：回查全文一致性 + 库完整性
role=commit_probe       在 COMMIT 语句打点：write_out(phase=pre_commit) 后可被杀
role=commit_verify      被杀之后：完整性 + 提交/回滚判定 + WAL 状态
role=increment          长增量：多版 / 多事件写入（一次 put 一条）
role=increment_verify   增量之后：全新进程逐条回查
role=retention_setup    保留期场景：建事件 + 带全文描述 + 指向该事件的缓存条目
role=retention_verify   回查该条目（清理前）
role=retention_purge    按事件保留期口径删除事件（closed_events_before + delete_events）
role=retention_after    回查该条目（清理后）：命中仍在但全文没了
"""
import json
import os
import sqlite3
import sys
import time
import traceback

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
MODEL_REF = "stub:p75"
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
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_gap_note = gap_note()
    return worker


def ensure_event(store, camera, observed_at):
    """每个事件一个独立 run：同 run 同相机的第二个事件会被投影成 advanced。"""
    run = "run-p75-" + camera
    store.begin_run(run, camera, mode="live", time_kind="host_receive",
                    source_ref="p75", started_at=float(observed_at) - 1.0)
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


def db_pragmas(conn):
    out = {}
    for name in ("journal_mode", "synchronous", "busy_timeout", "page_size",
                 "page_count", "freelist_count"):
        try:
            row = conn.execute("PRAGMA %s" % name).fetchone()
            out[name] = row[0] if row else None
        except Exception as error:  # noqa: BLE001
            out[name] = "error:%s" % type(error).__name__
    return out


def persist_and_read(store, worker, event_id, text, model_text):
    """落一条描述，再把**真正落库的** text 与 payload.model_full_text 读回来。"""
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
    t_start = time.time()
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    errors = []
    puts = []
    for index, entry in enumerate(entries):
        started = time.time()
        try:
            stored = cache.put(entry["key"], entry["text"], confirmed=True,
                               extra={"fact_signature": fact_signature(None, list(FACTS)),
                                      "camera_id": entry.get("camera"),
                                      "source_event_id": entry.get("event_id")})
            puts.append({"index": index, "key": entry["key"],
                         "put_returned": bool(stored),
                         "elapsed_ms": round((time.time() - started) * 1000.0, 2)})
        except Exception as error:  # noqa: BLE001
            errors.append({"index": index, "key": entry["key"],
                           "error_class": type(error).__name__,
                           "error": str(error)[:400],
                           "elapsed_ms": round((time.time() - started) * 1000.0, 2)})
    # 第二段：往**同一个共享事件**追加描述版本（并发版本号竞态的采样）。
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
               "t_start": t_start, "t_end": time.time(),
               "elapsed_s": round(time.time() - t_start, 3),
               "version_results": version_results,
               "cache_status": cache.status()})


def do_verify(spec):
    failures = []
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        pragmas = db_pragmas(store.conn)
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
    lookup_started = time.time()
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
    lookup_elapsed = round(time.time() - lookup_started, 3)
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
               "lookup_elapsed_s": lookup_elapsed,
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result,
               "pragmas": pragmas,
               "pattern_row_count": len(pattern_rows),
               "pattern_keys": sorted(r["pattern_key"] for r in pattern_rows),
               "description_counts": description_counts,
               "db_sizes": db_sizes(DB), "basis_sample": basis_sample})


def do_commit_probe(spec):
    """在 COMMIT **语句** 上打点：trace 回调先落 pre_commit，再决定是否挂住。

    hold_ms=0：落 pre_commit 后立刻返回 → COMMIT 立即执行，杀点由父进程延迟决定
               （边界采样：有时落在提交前、有时提交已落盘）。
    hold_ms>0：落 pre_commit 后在 trace 回调里挂住这么久 → 父进程一定在
               「下一条要执行的语句就是 COMMIT」这个点上杀到（可控定位）。
    """
    hold_ms = float(spec.get("hold_ms") or 0)
    filler = int(spec.get("filler") or 0)
    store = EventStore(DB)
    conn = store.conn
    rows_before = conn.execute(
        "SELECT COUNT(*) FROM description_versions").fetchone()[0]
    conn.execute("BEGIN IMMEDIATE")
    store.add_description("desc:cmt:v999", spec["event_id"], 999, "vlm",
                          spec["text"], "low",
                          payload={"model_full_text": spec["model_full_text"],
                                   "model_full_text_truncated": False},
                          commit=False)
    store.upsert_pattern(spec["key"], spec["text"],
                         confirmed_at=time.time(),
                         fact_signature=spec["fact_signature"],
                         camera_id=spec.get("camera"),
                         source_event_id=spec["event_id"], commit=False)
    for index in range(filler):
        store.add_description(
            "desc:cmt:filler:%d" % index, spec["event_id"], 1000 + index,
            "vlm", "边界采样的填充文本%04d" % index, "low",
            payload={"model_full_text": "占位全文" * 100}, commit=False)
    written = {"pid": os.getpid(), "rows_before_txn": rows_before,
               "rows_in_txn": conn.execute(
                   "SELECT COUNT(*) FROM description_versions").fetchone()[0],
               "in_transaction": bool(conn.in_transaction),
               "filler": filler}
    state = {"held": False, "trace": [], "hold_started": None}

    def trace(sql):
        text = str(sql or "").strip()
        head = text[:40].upper()
        state["trace"].append(head)
        if state["held"]:
            return
        if not text.upper().lstrip().startswith("COMMIT"):
            return
        state["held"] = True
        state["hold_started"] = time.time()
        write_out({"role": "commit_probe", "phase": "pre_commit",
                   "ok": True, "statement": text[:40],
                   "in_transaction": bool(conn.in_transaction),
                   "db_sizes": db_sizes(DB),
                   "rows_in_txn": written["rows_in_txn"],
                   "rows_before_txn": written["rows_before_txn"],
                   "filler": filler, "hold_ms": hold_ms})
        if hold_ms > 0:
            deadline = time.time() + hold_ms / 1000.0
            while time.time() < deadline:
                time.sleep(0.001)

    conn.set_trace_callback(trace)
    committed_at = time.time()
    conn.commit()
    committed_at = time.time()
    write_out({"role": "commit_probe", "phase": "committed", "ok": True,
               "in_transaction_after": bool(conn.in_transaction),
               "db_sizes": db_sizes(DB),
               "rows_in_txn": written["rows_in_txn"],
               "rows_before_txn": written["rows_before_txn"],
               "hold_ms": hold_ms, "filler": filler,
               "trace": state["trace"][:8],
               "committed_at": committed_at})
    while True:
        time.sleep(0.2)


def do_commit_verify(spec):
    key = spec["key"]
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        pragmas = db_pragmas(store.conn)
        versions = [dict(r)["version"] for r in store.conn.execute(
            "SELECT version FROM description_versions WHERE event_id=?"
            " ORDER BY version", (spec["event_id"],))]
        pattern_present = store.conn.execute(
            "SELECT 1 FROM pattern_cache WHERE pattern_key=?",
            (key,)).fetchone() is not None
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
    filler = int(spec.get("filler") or 0)
    filler_versions = [v for v in versions if v >= 1000]
    cache = p4.HabituationCache(max_entries=256, event_db=DB)
    entries_before = len(cache._entries)
    hit = cache.get(key)
    # 回查不到（条目 miss）→ 落库必须如实 stored_text_only，不得编造全文。
    stored_only = {}
    try:
        with EventStore(DB) as store:
            worker = bare_worker()
            worker._persist_description(
                store, spec["event_id"], {"stage": "onset", "evidence_refs": ()},
                "边界采样后回查不到条目时写下的复用文本。", [frame()], FACTS,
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
    write_out({"role": "commit_verify", "pid": os.getpid(), "ok": True,
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result,
               "pragmas": pragmas,
               "versions": versions,
               "committed_version_999_present": 999 in versions,
               "filler_count_present": len(filler_versions),
               "filler_expected": filler,
               "pattern_present": pattern_present,
               "pattern_row_count": pattern_count,
               "entries_before_get": entries_before,
               "lookup_hit": hit is not None,
               "hit_has_full_text": bool((hit or {}).get("model_full_text")),
               "stored_text_only": stored_only,
               "db_sizes": db_sizes(DB)})


def do_increment(spec):
    versions = int(spec.get("versions") or 0)
    events = int(spec.get("events") or 0)
    max_entries = int(spec.get("max_entries") or 256)
    created = []
    started = time.time()
    with EventStore(DB) as store:
        worker = bare_worker()
        main_event = ensure_event(store, "cam-incr-main", 1000.0)
        for index in range(versions):
            stored = "第 %03d 版描述：一个人在门前停留。" % (index + 1)
            full = stored + NL + "依据：这一版提到门口第 %03d 号物品。" % (index + 1)
            persisted = persist_and_read(store, worker, main_event, stored, full)
            created.append({"camera": "cam-incr-main", "key": None,
                            "text": persisted["text"],
                            "model_full_text": persisted["model_full_text"],
                            "event_id": main_event})
    write_elapsed = time.time() - started
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    put_order = []
    put_errors = []
    put_started = time.time()
    for index, item in enumerate(created):
        key = "p75-incr-v%03d" % index
        item["key"] = key
        try:
            cache.put(key, item["text"], confirmed=True,
                      extra={"fact_signature": fact_signature(None, list(FACTS)),
                             "camera_id": item["camera"],
                             "source_event_id": item["event_id"]})
        except Exception as error:  # noqa: BLE001
            put_errors.append({"key": key, "error_class": type(error).__name__,
                               "error": str(error)[:300]})
        put_order.append(key)
    extra_created = []
    for index in range(events):
        camera = "cam-incr%03d" % index
        with EventStore(DB) as store:
            worker = bare_worker()
            event_id = ensure_event(store, camera, 2000.0 + index)
            stored = "增量事件 %03d 的描述：有人在走廊经过。" % (index + 1)
            full = stored + NL + "依据：走廊第 %03d 号位置有人经过。" % (index + 1)
            persisted = persist_and_read(store, worker, event_id, stored, full)
            stored = persisted["text"]
            full = persisted["model_full_text"]
        key = "p75-incr-e%03d" % index
        try:
            cache.put(key, stored, confirmed=True,
                      extra={"fact_signature": fact_signature(None, list(FACTS)),
                             "camera_id": camera, "source_event_id": event_id})
        except Exception as error:  # noqa: BLE001
            put_errors.append({"key": key, "error_class": type(error).__name__,
                               "error": str(error)[:300]})
        put_order.append(key)
        extra_created.append({"camera": camera, "key": key, "text": stored,
                              "model_full_text": full, "event_id": event_id})
    put_elapsed = time.time() - put_started
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        description_count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        max_version = store.conn.execute(
            "SELECT MAX(version) FROM description_versions WHERE event_id=?",
            (main_event,)).fetchone()[0]
        pragmas = db_pragmas(store.conn)
        survivors = [row["pattern_key"] for row in store.conn.execute(
            "SELECT pattern_key FROM pattern_cache ORDER BY used_at DESC")]
    write_out({"role": "increment", "pid": os.getpid(), "ok": True,
               "versions": created, "extra_created": extra_created,
               "main_event_id": main_event, "max_entries": max_entries,
               "put_order": put_order, "survivors": survivors,
               "put_errors": put_errors,
               "integrity_check": integrity_result,
               "pattern_row_count": pattern_count,
               "description_count": description_count,
               "max_version_on_main_event": max_version,
               "pragmas": pragmas,
               "write_elapsed_s": round(write_elapsed, 3),
               "put_elapsed_s": round(put_elapsed, 3),
               "db_sizes_final": db_sizes(DB)})


def do_increment_verify(spec):
    items = spec.get("items") or []
    max_entries = int(spec.get("max_entries") or 256)
    cache = p4.HabituationCache(max_entries=max_entries, event_db=DB)
    entries_before = len(cache._entries)
    started = time.time()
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
    lookup_elapsed = time.time() - started
    with EventStore(DB) as store:
        integrity_result = integrity(store.conn)
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        description_count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        pragmas = db_pragmas(store.conn)
    write_out({"role": "increment_verify", "pid": os.getpid(), "ok": True,
               "entries_before_get": entries_before, "hits": hits,
               "lookup_elapsed_s": round(lookup_elapsed, 3),
               "integrity_check": integrity_result,
               "pragmas": pragmas,
               "pattern_row_count": pattern_count,
               "description_count": description_count,
               "db_sizes": db_sizes(DB), "cache_status": cache.status()})


def do_retention_setup(spec):
    camera = spec.get("camera") or "cam-retention"
    stored = "保留期场景的源描述：有人在门前停留。"
    full = stored + NL + "依据：门前有人翻找。"
    with EventStore(DB) as store:
        worker = bare_worker()
        event_id = ensure_event(store, camera, float(spec.get("observed_at") or 1000.0))
        persisted = persist_and_read(store, worker, event_id, stored, full)
        store.close_event(event_id, float(spec.get("observed_at") or 1000.0) + 30.0,
                          "quiesce_timeout")
        row = store.get_event(event_id)
        closed_state = row["state"] if row is not None else None
        # 清理之后还要再写一条描述，观察「命中但没有全文」时的落库口径；
        # 计划中被清理的源事件届时已删除（外键在），所以另建一个**保持开放**
        # 的事件承接这次写入——否则测到的是「写不存在的事件被外键拒绝」，
        # 而不是「全文回查退化成 stored_text_only」。
        write_event = ensure_event(store, camera + "-post",
                                   float(spec.get("observed_at") or 1000.0) + 100.0)
    # 必须用生产口径的键（与 _habituation_hit 内部算的键逐字一致），
    # 否则回查路径根本走不到这个条目，会把「键不匹配」误读成「全文丢了」。
    key = scene_key(camera)
    cache = p4.HabituationCache(max_entries=256, event_db=DB)
    cache.put(key, persisted["text"], confirmed=True,
              extra={"fact_signature": fact_signature(None, list(FACTS)),
                     "camera_id": camera, "source_event_id": event_id})
    write_out({"role": "retention_setup", "pid": os.getpid(), "ok": True,
               "event_id": event_id, "write_event_id": write_event,
               "key": key, "camera": camera,
               "text": persisted["text"],
               "model_full_text": persisted["model_full_text"],
               "event_state": closed_state,
               "persist_errors": cache.persist_errors})


def do_retention_verify(spec):
    key = spec["key"]
    # 写在哪：清理前就是源事件本身；清理后源事件已被删除，必须写在另一个
    # 仍存在的事件上（见 do_retention_setup 的 write_event_id）。
    write_event = spec.get("write_event_id") or spec["event_id"]
    cache = p4.HabituationCache(max_entries=256, event_db=DB)
    entries_before = len(cache._entries)
    hit = cache.get(key)
    written = {}
    try:
        with EventStore(DB) as store:
            worker = bare_worker()
            worker.habituation = cache
            cached = worker._habituation_hit({"camera_id": spec.get("camera"),
                                              "event_id": write_event},
                                             [frame()], FACTS)
            full = getattr(cached, "model_full_text", "") or ""
            worker._persist_description(
                store, write_event, {"stage": "onset", "evidence_refs": ()},
                str(cached) if cached is not None else "（未命中）",
                [frame()], FACTS, source="pattern",
                extra_payload={"habituation_hit": cached is not None},
                model_text=full, model_text_from_habituation=bool(full))
            row = [dict(r) for r in store.description_versions(
                write_event)][-1]
        payload = json.loads(row["payload"] or "{}")
        written = {"gap_guard_basis": payload.get("gap_guard_basis"),
                   "model_text_available": payload.get("model_text_available"),
                   "model_full_text_source": payload.get("model_full_text_source"),
                   "gap_blocked_terms": payload.get("gap_blocked_terms"),
                   "model_full_text_chars": payload.get("model_full_text_chars"),
                   # 用"键在不在"而不是 .get() 是否为 None：缺键与值为 None
                   # 在读库侧含义不同（缺键 = 这条路径没来源，不该冒充满文判定）。
                   "has_model_full_text": "model_full_text" in payload,
                   "has_model_full_text_source":
                       "model_full_text_source" in payload,
                   "written_text": row["text"],
                   "write_event_id": write_event}
    except Exception as error:  # noqa: BLE001
        written = {"error_class": type(error).__name__, "error": str(error)[:400],
                   "traceback": traceback.format_exc()[-800:]}
    with EventStore(DB) as store:
        pattern_present = store.conn.execute(
            "SELECT 1 FROM pattern_cache WHERE pattern_key=?",
            (key,)).fetchone() is not None
        description_count = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions WHERE event_id=?",
            (spec["event_id"],)).fetchone()[0]
        source_event_present = store.get_event(spec["event_id"]) is not None
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        pattern_count = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
    write_out({"role": ROLE, "pid": os.getpid(), "ok": True,
               "entries_before_get": entries_before,
               "hit": hit is not None,
               "hit_has_full_text": bool((hit or {}).get("model_full_text")),
               "hit_text_matches": (hit or {}).get("text") == spec.get("text"),
               "cache_status": cache.status(),
               "pattern_present": pattern_present,
               "pattern_row_count": pattern_count,
               "description_count_for_event": description_count,
               "source_event_present": source_event_present,
               "write_event_id": write_event,
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result,
               "written_payload": written})


def do_retention_purge(spec):
    """按 ui_api 清理端点与 run_maintenance 的口径：closed_events_before + delete_events。"""
    retention_days = float(spec.get("retention_days") or 30.0)
    with EventStore(DB) as store:
        before = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        pattern_before = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        cutoff = time.time() + 86400.0  # 视所有已闭合事件为过期（保留期口径不变）
        ids = store.closed_events_before(cutoff)
        result = store.delete_events(ids)
        after = store.conn.execute(
            "SELECT COUNT(*) FROM description_versions").fetchone()[0]
        pattern_after = store.conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        integrity_result = integrity(store.conn)
        foreign_key_result = len(store.conn.execute(
            "PRAGMA foreign_key_check").fetchall())
        orphan_pattern = store.conn.execute(
            "SELECT source_event_id FROM pattern_cache WHERE pattern_key=?",
            (spec["key"],)).fetchone()
    write_out({"role": "retention_purge", "pid": os.getpid(), "ok": True,
               "retention_days": retention_days,
               "candidate_events": ids,
               "deleted_events": result.get("events"),
               "descriptions_before": before, "descriptions_after": after,
               "pattern_rows_before": pattern_before,
               "pattern_rows_after": pattern_after,
               "pattern_source_event_id_after": (orphan_pattern[0]
                                                 if orphan_pattern else None),
               "integrity_check": integrity_result,
               "foreign_key_violations": foreign_key_result})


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
    if ROLE == "commit_probe":
        do_commit_probe(spec)
        return 0
    if ROLE == "commit_verify":
        do_commit_verify(spec)
        return 0
    if ROLE == "increment":
        do_increment(spec)
        return 0
    if ROLE == "increment_verify":
        do_increment_verify(spec)
        return 0
    if ROLE == "retention_setup":
        do_retention_setup(spec)
        return 0
    if ROLE == "retention_verify":
        do_retention_verify(spec)
        return 0
    if ROLE == "retention_purge":
        do_retention_purge(spec)
        return 0
    if ROLE == "retention_after":
        do_retention_verify(spec)
        return 0
    write_out({"role": ROLE, "ok": False, "error": "unknown_role"})
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


def _child_script(tmp_path):
    script = tmp_path / "p75_child.py"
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
    """读结果文件；未写完/正被 os.replace 换名时返回 None，不把瞬时占用当失败。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _wait_result(path, proc, timeout_s=300.0):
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


def _wait_phase(path, phase, proc, timeout_s=180.0):
    """等子进程把指定 phase 写进结果文件（后一个 phase 会覆盖前一个）。"""
    deadline = time.time() + timeout_s
    seen = None
    while time.time() < deadline:
        data = _read_json_quiet(path) if path.is_file() else None
        if isinstance(data, dict):
            seen = data
            if data.get("phase") == phase:
                return data
        if proc.poll() is not None and data is None:
            return seen
        time.sleep(0.005)
    return seen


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
# 场景 1：12 写手并发（第 74 轮是 4 写手 / 16 条）
# =====================================================================

def scenario_concurrent(tmp_path, writers=12, entries_per_writer=3,
                        shared_versions=2, name="concurrent12"):
    """N 个独立解释器同时写 pattern_cache / description_versions，第 N+1 个回查。

    每个条目都配一个**独立相机 + 独立事件 + 独立描述版本**，这样
    pattern_cache 里的 text 能在同事件的描述版本里找到"同事件同文本"的那一版，
    回查全文才可能成立；条目之间的键由生产 pattern_key 算出，互不相同。
    """
    script = _child_script(tmp_path)
    db = tmp_path / ("%s.db" % name)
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
    seed = _run(script, "seed", db, tmp_path, "%s-seed" % name,
                {"events": seed_events})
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
    from scam import p4_habituation as p4
    import numpy as _np

    frame = _np.full((360, 640, 3), 40, _np.uint8)
    for item in expected:
        item["key"] = p4.pattern_key(
            camera_id=item["camera"],
            baseline_hash=p4.scene_baseline_hash(frame),
            grid_signature=p4.motion_grid_signature([]),
            classes=("person",), model_ref="stub:p75")
        assert item["key"], item

    barrier = str(tmp_path / ("barrier-%s" % name))
    procs = []
    wall_started = time.time()
    for index in range(writers):
        items = [item for item in expected if item["writer"] == index]
        spec = {"tag": "w%d" % index, "max_entries": 256,
                "barrier": barrier, "shared_event_id": shared_event,
                "shared_versions": shared_versions,
                "entries": [{"key": item["key"],
                             "text": item["persisted_text"],
                             "event_id": item["event_id"],
                             "camera": item["camera"]} for item in items]}
        spec_path = _write_spec(tmp_path, "%s-w%d" % (name, index), spec)
        out_path = tmp_path / ("out-%s-w%d.json" % (name, index))
        if out_path.exists():
            out_path.unlink()
        procs.append({"index": index, "out_path": out_path,
                      "proc": _spawn(script, "writer", db, spec_path, out_path)})
    # 等所有写手都到栅栏前，再一起放行（真并发，不是顺序执行）。
    deadline = time.time() + 180.0
    while time.time() < deadline:
        ready = [p for p in tmp_path.iterdir()
                 if p.name.startswith(Path(barrier).name + ".ready-")]
        if len(ready) >= len(procs):
            break
        time.sleep(0.02)
    ready_count = len([p for p in tmp_path.iterdir()
                       if p.name.startswith(Path(barrier).name + ".ready-")])
    (tmp_path / (Path(barrier).name + ".go")).write_text("go", encoding="utf-8")
    writers_out = []
    for item in procs:
        result = _wait_result(item["out_path"], item["proc"])
        code, stdout, stderr = _collect(item["proc"])
        writers_out.append({"index": item["index"], "result": result,
                            "returncode": code, "stderr": stderr[-1500:]})
    wall_elapsed = round(time.time() - wall_started, 3)
    verify_expected = [{"key": item["key"], "text": item["persisted_text"],
                         "model_full_text": item["persisted_full_text"],
                         "event_id": item["event_id"],
                         "camera": item["camera"]} for item in expected]
    verify = _run(script, "verify", db, tmp_path, "%s-verify" % name,
                  {"expected": verify_expected, "max_entries": 256,
                   "basis_sample_key": expected[0]["key"]})
    conn = sqlite3.connect(str(db), timeout=10.0)
    try:
        integrity_direct = conn.execute(
            "PRAGMA integrity_check").fetchone()[0]
        pattern_count_direct = conn.execute(
            "SELECT COUNT(*) FROM pattern_cache").fetchone()[0]
        busy_timeout_direct = conn.execute(
            "PRAGMA busy_timeout").fetchone()[0]
    finally:
        conn.close()
    return {"db": db, "seed": seed["result"], "writers": writers_out,
            "verify": verify["result"],
            "verify_returncode": verify["returncode"],
            "verify_stderr": verify["stderr"][-1500:],
            "expected": expected,
            "ready_writers_at_barrier": ready_count,
            "writers": writers_out,
            "wall_elapsed_s": wall_elapsed,
            "integrity_check_direct": integrity_direct,
            "pattern_count_direct": pattern_count_direct,
            "busy_timeout_direct": busy_timeout_direct,
            "distinct_writer_pids": [w["result"]["pid"] if w["result"] else None
                                     for w in writers_out],
            "parent_pid": os.getpid()}


BUSY_MARKERS = ("database is locked", "database table is locked",
                "database is busy", "SQLITE_BUSY", "SQLITE_LOCKED")


def _is_busy(text):
    lowered = str(text or "").lower()
    return any(marker.lower() in lowered for marker in BUSY_MARKERS)


def test_concurrency_12_writers_no_busy_no_loss_integrity(tmp_path):
    """real_process_concurrency：12 个独立解释器同时写，第 13 个进程回查。

    - BUSY/lock 错误数：逐个写手记录异常类与消息，并核对 cache.persist_errors；
    - 丢失数：pattern_cache 行数必须等于发起 put 的条目数（36）；
    - 共享事件版本追加单独统计（撞车去重是已登记事实，不计入 pattern 丢失）；
    - 库完整性：PRAGMA integrity_check == ok，foreign_key_check 无违规；
    - 耗时：墙钟（含栅栏等待与进程启动）与写手自身写窗口分别记录。
    """
    writers, entries, shared = 12, 3, 2
    run = scenario_concurrent(tmp_path, writers=writers,
                              entries_per_writer=entries,
                              shared_versions=shared)
    out = run["writers"]
    pids = [w["result"]["pid"] for w in out if w["result"]]
    assert len(set(pids)) == len(pids) == writers, pids
    assert run["parent_pid"] not in pids
    assert run["ready_writers_at_barrier"] == writers, run["ready_writers_at_barrier"]
    busy = []
    for writer in out:
        assert writer["returncode"] == 0, (writer["index"], writer["returncode"],
                                           writer["stderr"])
        result = writer["result"]
        assert result["ok"] is True, result
        assert result["persist_errors"] == 0, result
        for error in result["errors"]:
            busy.append({"writer": writer["index"], **error})
        assert result["errors"] == [], result["errors"]
    assert [item for item in busy if _is_busy(item.get("error"))] == []
    assert busy == []
    verify = run["verify"]
    assert run["verify_returncode"] == 0, (run["verify_returncode"],
                                           run["verify_stderr"])
    assert verify["ok"] is True, verify["failures"]
    expected_keys = sorted(item["key"] for item in run["expected"])
    expected_total = writers * entries
    assert len(expected_keys) == expected_total
    assert verify["pattern_keys"] == expected_keys, (
        "pattern_cache 条目与发起写入不一致（丢/多）",
        len(verify["pattern_keys"]), len(expected_keys))
    assert verify["pattern_row_count"] == expected_total
    assert run["pattern_count_direct"] == expected_total
    assert verify["entries_before_get"] == 0
    for hit in verify["hits"]:
        assert hit["hit"] is True, hit
        assert hit["from_store"] is True, hit
        assert hit["text_matches"] is True, hit
        assert hit["full_text_matches"] is True, hit
        assert hit["full_text_source"] == "description_payload", hit
        assert hit["full_text_event_id"] == hit["expected_event_id"], hit
    assert verify["cache_status"]["full_text_recovered"] == expected_total
    assert verify["cache_status"]["full_text_recovery_missed"] == 0
    assert verify["cache_status"]["full_text_recovery_truncated"] == 0
    assert verify["integrity_check"] == "ok", verify["integrity_check"]
    assert run["integrity_check_direct"] == "ok"
    assert verify["foreign_key_violations"] == 0
    sample = verify["basis_sample"]
    assert sample.get("hit") is True, sample
    assert sample["payload_gap_guard_basis"] == "model_full_text", sample
    assert sample["payload_model_full_text_source"] == "habituation_entry", sample
    # 共享事件：并发追加会有撞车去重（已登记事实），这里只登记不判死。
    shared_rows = [row for writer in out
                   for row in (writer["result"].get("version_results") or [])]
    assert len(shared_rows) == writers * shared
    persisted = [row for row in shared_rows if row.get("persisted")]
    deduped = [row for row in shared_rows if not row.get("persisted")]
    assert persisted, shared_rows
    assert len(persisted) + len(deduped) == len(shared_rows)
    payload = {
        "writers": writers, "entries_per_writer": entries,
        "shared_versions_per_writer": shared,
        "expected_pattern_entries": expected_total,
        "distinct_writer_pids": sorted(set(pids)),
        "parent_pid": run["parent_pid"],
        "writer_returncodes": [w["returncode"] for w in out],
        "busy_or_lock_errors": busy,
        "busy_count": len(busy),
        "pattern_row_count_verify": verify["pattern_row_count"],
        "pattern_row_count_direct_sqlite": run["pattern_count_direct"],
        "lost_pattern_entries": expected_total - verify["pattern_row_count"],
        "hit_text_matched": sum(1 for h in verify["hits"] if h["text_matches"]),
        "hit_full_text_matched": sum(1 for h in verify["hits"]
                                     if h["full_text_matches"]),
        "full_text_recovered": verify["cache_status"]["full_text_recovered"],
        "integrity_check_verify": verify["integrity_check"],
        "integrity_check_direct": run["integrity_check_direct"],
        "foreign_key_violations": verify["foreign_key_violations"],
        "shared_version_attempts": len(shared_rows),
        "shared_version_persisted": len(persisted),
        "shared_version_deduped": len(deduped),
        "shared_version_deduped_detail": [
            {"writer": row.get("tag"), "index": row.get("index"),
             "version": row.get("version")} for row in deduped],
        "writer_window_ms": [round(w["result"]["elapsed_s"] * 1000.0, 1)
                             for w in out if w["result"]],
        "verify_lookup_s": verify["lookup_elapsed_s"],
        "wall_elapsed_s": run["wall_elapsed_s"],
        "pragmas_from_writer_view": verify.get("pragmas"),
    }
    _evidence("p75-gap-concurrency", payload)
    # 单写者合同那句话必须真的写在测试文本里（常量跨行拼接，取首段核对）。
    assert SINGLE_WRITER_CONTRACT.split("：")[0] in Path(__file__).read_text(
        encoding="utf-8")


# =====================================================================
# 场景 2：更贴近 COMMIT 的被杀点（含边界采样与 WAL 状态）
# =====================================================================

def scenario_commit_kill(tmp_path, hold_ms, filler, tag, kill_delay_ms=0.0):
    """子进程在 COMMIT 语句上打点；父进程在打点后 kill_delay_ms 硬杀。

    hold_ms > 0：父进程一定在「下一条要执行的语句就是 COMMIT」时杀到（可控定位）。
    hold_ms = 0：trace 回调立刻返回，COMMIT 立即执行；kill_delay_ms 决定杀点落在
                 提交前 / 提交中 / 提交后——这是跨提交边界的采样，不是精确注入。
    """
    script = _child_script(tmp_path)
    db = tmp_path / ("commit-%s.db" % tag)
    seed = _run(script, "seed", db, tmp_path, "seed-%s" % tag,
                {"events": [{"camera": "cam-cmt", "observed_at": 5000.0,
                             "stored_text": "提交边界场景的源描述：有人在门前。",
                             "model_full_text":
                                 "描述：提交边界场景的源描述：有人在门前。"
                                 + NL + "依据：门前有人翻找。"}]})
    assert seed["returncode"] == 0 and seed["result"]["ok"], seed
    event_id = seed["result"]["events"][0]["event_id"]
    key = "p75-commit-key-%s" % tag
    spec = {"event_id": event_id, "key": key,
            "text": "提交边界场景正在写的缓存文本。",
            "model_full_text": "描述：提交边界场景正在写的缓存文本。"
                               + NL + "依据：正在翻找。",
            "fact_signature": "sig-p75-commit", "camera": "cam-cmt",
            "filler": filler, "hold_ms": hold_ms}
    spec_path = _write_spec(tmp_path, "cmt-%s" % tag, spec)
    out_path = tmp_path / ("out-cmt-%s.json" % tag)
    if out_path.exists():
        out_path.unlink()
    proc = _spawn(script, "commit_probe", db, spec_path, out_path)
    phase = _wait_phase(out_path, "pre_commit", proc)
    assert isinstance(phase, dict) and phase.get("phase") == "pre_commit", (
        "commit_probe 没有在 COMMIT 语句上打点：rc=%r file=%r stderr=%r"
        % (proc.poll(), phase, _collect(proc)[2][-2000:]))
    assert phase["in_transaction"] is True, phase
    # 打点之后再杀（hold_ms>0 时子进程正挂在 trace 回调里，COMMIT 尚未执行）。
    if kill_delay_ms > 0:
        time.sleep(kill_delay_ms / 1000.0)
    alive_before_kill = proc.poll() is None
    proc.kill()
    kill_rc = proc.wait(timeout=60)
    wal_at_kill = phase.get("db_sizes")
    verify = _run(script, "commit_verify", db, tmp_path, "cmt-verify-%s" % tag,
                  {"event_id": event_id, "key": key, "filler": filler})
    assert verify["returncode"] == 0, (verify["returncode"],
                                       verify["stderr"][-2000:])
    return {"db": db, "event_id": event_id, "key": key,
            "pre_commit": phase, "hold_ms": hold_ms,
            "kill_delay_ms": kill_delay_ms,
            "kill_pid": proc.pid, "kill_returncode": kill_rc,
            "alive_before_kill": alive_before_kill,
            "wal_at_kill": wal_at_kill,
            "verify": verify["result"], "seed": seed["result"],
            "trace": phase.get("statement")}


def test_kill_at_commit_statement_boundary_and_wal_state(tmp_path):
    """real_process_commit_boundary_kill：在 COMMIT **语句** 上打点后被杀。

    与第 74 轮的区别：上一轮的杀点定位是「写完、提交前」，本轮用
    sqlite3 set_trace_callback 在 COMMIT 语句本身前后打点，能报出
    「下一条要执行的语句就是 COMMIT」这个事实（phase=pre_commit 落盘时
    in_transaction=True，且 trace 到的是 COMMIT）。

    两段：
      A) 可控定位：trace 回调里挂住 300 ms，父进程一定在 COMMIT 执行前杀到；
      B) 边界采样：hold_ms=0，按 0/1/2/3/5/8 ms 六个延迟各杀一次，逐个记录
         「最终是提交了还是回滚了」、WAL 三件尺寸、integrity_check。
    """
    # A) 可控定位：一定在 COMMIT 执行前被杀 → 必须整体回滚
    run_a = scenario_commit_kill(tmp_path, hold_ms=300, filler=400, tag="a")
    pre, verify_a = run_a["pre_commit"], run_a["verify"]
    assert pre["statement"].upper().startswith("COMMIT"), pre
    assert pre["in_transaction"] is True, pre
    assert run_a["alive_before_kill"] is True, run_a
    assert run_a["kill_returncode"] != 0, "子进程正常退出：不是被杀"
    assert verify_a["integrity_check"] == "ok", verify_a["integrity_check"]
    assert verify_a["foreign_key_violations"] == 0
    assert verify_a["committed_version_999_present"] is False, verify_a["versions"]
    assert verify_a["filler_count_present"] == 0, verify_a["filler_count_present"]
    assert verify_a["pattern_present"] is False, verify_a
    assert verify_a["lookup_hit"] is False, verify_a
    stored = verify_a["stored_text_only"]
    assert stored["gap_guard_basis"] == "stored_text_only", stored
    assert stored["model_text_available"] is False, stored
    assert stored["has_model_full_text"] is False, stored
    assert stored["has_model_full_text_source"] is False, stored

    # B) 边界采样：跨提交边界各杀一次
    samples = []
    for delay in (0.0, 1.0, 2.0, 3.0, 5.0, 8.0):
        tag = "b%02d" % int(delay)
        one = scenario_commit_kill(tmp_path, hold_ms=0, filler=400, tag=tag,
                                   kill_delay_ms=delay)
        v = one["verify"]
        samples.append({
            "kill_delay_ms": delay,
            "kill_returncode": one["kill_returncode"],
            "pre_commit_phase_seen": one["pre_commit"].get("phase"),
            "in_transaction_at_probe": one["pre_commit"].get("in_transaction"),
            "wal_at_probe": one["wal_at_kill"],
            "outcome": ("committed" if v["committed_version_999_present"]
                        else "rolled_back"),
            "filler_rows_present": v["filler_count_present"],
            "filler_expected": v["filler_expected"],
            "pattern_present": v["pattern_present"],
            "integrity_check": v["integrity_check"],
            "foreign_key_violations": v["foreign_key_violations"],
            "wal_after_verify": v["db_sizes"],
            "lookup_hit": v["lookup_hit"],
            "lookup_hit_has_full_text": v["hit_has_full_text"],
            "written_payload_basis": v["stored_text_only"].get("gap_guard_basis"),
        })
        assert v["integrity_check"] == "ok", (delay, v["integrity_check"])
        assert v["foreign_key_violations"] == 0, (delay, v)
        # 无论落在边界哪一侧，都不允许半写：要么 0 条填充，要么全量 400 条。
        assert v["filler_count_present"] in (0, v["filler_expected"]), (
            "边界采样出现半写：", delay, v["filler_count_present"],
            v["filler_expected"])
    outcomes = [sample["outcome"] for sample in samples]
    payload = {
        "controlled_pre_commit": {
            "statement_at_kill": pre["statement"],
            "in_transaction_at_kill": pre["in_transaction"],
            "rows_in_txn_at_kill": pre["rows_in_txn"],
            "rows_before_txn": pre["rows_before_txn"],
            "wal_at_kill": run_a["wal_at_kill"],
            "kill_returncode": run_a["kill_returncode"],
            "committed_version_999_present": verify_a[
                "committed_version_999_present"],
            "filler_rows_present": verify_a["filler_count_present"],
            "pattern_present": verify_a["pattern_present"],
            "integrity_check": verify_a["integrity_check"],
            "foreign_key_violations": verify_a["foreign_key_violations"],
            "wal_after_verify": verify_a["db_sizes"],
            "stored_text_only_after_miss": stored,
        },
        "boundary_samples": samples,
        "boundary_outcome_counts": {
            "committed": outcomes.count("committed"),
            "rolled_back": outcomes.count("rolled_back"),
        },
        "filler_rows_per_sample": 400,
        "synchronous_pragma_seen": verify_a.get("pragmas", {}).get("synchronous"),
        "journal_mode_seen": verify_a.get("pragmas", {}).get("journal_mode"),
        "integrity_all_ok": all(s["integrity_check"] == "ok"
                                for s in samples),
    }
    _evidence("p75-gap-commit-kill", payload)
    assert BOUNDARY_SAMPLING.split("，")[0] in Path(__file__).read_text(
        encoding="utf-8")
    assert outcomes, samples


# =====================================================================
# 场景 3：更长增量（120 版 + 40 事件 = 160 次 put），两组 max_entries
# =====================================================================

def scenario_increment(tmp_path, versions, events, max_entries, tag):
    script = _child_script(tmp_path)
    db = tmp_path / ("increment-%s.db" % tag)
    out = _run(script, "increment", db, tmp_path, "incr-%s" % tag,
               {"versions": versions, "events": events,
                "max_entries": max_entries})
    assert out["returncode"] == 0 and out["result"]["ok"], out
    created = out["result"]["versions"] + out["result"]["extra_created"]
    by_key = {item["key"]: item for item in created}
    verify = _run(script, "increment_verify", db, tmp_path,
                  "incrverify-%s" % tag,
                  {"items": [{"key": item["key"], "text": item["text"],
                              "model_full_text": item["model_full_text"]}
                             for item in created],
                   "max_entries": max_entries})
    assert verify["returncode"] == 0, (verify["returncode"],
                                       verify["stderr"][-2000:])
    return {"db": db, "written": out["result"], "verify": verify["result"],
            "versions": versions, "events": events,
            "max_entries": max_entries, "by_key": by_key,
            "created_count": len(created)}


def _increment_measure(run):
    written, verify = run["written"], run["verify"]
    total_puts = run["versions"] + run["events"]
    survivors = set(written["survivors"])
    hits = {hit["key"]: hit for hit in verify["hits"]}
    survivor_keys = [key for key in written["put_order"] if key in survivors]
    evicted_keys = [key for key in written["put_order"] if key not in survivors]
    return {
        "versions_written": run["versions"],
        "events_written": run["events"],
        "total_pattern_puts": total_puts,
        "max_entries": run["max_entries"],
        "pattern_row_count_after": written["pattern_row_count"],
        "verify_pattern_row_count": verify["pattern_row_count"],
        "description_count_after": written["description_count"],
        "verify_description_count": verify["description_count"],
        "max_version_on_main_event": written["max_version_on_main_event"],
        "survivors": len(survivors),
        "evicted": len(evicted_keys),
        "survivor_hits_matched": sum(
            1 for key in survivor_keys
            if hits[key]["hit"] and hits[key]["text_matches"]
            and hits[key]["full_text_matches"]),
        "evicted_hits_missed": sum(1 for key in evicted_keys
                                   if not hits[key]["hit"]),
        "survivor_hit_rate": (round(len(survivor_keys) and
                                    sum(1 for key in survivor_keys
                                        if hits[key]["hit"])
                                    / float(len(survivor_keys)), 6)
                              if survivor_keys else None),
        "integrity_check": written["integrity_check"],
        "verify_integrity_check": verify["integrity_check"],
        "page_count": written["pragmas"].get("page_count"),
        "page_size": written["pragmas"].get("page_size"),
        "freelist_count": written["pragmas"].get("freelist_count"),
        "db_main_bytes": written["db_sizes_final"]["main"],
        "db_wal_bytes": written["db_sizes_final"]["-wal"],
        "bytes_per_description": (round(written["db_sizes_final"]["main"]
                                        / float(written["description_count"]), 1)
                                  if written["description_count"] else None),
        "write_elapsed_s": written["write_elapsed_s"],
        "put_elapsed_s": written["put_elapsed_s"],
        "verify_lookup_s": verify["lookup_elapsed_s"],
        "entries_before_get": verify["entries_before_get"],
        "put_errors": written["put_errors"],
        "cache_status": verify["cache_status"],
    }


def test_increment_160_writes_bounded_cache_and_linear_history(tmp_path):
    """real_process_increment：160 次 put（120 版 + 40 事件），两组 max_entries。

    A 组 max_entries=24：pattern_cache 必须仍被界在 24（不随 160 次 put 增长），
    description_versions 线性追加 160 条，存活 24 条全命中且全文逐字一致，
    其余 136 条如实 miss。
    B 组 max_entries=256：160 条全部存活（证明界是 max_entries 而不是别的东西），
    命中率 160/160，描述历史同样 160 条。

    规模只到 160 次写入，仍不能代表长期（见记录里的 sample_size_statement）。
    """
    versions, events = 120, 40
    total = versions + events
    a = scenario_increment(tmp_path, versions, events, 24, "a")
    measure_a = _increment_measure(a)
    assert measure_a["pattern_row_count_after"] == 24, measure_a
    assert measure_a["description_count_after"] == total, measure_a
    assert measure_a["verify_description_count"] == total, measure_a
    assert measure_a["max_version_on_main_event"] == versions, measure_a
    assert measure_a["survivors"] == 24, measure_a
    assert measure_a["evicted"] == total - 24, measure_a
    assert measure_a["survivor_hits_matched"] == 24, measure_a
    assert measure_a["evicted_hits_missed"] == total - 24, measure_a
    assert measure_a["integrity_check"] == "ok", measure_a
    assert measure_a["verify_integrity_check"] == "ok", measure_a
    assert a["verify"]["cache_status"]["full_text_recovered"] == 24, measure_a
    assert a["verify"]["cache_status"]["full_text_recovery_missed"] == 0, measure_a
    assert measure_a["put_errors"] == [], measure_a

    b = scenario_increment(tmp_path, versions, events, 256, "b")
    measure_b = _increment_measure(b)
    assert measure_b["pattern_row_count_after"] == total, measure_b
    assert measure_b["survivors"] == total, measure_b
    assert measure_b["evicted"] == 0, measure_b
    assert measure_b["survivor_hits_matched"] == total, measure_b
    assert measure_b["description_count_after"] == total, measure_b
    assert measure_b["integrity_check"] == "ok", measure_b
    assert measure_b["put_errors"] == [], measure_b

    payload = {
        "entries_per_run": total,
        "versions_per_run": versions,
        "events_per_run": events,
        "run_a_max_entries_24": measure_a,
        "run_b_max_entries_256": measure_b,
        "cache_cap_is_max_entries": {
            "a_rows_equals_cap": measure_a["pattern_row_count_after"] == 24,
            "b_rows_equals_total_below_cap":
                measure_b["pattern_row_count_after"] == total,
        },
        "description_history_growth": {
            "a_rows": measure_a["description_count_after"],
            "b_rows": measure_b["description_count_after"],
            "expected_rows": total,
            "linear": (measure_a["description_count_after"] == total
                       and measure_b["description_count_after"] == total),
        },
        "hit_rate": {
            "a_survivor_hit_rate": measure_a["survivor_hit_rate"],
            "a_evicted_miss": measure_a["evicted_hits_missed"],
            "b_hit_rate": measure_b["survivor_hit_rate"],
        },
    }
    _evidence("p75-gap-increment", payload)
    source = Path(__file__).read_text(encoding="utf-8")
    assert "不能代表长期" in source


# =====================================================================
# 场景 4：description_versions 保留期（读代码 + 实测清理后行为）
# =====================================================================

def test_description_versions_retention_cascade_degrades_full_text(tmp_path):
    """real_process_retention_cascade：读代码 + 实测事件保留期清理后的回查行为。

    读代码结论（本轮实测验证）：
      - description_versions **自己没有保留期/清理路径**：表是纯追加，
        唯一的删除在 EventStore.delete_events 里按 event_id 级联
        （DELETE FROM description_versions WHERE event_id IN ...）；
      - 驱动它的保留期是**事件保留期**：closed_events_before(cutoff) +
        delete_events（ui_api 清理端点、nvr_runtime.run_maintenance 同口径）；
      - pattern_cache **不在**级联删除列表里 → 事件被清掉后，习惯化条目还在、
        还能命中，但它指向的 source_event_id 已经没有描述版本可回查。

    实测：清理前命中带全文（model_full_text）；清理后新进程仍命中、
    但全文回查失败 → 写库如实 stored_text_only。
    """
    script = _child_script(tmp_path)
    db = tmp_path / "retention.db"
    cam = "cam-retention"
    setup = _run(script, "retention_setup", db, tmp_path, "ret-setup",
                 {"camera": cam, "observed_at": 1000.0})
    assert setup["returncode"] == 0 and setup["result"]["ok"], setup
    info = setup["result"]
    assert info["event_state"] == "closed", info
    assert info["model_full_text"], info

    assert info["write_event_id"], info
    before = _run(script, "retention_verify", db, tmp_path, "ret-before",
                  {"event_id": info["event_id"], "key": info["key"],
                   "camera": cam, "text": info["text"],
                   "write_event_id": info["write_event_id"]})
    assert before["returncode"] == 0, (before["returncode"], before["stderr"])
    before_out = before["result"]
    assert before_out["entries_before_get"] == 0, before_out
    assert before_out["hit"] is True, before_out
    assert before_out["hit_has_full_text"] is True, before_out
    assert before_out["hit_text_matches"] is True, before_out
    assert before_out["written_payload"]["gap_guard_basis"] == "model_full_text", \
        before_out

    purge = _run(script, "retention_purge", db, tmp_path, "ret-purge",
                 {"key": info["key"], "retention_days": 30})
    assert purge["returncode"] == 0, (purge["returncode"], purge["stderr"])
    purge_out = purge["result"]
    assert info["event_id"] in purge_out["candidate_events"], purge_out
    assert purge_out["deleted_events"] >= 1, purge_out
    assert purge_out["descriptions_after"] < purge_out["descriptions_before"], purge_out
    assert purge_out["pattern_rows_after"] == purge_out["pattern_rows_before"] == 1, \
        purge_out
    assert purge_out["pattern_source_event_id_after"] == info["event_id"], purge_out
    assert purge_out["integrity_check"] == "ok", purge_out
    assert purge_out["foreign_key_violations"] == 0, purge_out

    assert before_out["source_event_present"] is True, before_out
    after = _run(script, "retention_after", db, tmp_path, "ret-after",
                 {"event_id": info["event_id"], "key": info["key"],
                  "camera": cam, "text": info["text"],
                  "write_event_id": info["write_event_id"]})
    assert after["returncode"] == 0, (after["returncode"], after["stderr"])
    after_out = after["result"]
    assert after_out["entries_before_get"] == 0, after_out
    assert after_out["source_event_present"] is False, after_out
    assert after_out["hit"] is True, after_out          # 条目还在、仍是真命中
    assert after_out["hit_has_full_text"] is False, after_out
    assert after_out["description_count_for_event"] >= 0, after_out
    assert after_out["cache_status"]["full_text_recovery_missed"] >= 1, after_out
    assert after_out["written_payload"]["gap_guard_basis"] == "stored_text_only", \
        after_out
    assert after_out["written_payload"]["model_text_available"] is False, after_out
    assert after_out["written_payload"]["has_model_full_text_source"] is False, \
        after_out
    assert after_out["written_payload"]["has_model_full_text"] is False, after_out
    assert after_out["integrity_check"] == "ok", after_out

    payload = {
        "code_finding": {
            "own_retention_path": False,
            "only_delete_site": "EventStore.delete_events: DELETE FROM "
                                "description_versions WHERE event_id IN (...)",
            "driver": "closed_events_before(cutoff) + delete_events "
                      "（ui_api 清理端点 / nvr_runtime.run_maintenance）",
            "pattern_cache_in_cascade": False,
        },
        "before_purge": {
            "hit": before_out["hit"],
            "hit_has_full_text": before_out["hit_has_full_text"],
            "written_payload_basis": before_out["written_payload"][
                "gap_guard_basis"],
        },
        "purge": {
            "retention_days": purge_out["retention_days"],
            "candidate_events": purge_out["candidate_events"],
            "deleted_events": purge_out["deleted_events"],
            "descriptions_before": purge_out["descriptions_before"],
            "descriptions_after": purge_out["descriptions_after"],
            "pattern_rows_before": purge_out["pattern_rows_before"],
            "pattern_rows_after": purge_out["pattern_rows_after"],
            "pattern_source_event_id_after": purge_out[
                "pattern_source_event_id_after"],
            "integrity_check": purge_out["integrity_check"],
            "foreign_key_violations": purge_out["foreign_key_violations"],
        },
        "after_purge": {
            "hit": after_out["hit"],
            "hit_has_full_text": after_out["hit_has_full_text"],
            "full_text_recovery_missed": after_out["cache_status"][
                "full_text_recovery_missed"],
            "written_payload_basis": after_out["written_payload"][
                "gap_guard_basis"],
            "model_text_available": after_out["written_payload"][
                "model_text_available"],
            "has_model_full_text_source": after_out["written_payload"][
                "has_model_full_text_source"],
            "has_model_full_text": after_out["written_payload"][
                "has_model_full_text"],
            "written_text_has_gap_mark": GAP_MARK in after_out["written_payload"][
                "written_text"],
            "integrity_check": after_out["integrity_check"],
        },
    }
    _evidence("p75-gap-retention", payload)
    source = Path(__file__).read_text(encoding="utf-8")
    assert NO_RETENTION_OF_ITS_OWN.split("：")[0] in source
    assert RETENTION_DEGRADES_FULL_TEXT.split("，")[0] in source


# =====================================================================
# 5. L4 无同级全文不判定（本轮可再读的回归）
# =====================================================================

def _seed_event(db, at=1000.0, camera="cam1", run="run1"):
    from scam.event_projector import EventProjector
    from scam.event_store import EventStore
    from scam.observation import Observation

    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=at, frame_id="f1"))
        event_id = [d.event_id for d in decisions if d.action == "opened"][-1]
        store.conn.commit()
    return event_id


def _bare_worker(db):
    from scam import understanding_worker as uw

    worker = uw.UnderstandingWorker(str(db), None, model_ref="stub:p75")
    worker._last_model_output = None
    worker._last_model_output_event = None
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_gap_note = None
    return worker


def test_l4_without_same_level_text_never_judges_p75_replay(tmp_path):
    """real_write_isolated_db：L4 无同事件全文、无 L3 文本 → judged=False、
    gap_blocked_terms=[]、basis=no_model_text；绝不退回渲染文本。

    本轮按任务书要求**重跑一个可再读的用例**（不是只写「沿用上轮」）：
    既在本文件里独立跑一遍，也把第 73 轮的原始用例一起跑（见证据目录
    logs/p75-l4-replay.log）。两个用例都在 provider=None 下运行。
    """
    from scam.event_store import EventStore
    from scam.p3_pipeline import L4Result

    db = tmp_path / "l4_no_text.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _bare_worker(db)
        event = store.get_event(event_id)
        result = L4Result(
            text="（材料不全）描述：一个人在夜晚的房屋前忙碌。",
            summary="s", status="partial", version_id="v-p75")
        worker._publish_l4(store, event, event_id, result, None)
        row = [dict(r) for r in store.description_versions(event_id)][-1]
    payload = json.loads(row["payload"] or "{}")
    _evidence("p75-gap-l4-replay", {
        "case": "tests/test_p75_gap_guarantee.py::"
                "test_l4_without_same_level_text_never_judges_p75_replay",
        "provider": None,
        "gap_guard_basis": payload.get("gap_guard_basis"),
        "judged": payload.get("judged"),
        "gap_blocked_terms": payload.get("gap_blocked_terms"),
        "model_text_available": payload.get("model_text_available"),
        "stored_text": row["text"],
        "gap_mark_in_text": GAP_MARK in row["text"],
    })
    assert payload["gap_guard_basis"] == "no_model_text", payload
    assert payload["gap_guard_basis"] != "l4_rendered_text", payload
    assert payload["judged"] is False
    assert payload["gap_blocked_terms"] == []
    assert payload["model_text_available"] is False
    assert GAP_MARK not in row["text"]


# =====================================================================
# 6. 钉子与纪律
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
    _evidence("p75-gap-pin", {
        "event_id": PIN_EVENT,
        "db": "work/p69-cost-a.sqlite3",
        "sha256_before": before_a, "sha256_after": _sha256(SAMPLE_A),
        "sha256_b_after": _sha256(SAMPLE_B),
        "v1_gap_blocked_terms": payload.get("gap_blocked_terms"),
        "has_model_full_text": "model_full_text" in payload,
        "versions": [row["version"] for row in rows],
    })


def _baseline_product():
    """lead 建的开局基线：7 个产品文件的 sha256（本线一个都没动）。"""
    if not BASELINE.is_file():
        pytest.skip("p75 改前基线不在本机：%s" % (BASELINE,))
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def _baseline():
    """本轮受保护记录的开局快照。

    p75-baseline.json 只登记 7 个产品文件（lead 建的开局基线）；受保护记录
    p66–p74 的哈希在本线开工时另存到 backup/p75-protected-snapshot.json——
    因为 work/ 下还叠着别的条线的合法产出，用单一文件当基线会互相踩。
    """
    snapshot = EVIDENCE / "backup" / "p75-protected-snapshot.json"
    if not snapshot.is_file():
        pytest.skip("p75 受保护记录快照不在本机：%s" % (snapshot,))
    return json.loads(snapshot.read_text(encoding="utf-8"))


#: 受保护记录（只读；本轮不得改写）。p66–p74 全部，含 p71-cost-record.json
#: （6E8960D845856B11）与 p73/p74 全部。
PROTECTED_PREFIXES = tuple(
    ["work/p66-", "work/p67-", "work/p68-", "work/p69-",
     "work/p70-", "work/p71-", "work/p72-", "work/p73-", "work/p74-"])


def test_protected_records_unchanged_since_p75_baseline():
    """受保护记录 p66–p74 的 sha256 与本线开局快照一致（只读核对）。

    -shm/-wal 是 SQLite 侧车文件，任何连接打开库都会动它，不在这里当记录核对
    （快照里单独列了一份，供读的人对照）；这里只钉常规文件。
    """
    snapshot = _baseline()
    protected = snapshot["protected"]
    changed = []
    checked = 0
    for rel, meta in protected.items():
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
    assert checked >= 60, "受保护记录条目太少：%r" % (checked,)
    assert changed == [], "受保护记录被改写：%r" % (changed,)
    # 任务书点名的两件必须真的在快照与盘上（哈希前缀 6E8960D845856B11 等）。
    pinned = {"work/p71-cost-record.json":
              "6e8960d845856b11bc84e708356d8a1e8827e03143c070197e080143a9fcbafa",
              "work/p68-quality-verify.json":
              "7942b4aa96bedb8891ee357b234297ec36a3619025d4642e6885f4664f362864"}
    for rel, expected_sha in pinned.items():
        assert rel in protected, "快照里没有点名的受保护记录：%s" % rel
        assert protected[rel]["sha256"] == expected_sha, (rel,
                                                         protected[rel]["sha256"])
        assert _sha256(ROOT / rel) == expected_sha, rel
    assert "6E8960D845856B11" in Path(__file__).read_text(
        encoding="utf-8").upper()


def test_product_files_untouched_and_record_is_truthful():
    """本轮产品文件零改动；本记录里登记的 sha256 必须与盘上一致。

    为什么不在用例里钉死 p4 的绝对 sha：并行条线可能在同一工作区改
    nvr_runtime.py / understanding_worker.py / l1_material.py，用哈希钉
    别的线的合法改动会把合并跑变成假失败。这里钉四件本线能负责的事：
      1) 恢复逻辑仍是 p72/p73 已接受的实现（p4._recover_model_full_text）；
      2) scam/p4_habituation.py 与本轮**实测**哈希一致（记录里登记的那一份）；
      3) work/p75-gap-guarantee.json 里登记的哈希与盘上一致（记录不自称未核对）；
      4) 记录 schema 是 p75-gap-guarantee/1，且四个方向都有 closed/still_open 标记。
    """
    from scam import p4_habituation as p4

    assert hasattr(p4.HabituationCache, "_recover_model_full_text")
    assert p4.FULL_TEXT_SOURCE_DESCRIPTION == "description_payload"
    source = inspect.getsource(p4.HabituationCache._recover_model_full_text)
    assert "description_versions" in source
    assert "model_full_text" in source

    record_path = ROOT / "work" / "p75-gap-guarantee.json"
    if not record_path.is_file():
        pytest.skip("本线记录不在本机：%s" % (record_path,))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record.get("schema") == "p75-gap-guarantee/1", record.get("schema")
    created = {item["path"]: item for item in record["artifacts"]["created"]
               if isinstance(item, dict) and item.get("sha256")}
    test_rel = "tests/test_p75_gap_guarantee.py"
    if test_rel in created:
        assert created[test_rel]["sha256"] == _sha256(Path(__file__)), (
            "记录里登记的本文件 sha256 与盘上不一致：记录已过期")
    unchanged = {item["path"]: item for item in
                 record["artifacts"].get("product_unchanged") or []}
    p4_rel = "scam/p4_habituation.py"
    product_baseline = _baseline_product()
    assert p4_rel in product_baseline, sorted(product_baseline)
    assert _sha256(ROOT / p4_rel) == product_baseline[p4_rel]["sha256"], (
        "本线改了 scam/p4_habituation.py（本轮纪律禁止）")
    # 只对本线**可能碰**的文件（p4_habituation.py）下断言：其余基线文件由并行
    # 条线合法改动，用哈希钉别的线会造成假失败（第 74 轮已踩过）。
    # 这里只做事实登记，不改记录、不判失败。
    drifted = {rel: {"baseline": meta["sha256"], "current": _sha256(ROOT / rel)}
               for rel, meta in product_baseline.items()
               if rel != p4_rel and _sha256(ROOT / rel) != meta["sha256"]}
    if drifted:
        _evidence("p75-gap-product-drift", {
            "note": ("下列文件与 lead 建的 p75 改前基线不同，本线**未写**它们；"
                     "由并行条线在同一工作区改动所致，仅登记事实。"),
            "drifted": drifted,
            "p4_unchanged": _sha256(ROOT / p4_rel) == product_baseline[p4_rel]["sha256"],
        })
    # 四个方向都必须带 closed/still_open 标记，不许含糊。
    for key in ("concurrency_large", "commit_boundary_kill",
                "long_increment", "description_versions_retention"):
        section = record.get(key)
        assert isinstance(section, dict), (key, type(section))
        assert ("still_open" in section) != (section.get("closed") is True), (
            "方向 %s 必须明确 closed 或 still_open" % key, section.get("closed"),
            section.get("still_open"))
        assert section.get("not_a_claim"), key
        assert section.get("evidence_class"), key
    # 不许把本轮证据写成系统保证已收口。
    text = record_path.read_text(encoding="utf-8")
    assert "不宣布" in text
    assert "系统保证已全部收口" not in text
    assert "系统保证已全部收口" not in text
