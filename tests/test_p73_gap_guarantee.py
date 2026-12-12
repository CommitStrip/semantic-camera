# -*- coding: utf-8 -*-
"""第 73 轮验收（条线 A）：**真实进程边界**下的习惯化恢复——kill 再起仍拿同级全文。

第 72 轮已接受（本轮不推翻）：丢弃实例模拟重启时，能用
pattern_cache.source_event_id 回查 description_versions 里同事件同文本那一版的
payload.model_full_text，判定 gap_guard_basis=model_full_text。实现在
scam/p4_habituation.py 的 _recover_model_full_text（本轮**未改**该文件）。

本轮要做的下一层是**真实进程边界**，不是丢弃实例：
    writer 子进程：真实 EventStore 建 run/event，写一条带 payload.model_full_text
                   的描述，再 HabituationCache(event_db=...) put 一条 confirmed
                   条目（extra 带 fact_signature / camera_id / source_event_id），
                   落盘后**挂住不退出**；
    父进程（本测试）：确认 writer 已落盘后用 kill() 硬杀（这是硬终止，
                   不是 finally/atexit 的正常收尾）；
    reader 子进程：全新解释器打开同一个 db，断言 _entries 为空 → get() 回查到
                   条目 → 走生产 _habituation_hit + _persist_description →
                   断言落库 gap_guard_basis=model_full_text、
                   model_full_text_source=habituation_entry、
                   gap_blocked_terms 来自全文而非落库文本。

子进程脚本在用例运行时写进 tmp_path（不是产品代码，也不落证据目录），两个子
进程之间唯一的通道就是磁盘上的 sqlite 文件——不共享任何内存对象。

覆盖与证据等级（逐条标注）：
  1) real_process_restart：kill 再起后仍拿同级全文（含"落库文本没有词表词、
     拦到的词只可能来自全文"的钉子）。
  2) real_process_restart：反向对照 1——源描述没有 model_full_text → 新进程回查
     后必须 stored_text_only，payload 不带 model_full_text_source。
  3) real_process_restart：反向对照 2——source_event_id 指向不存在事件 →
     同样 stored_text_only、不带来源键。
  4) real_write_isolated_db：L4 无同级全文仍不判定（judged=False、
     gap_blocked_terms=[]、basis=no_model_text）。
  5) real_db_sample（只读）：p69 成本库事件 43fd512f627b65aa41f07869320be6f1
     仍是真实拦截钉（v1 gap_blocked_terms=["忙碌"]），读前读后 sha256 不变；
     旧描述未被回填 model_full_text。
  6) real_db_sample（只读）：/3 终盘逐版本 gap_blocked_terms==[] 的钉子仍在
     （不倒填、不声称有样本）。
  7) 纪律：本轮产品文件零改动（scam/p4_habituation.py 与 p73 改前基线 sha 一致）；
     受保护记录 p66–p72 与基线哈希一致（只读核对，不写）。

证据边界：本文件全部用例的 provider 都是 None（没有任何模型调用）；桩/无 provider
只证机制，不证模型质量、真实命中率或端到端延迟。本模块不写任何受保护文件：
样例库只读，隔离库在 tmp_path。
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

#: p73 改前基线（证据目录由 lead 建；不存在时相关纪律用例 skip，不假装核对过）。
EVIDENCE = Path("/tmp/scam-dsh"
                "/p73-20261129-evidence")
BASELINE = EVIDENCE / "p73-pre-change-hashes.json"

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"

#: /3 终盘隔离库与记录（只读；沿用第 68/72 轮同一钉子）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz"
                   r"/real.db")
TERMINAL_RECORD = ROOT / "work" / "p68-quality-record.json"

#: p69 成本库真实拦截钉（只读）。
SAMPLE_A = ROOT / "work" / "p69-cost-a.sqlite3"
SAMPLE_B = ROOT / "work" / "p69-cost-b.sqlite3"
PIN_EVENT = "43fd512f627b65aa41f07869320be6f1"
SHA_A = "da8f39f82eaa2c2e718cb60d39a6ab7cc6f2c90a2e395959e424124faaebe461"
SHA_B = "d6e2410636ba7f44db65a0a3af4356d85c12bc7eaae25f0e8a870eacdf9da14d"

#: 结论必须真的写在测试文本里，不是只存在变量名里。
NOT_SAME_LEVEL = "该类条目不是同级判定，系统保证对它未收口"


# =====================================================================
# 子进程脚本（运行期写到 tmp_path；不进产品代码）
# =====================================================================

CHILD_SOURCE = r'''# -*- coding: utf-8 -*-
"""p73 条线 A 的一次性子进程：role=write 落盘后挂住等被杀；role=read 全新进程回查。"""
import json
import os
import sys
import time

ROOT, ROLE, DB, MODE = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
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

CAMERA = "cam1"
RUN = "run-p73-restart"
MODEL_REF = "stub:p73"
FACTS = ("person×1",)
STORED_TEXT = "一个人在夜晚的房屋前。"
MODEL_FULL_TEXT = "描述：一个人在夜晚的房屋前。\n依据：这个人正在翻找门口的物品。"
NO_FULL_TEXT = "一个人在夜晚的房屋前忙碌。"
MISSING_EVENT_ID = "evt:p73-does-not-exist"
GAP_MARK = "因覆盖缺口无法确认"
HERE = os.path.dirname(os.path.abspath(__file__))
RESULT = os.path.join(HERE, "child-result-%s.json" % ROLE)


def frame():
    return np.full((360, 640, 3), 40, np.uint8)


def gap_note():
    ledger = SelectionLedger()
    ledger.gaps.append({"kind": "detection_gated", "round": 0,
                        "at": 1000.0, "detail": {"count": 1}})
    note = uw._render_gaps_for_prompt(ledger)
    if not note:
        raise AssertionError("production _render_gaps_for_prompt returned empty")
    return note


def cache_key():
    classes = tuple(str(f).split("×")[0] for f in FACTS)
    return p4.pattern_key(camera_id=CAMERA,
                          baseline_hash=p4.scene_baseline_hash(frame()),
                          grid_signature=p4.motion_grid_signature([]),
                          classes=classes, model_ref=MODEL_REF)


def write_result(obj):
    tmp = RESULT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, ensure_ascii=False, indent=1)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, RESULT)


def do_write():
    with EventStore(DB) as store:
        store.begin_run(RUN, CAMERA, mode="live", time_kind="host_receive",
                        source_ref="p73-restart", started_at=999.0)
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=CAMERA, run_id=RUN, kind="motion", observed_at=1000.0,
            frame_id="f1"))
        opened = [d for d in decisions if d.action == "opened"]
        if not opened:
            raise AssertionError("event not opened: %r" % ([d.action for d in decisions],))
        event_id = opened[-1].event_id
    stored_text = NO_FULL_TEXT if MODE == "no_full" else STORED_TEXT
    model_text = "" if MODE == "no_full" else MODEL_FULL_TEXT
    worker = uw.UnderstandingWorker(DB, None, model_ref=MODEL_REF)
    with EventStore(DB) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            stored_text, [frame()], FACTS, source="vlm", model_text=model_text)
        rows = [dict(row) for row in store.description_versions(event_id)]
    source_row = rows[-1]
    payload = json.loads(source_row["payload"] or "{}")
    key = cache_key()
    cache = p4.HabituationCache(max_entries=8, event_db=DB)
    extra = {"fact_signature": fact_signature(None, list(FACTS)),
             "camera_id": CAMERA,
             "source_event_id": (MISSING_EVENT_ID if MODE == "missing_event"
                                 else event_id)}
    stored = cache.put(key, source_row["text"], confirmed=True, extra=extra)
    with EventStore(DB) as store:
        pattern = store.get_pattern(key, touch=False)
    pattern = dict(pattern) if pattern is not None else {}
    write_result({
        "role": "writer", "pid": os.getpid(), "mode": MODE, "ok": True,
        "event_id": event_id,
        "pattern_key": key,
        "cache_put": bool(stored),
        "cache_memory_entry_keys": sorted(cache._entries.get(key) or {}),
        "cache_memory_entry_has_full_text": bool(
            (cache._entries.get(key) or {}).get("model_full_text")),
        "source_text": source_row["text"],
        "source_version": source_row["version"],
        "source_payload_gap_guard_basis": payload.get("gap_guard_basis"),
        "source_payload_has_model_full_text": "model_full_text" in payload,
        "source_payload_model_full_text": payload.get("model_full_text"),
        "source_payload_model_full_text_truncated":
            payload.get("model_full_text_truncated"),
        "source_payload_model_full_text_source":
            payload.get("model_full_text_source"),
        "pattern_source_event_id": pattern.get("source_event_id"),
        "pattern_camera_id": pattern.get("camera_id"),
    })
    # 落盘后**挂住**：父进程确认落盘之后要 kill 掉本进程，这样"重启"才是
    # 真的进程被杀，而不是正常退出后再启动。
    while True:
        time.sleep(1.0)


def do_read():
    failures = []

    def check(condition, name):
        if not condition:
            failures.append(name)

    with EventStore(DB) as store:
        row = store.conn.execute(
            "SELECT event_id, camera_id FROM events WHERE run_id=?",
            (RUN,)).fetchone()
        pattern_rows = [dict(r) for r in store.conn.execute(
            "SELECT pattern_key, source_event_id, camera_id FROM pattern_cache")]
    if row is None:
        write_result({"role": "reader", "pid": os.getpid(), "ok": False,
                      "error": "event_not_found_in_db"})
        return 3
    event_id = row["event_id"]
    key = cache_key()

    # 1) 全新进程：内存必须为空（不是吃上一个进程的残留）。
    cache = p4.HabituationCache(max_entries=8, event_db=DB)
    entries_before = len(cache._entries)
    check(entries_before == 0, "entries_before_get_is_empty")

    # 2) 落盘回查。
    hit = cache.get(key)
    if hit is None:
        write_result({"role": "reader", "pid": os.getpid(), "ok": False,
                      "error": "store_lookup_missed", "event_id": event_id})
        return 4
    pattern_source_event_id = None
    for prow in pattern_rows:
        if prow.get("pattern_key") == key:
            pattern_source_event_id = prow.get("source_event_id")

    # 3) 生产命中路径 + 生产落库。
    worker = uw.UnderstandingWorker(DB, None, model_ref=MODEL_REF)
    worker._last_gap_note = gap_note()
    worker.habituation = cache
    cached = worker._habituation_hit({"camera_id": CAMERA,
                                      "event_id": event_id},
                                     [frame()], FACTS)
    if cached is None:
        write_result({"role": "reader", "pid": os.getpid(), "ok": False,
                      "error": "habituation_hit_returned_none",
                      "event_id": event_id})
        return 5
    cached_text = str(cached)
    cached_full = getattr(cached, "model_full_text", "") or ""
    with EventStore(DB) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            cached_text, [frame()], FACTS, source="pattern",
            extra_payload={"habituation_hit": True},
            model_text=cached_full,
            model_text_from_habituation=bool(cached_full))
        versions = [dict(r) for r in store.description_versions(event_id)]
    last = versions[-1]
    payload = json.loads(last["payload"] or "{}")

    result = {
        "role": "reader", "pid": os.getpid(), "mode": MODE, "ok": False,
        "event_id": event_id,
        "pattern_key": key,
        "entries_before_get": entries_before,
        "hit_from_store": bool(hit.get("from_store")),
        "hit_text": hit.get("text"),
        "hit_keys": sorted(hit),
        "hit_has_model_full_text": bool(hit.get("model_full_text")),
        "hit_model_full_text": hit.get("model_full_text"),
        "hit_model_full_text_source": hit.get("model_full_text_source"),
        "hit_model_full_text_event_id": hit.get("model_full_text_event_id"),
        "hit_model_full_text_truncated": hit.get("model_full_text_truncated"),
        "pattern_source_event_id": pattern_source_event_id,
        "cache_status_after_get": cache.status(),
        "hit_text_type": type(cached).__name__,
        "hit_carries_full_text": bool(cached_full),
        "reused_text": cached_text,
        "reused_text_wordlist_terms": uw._definite_conclusions(
            uw._strip_uncertainty_field(cached_text)),
        "reused_text_has_gap_mark": GAP_MARK in cached_text,
        "cached_full_text_chars": len(cached_full),
        "written_version": last["version"],
        "written_text": last["text"],
        "written_text_has_gap_mark": GAP_MARK in last["text"],
        "version_count": len(versions),
        # 原始 payload 的键集合：摘要字典里固定带 model_full_text/source 键（值
        # 可能是 None），只有键集合能证明"这两键压根没写"。
        "payload_keys": sorted(payload),
        "written_payload": {
            "gap_guard_basis": payload.get("gap_guard_basis"),
            "model_text_available": payload.get("model_text_available"),
            "model_text_chars": payload.get("model_text_chars"),
            "stored_text_chars": payload.get("stored_text_chars"),
            "model_full_text_source": payload.get("model_full_text_source"),
            "gap_blocked_terms": payload.get("gap_blocked_terms"),
            "has_model_full_text": "model_full_text" in payload,
            "model_full_text": payload.get("model_full_text"),
        },
    }

    check(result["hit_from_store"], "hit_from_store")
    if MODE == "full":
        check(result["hit_has_model_full_text"], "hit_has_model_full_text")
        check(result["hit_model_full_text"] == MODEL_FULL_TEXT,
              "hit_full_text_matches_source")
        check(result["hit_model_full_text_source"] == "description_payload",
              "hit_full_text_source_is_description_payload")
        check(result["hit_model_full_text_event_id"] == event_id,
              "hit_full_text_event_id_matches")
        check(result["pattern_source_event_id"] == event_id,
              "pattern_row_source_event_id")
        check(result["cache_status_after_get"]["full_text_recovered"] == 1,
              "full_text_recovered_counter")
        check(result["cache_status_after_get"]["full_text_recovery_missed"] == 0,
              "full_text_recovery_missed_counter_is_zero")
        check(result["cached_full_text_chars"] == len(MODEL_FULL_TEXT),
              "hit_carries_same_level_full_text")
        check(result["reused_text_wordlist_terms"] == [],
              "reused_text_has_no_wordlist_term")
        check(payload.get("gap_guard_basis") == uw.GAP_BASIS_MODEL_FULL,
              "payload_gap_guard_basis_is_model_full_text")
        check(payload.get("model_full_text_source") == "habituation_entry",
              "payload_model_full_text_source_is_habituation_entry")
        check(payload.get("gap_blocked_terms") == ["翻找"],
              "payload_blocked_terms_from_full_text")
        check(payload.get("model_text_chars") == len(MODEL_FULL_TEXT),
              "payload_model_text_chars")
        check(GAP_MARK in last["text"], "payload_text_intercepted")
    elif MODE in ("no_full", "missing_event"):
        check(not result["hit_has_model_full_text"],
              "control_hit_has_no_full_text")
        check("model_full_text_source" not in hit,
              "control_hit_has_no_source_key")
        check(payload.get("gap_guard_basis") == uw.GAP_BASIS_STORED,
              "control_basis_stored_text_only")
        check("model_full_text_source" not in result["payload_keys"],
              "control_payload_has_no_source_key")
        check("model_full_text" not in result["payload_keys"],
              "control_payload_has_no_full_text")
        check(payload.get("model_text_available") is False,
              "control_model_text_available_false")
        if MODE == "no_full":
            check(payload.get("gap_blocked_terms") == ["忙碌"],
                  "control_blocked_terms_text_level")
        else:
            check(payload.get("gap_blocked_terms") == [],
                  "control_blocked_terms_empty")
            check(result["cache_status_after_get"]["full_text_recovery_missed"] == 1,
                  "control_recovery_missed_counter")
    else:
        failures.append("unknown_mode")

    result["failures"] = failures
    result["ok"] = not failures
    write_result(result)
    return 0 if not failures else 6


def main():
    if ROLE == "write":
        return do_write()
    if ROLE == "read":
        return do_read()
    return 2


if __name__ == "__main__":
    sys.exit(main())
'''


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _child_script(tmp_path):
    script = tmp_path / "p73_child.py"
    if not script.exists():
        script.write_text(CHILD_SOURCE, encoding="utf-8")
    return script


def _child_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    # 仓库契约（tests/test_utf8_subprocess.py）：所有 Python 子进程的 env
    # 必须带 PYTHONUTF8，否则子进程会按 GBK 输出，中文断言在不同控制台下
    # 随机失败。这里显式设置——本文件的子进程是真实解释器。
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTEST_CURRENT_TEST", None)
    return env


def _spawn(script, role, db, mode):
    return subprocess.Popen(
        [sys.executable, str(script), str(ROOT), role, str(db), mode],
        cwd=str(ROOT), env=_child_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace")


def _wait_result(path, proc, timeout_s=240.0):
    """等子进程把结果文件原子落盘；期间若子进程先退出也立即返回已有结果。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        if proc.poll() is not None and path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        if proc.poll() is not None and not path.is_file():
            break
        time.sleep(0.05)
    return None


def _run_restart(tmp_path, mode):
    """真进程边界：writer 子进程落盘后挂住 → kill → reader 子进程回查。

    返回 (writer_summary, writer_returncode, reader_summary, reader_returncode,
    db_path)。writer 被强杀是**故意的**：要的不是"优雅退出再启动"，而是
    "进程被杀掉、下一个进程从磁盘把它该知道的捡回来"。
    """
    script = _child_script(tmp_path)
    db = tmp_path / ("restart_%s.db" % mode)
    writer_result_path = tmp_path / "child-result-write.json"
    reader_result_path = tmp_path / "child-result-read.json"
    for path in (writer_result_path, reader_result_path):
        if path.exists():
            path.unlink()

    writer_started = time.time()
    writer = _spawn(script, "write", db, mode)
    writer_summary = _wait_result(writer_result_path, writer)
    assert writer_summary is not None, (
        "writer 子进程没有落盘结果：rc=%r stderr=%r"
        % (writer.poll(), writer.communicate(timeout=30)[1][-2000:]))
    assert writer_summary.get("ok") is True, writer_summary

    # 落盘确认后才杀：子进程里 sqlite 事务已 commit，writer 仍在 sleep。
    writer.kill()
    writer_returncode = writer.wait(timeout=60)
    writer_killed_at = time.time()

    assert db.is_file(), "writer 之后 db 文件不存在"
    size_after_writer = db.stat().st_size
    assert size_after_writer > 0
    sidecars = sorted(p.name for p in db.parent.iterdir()
                      if p.name.startswith(db.name))

    reader_started = time.time()
    reader = _spawn(script, "read", db, mode)
    reader_summary = _wait_result(reader_result_path, reader)
    reader_stderr = ""
    try:
        _, reader_stderr = reader.communicate(timeout=120)
    except subprocess.TimeoutExpired:                # pragma: no cover
        reader.kill()
        raise
    reader_returncode = reader.returncode
    assert reader_summary is not None, (
        "reader 子进程没有落盘结果：rc=%r stderr=%r"
        % (reader_returncode, reader_stderr[-2000:]))
    # 进程边界证据：writer 确实是被杀的（非 0 退出）、reader 在 writer 退出之后
    # 才启动，且两个 pid 不同；库文件（含任何 -wal/-shm 附属文件）是唯一通道。
    assert writer_returncode != 0, "writer 正常退出：不是 kill 出来的边界"
    assert reader_started >= writer_killed_at, "reader 在 writer 退出前就起了"
    assert writer_summary["pid"] != reader_summary["pid"]
    assert reader_summary["pid"] != os.getpid()
    return {
        "writer": writer_summary,
        "writer_returncode": writer_returncode,
        "reader": reader_summary,
        "reader_returncode": reader_returncode,
        "db": db,
        "writer_lifetime_s": round(writer_killed_at - writer_started, 3),
        "db_bytes_after_writer_kill": size_after_writer,
        "db_files_after_writer_kill": sidecars,
    }


# =====================================================================
# 1. 真实进程边界：kill 再起后仍拿同级全文
# =====================================================================

def test_real_process_restart_after_kill_keeps_same_level_full_text(tmp_path):
    """kill 掉 writer 进程 → 新进程回查 → 判定 gap_guard_basis=model_full_text。

    钉子：落库/复用文本"一个人在夜晚的房屋前。"**不含任何词表词**，
    而全文的「依据」行里有「翻找」。只有真的拿回全文才可能拦到「翻找」。
    """
    run = _run_restart(tmp_path, "full")
    writer, reader, db = run["writer"], run["reader"], run["db"]

    # ---- 进程边界证据（kill 出来的，不是优雅退出） ----
    assert run["writer_returncode"] != 0, "writer 没有被杀"
    assert run["reader_returncode"] == 0, (
        run["reader_returncode"], reader.get("failures"))
    assert writer["pid"] != reader["pid"], "两个角色居然是同一个 pid"
    assert writer["pid"] != os.getpid() and reader["pid"] != os.getpid(), (
        "子进程 pid 与本测试进程相同：没有真实进程边界")
    assert run["db_bytes_after_writer_kill"] > 0

    # ---- writer 侧：源描述确实把有界全文写进了 payload ----
    assert writer["source_payload_has_model_full_text"] is True, writer
    assert writer["source_payload_model_full_text_truncated"] is False
    assert writer["source_payload_model_full_text"] == (
        "描述：一个人在夜晚的房屋前。" + NL
        + "依据：这个人正在翻找门口的物品。"), writer
    # 确认入缓存的内存条目里**没有**全文：全文只可能来自回查。
    assert writer["cache_memory_entry_has_full_text"] is False, writer
    assert "model_full_text" not in writer["cache_memory_entry_keys"], writer
    assert writer["cache_put"] is True
    assert writer["pattern_source_event_id"] == writer["event_id"]
    assert db.is_file()

    # ---- reader 侧：新进程、空内存、落盘回查 ----
    assert reader["ok"] is True, reader
    assert reader["failures"] == []
    assert reader["entries_before_get"] == 0, "新进程内存不是空的"
    assert reader["hit_from_store"] is True
    assert reader["hit_has_model_full_text"] is True
    assert reader["hit_model_full_text"] == writer["source_payload_model_full_text"]
    assert reader["hit_model_full_text_source"] == "description_payload"
    assert reader["hit_model_full_text_event_id"] == writer["event_id"]
    assert reader["pattern_source_event_id"] == writer["event_id"]
    assert reader["hit_text_type"] == "_HabituationText"
    assert reader["hit_carries_full_text"] is True
    assert reader["cache_status_after_get"]["full_text_recovered"] == 1
    assert reader["cache_status_after_get"]["full_text_recovery_missed"] == 0
    assert reader["cache_status_after_get"]["full_text_recovery_truncated"] == 0

    # ---- 判定：来自全文，不是落库文本 ----
    payload = reader["written_payload"]
    assert payload["gap_guard_basis"] == "model_full_text", payload
    assert payload["model_text_available"] is True
    assert payload["model_text_chars"] == len(
        writer["source_payload_model_full_text"])
    assert payload["model_full_text_source"] == "habituation_entry", payload
    assert payload["gap_blocked_terms"] == ["翻找"], payload
    assert payload["has_model_full_text"] is True
    # 复用文本本身没有词表词，且没有被追加缺口声明（拦截发生在写入侧）。
    assert reader["reused_text_wordlist_terms"] == []
    assert reader["reused_text_has_gap_mark"] is False
    assert reader["written_text_has_gap_mark"] is True
    assert GAP_MARK in reader["written_text"]


def test_real_process_restart_without_full_text_is_stored_text_only(tmp_path):
    """反向对照 1：源描述没有 model_full_text → 新进程只能 stored_text_only。

    结论写死：**该类条目不是同级判定，系统保证对它未收口。**
    """
    run = _run_restart(tmp_path, "no_full")
    writer, reader = run["writer"], run["reader"]
    assert run["writer_returncode"] != 0
    assert writer["source_payload_has_model_full_text"] is False, writer
    assert run["reader_returncode"] == 0, (
        run["reader_returncode"], reader.get("failures"))
    assert reader["ok"] is True, reader
    assert reader["entries_before_get"] == 0
    assert reader["hit_from_store"] is True
    assert reader["hit_has_model_full_text"] is False
    assert "model_full_text_source" not in reader["hit_keys"]
    assert reader["cache_status_after_get"]["full_text_recovery_missed"] == 1
    assert reader["cache_status_after_get"]["full_text_recovered"] == 0

    payload = reader["written_payload"]
    assert payload["gap_guard_basis"] == "stored_text_only", payload
    assert payload["model_text_available"] is False
    assert "model_full_text_source" not in reader["payload_keys"], reader
    assert "model_full_text" not in reader["payload_keys"], reader
    # 落库文本里的「忙碌」照样被拦——但那是文本级拦截，不是同级判定。
    assert payload["gap_blocked_terms"] == ["忙碌"], payload
    assert NOT_SAME_LEVEL in Path(__file__).read_text(encoding="utf-8")


def test_real_process_restart_with_missing_source_event_is_stored_text_only(tmp_path):
    """反向对照 2：source_event_id 指向不存在的事件 → 同样没有全文。"""
    run = _run_restart(tmp_path, "missing_event")
    writer, reader = run["writer"], run["reader"]
    assert run["writer_returncode"] != 0
    # 源描述本身有全文，但条目指向的事件不存在：不得借用别的事件全文。
    assert writer["source_payload_has_model_full_text"] is True, writer
    assert writer["pattern_source_event_id"] == "evt:p73-does-not-exist"
    assert run["reader_returncode"] == 0, (
        run["reader_returncode"], reader.get("failures"))
    assert reader["hit_from_store"] is True
    assert reader["hit_has_model_full_text"] is False
    assert "model_full_text_source" not in reader["hit_keys"]
    payload = reader["written_payload"]
    assert payload["gap_guard_basis"] == "stored_text_only", payload
    assert "model_full_text_source" not in reader["payload_keys"], reader
    assert payload["gap_blocked_terms"] == []


# =====================================================================
# 2. L4 无同级全文仍不判定（回归钉子）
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

    worker = uw.UnderstandingWorker(str(db), None, model_ref="stub:p73")
    worker._last_model_output = None
    worker._last_model_output_event = None
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_gap_note = None
    return worker


def test_l4_without_same_level_text_never_judges(tmp_path):
    """L4 无同事件全文、无 L3 文本 → judged=False、gap_blocked_terms=[]、
    basis=no_model_text；绝不退回渲染文本（l4_rendered_text）。"""
    from scam.event_store import EventStore
    from scam.p3_pipeline import L4Result

    db = tmp_path / "l4_no_text.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _bare_worker(db)
        event = store.get_event(event_id)
        result = L4Result(
            text="（材料不全）描述：一个人在夜晚的房屋前忙碌。",
            summary="s", status="partial", version_id="v-p73")
        worker._publish_l4(store, event, event_id, result, None)
        row = [dict(r) for r in store.description_versions(event_id)][-1]
    payload = json.loads(row["payload"] or "{}")
    assert payload["gap_guard_basis"] == "no_model_text", payload
    assert payload["gap_guard_basis"] != "l4_rendered_text", payload
    assert payload["judged"] is False
    assert payload["gap_blocked_terms"] == []
    assert payload["model_text_available"] is False
    assert GAP_MARK not in row["text"]


# =====================================================================
# 3. p69 真实拦截钉（只读，读后 sha256 不变）+ 旧描述不回填
# =====================================================================

def _ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def test_p69_interception_pin_read_only_and_not_backfilled():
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
    # 旧描述不回填：该版本产生于第 70 轮之前，payload 里没有 model_full_text。
    assert "model_full_text" not in payload, sorted(payload)
    assert "model_full_text_source" not in payload, sorted(payload)
    # 读后哈希不变（只读断言）。
    assert _sha256(SAMPLE_A) == before_a == SHA_A
    assert _sha256(SAMPLE_B) == before_b == SHA_B


def test_terminal_slash3_has_no_interception_hit():
    """/3 终盘逐版本无命中：保持钉子，不倒填、不声称有样本。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在本机：%s" % (TERMINAL_DB,))
    assert TERMINAL_RECORD.is_file()
    record = json.loads(TERMINAL_RECORD.read_text(encoding="utf-8"))
    assert record.get("schema") == "p68-quality-record/3"
    conn = _ro(TERMINAL_DB)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT event_id, version, source, text, payload"
            " FROM description_versions ORDER BY event_id, version").fetchall()]
    finally:
        conn.close()
    assert rows, "终盘库没有描述版本"
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        assert payload.get("gap_blocked_terms") == [], (
            "终盘出现拦截命中：%r" % (row,))
        assert "model_full_text" not in payload, (
            "终盘被倒填了 model_full_text：%r" % (row,))


# =====================================================================
# 4. 纪律：本轮产品文件零改动 + 受保护记录未被改写
# =====================================================================

def _baseline():
    if not BASELINE.is_file():
        pytest.skip("p73 改前基线不在本机：%s" % (BASELINE,))
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def test_recovery_is_still_p72_implementation_and_record_is_truthful():
    """恢复逻辑仍是第 72 轮已接受的实现；本记录里写的哈希必须是真的。

    为什么不在这里钉死 p4 与 p73 基线的 sha：本轮有并行条线在同一工作区改
    understanding_worker.py / l1_material.py / nvr_runtime.py，用哈希钉
    别的线的合法改动会把合并跑变成假失败。这里改钉两件**本线能负责**的事：
      1) 恢复逻辑结构未被删/改名（仍是 p4 的 _recover_model_full_text）；
      2) work/p73-gap-guarantee.json 里记录的 sha 与盘上文件一致（记录不可
         自称未经核对的事实）。
    本线"未改 p4"这一条以 p73 改前基线哈希核对（见记录 artifacts 与
    logs/p73_hashcheck.log），那是实测，不是本用例的断言对象。
    """
    from scam import p4_habituation as p4

    assert hasattr(p4.HabituationCache, "_recover_model_full_text")
    assert p4.FULL_TEXT_SOURCE_DESCRIPTION == "description_payload"
    source = inspect.getsource(p4.HabituationCache._recover_model_full_text)
    assert "description_versions" in source
    assert "model_full_text" in source

    record_path = ROOT / "work" / "p73-gap-guarantee.json"
    if not record_path.is_file():
        pytest.skip("本线记录不在本机：%s" % (record_path,))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record.get("schema") == "p73-gap-guarantee/1", record.get("schema")
    created = {item["path"]: item for item in record["artifacts"]["created"]
               if isinstance(item, dict) and item.get("sha256")}
    test_rel = "tests/test_p73_gap_guarantee.py"
    if test_rel in created:
        assert created[test_rel]["sha256"] == _sha256(Path(__file__)), (
            "记录里登记的本文件 sha256 与盘上不一致：记录已过期")
    p4_rel = "scam/p4_habituation.py"
    unchanged = {item["path"]: item for item in
                 record["artifacts"].get("product_unchanged") or []}
    baseline = _baseline()
    if p4_rel in unchanged:
        assert unchanged[p4_rel]["sha256"] == _sha256(ROOT / p4_rel), (
            "记录声称 %s 未变，但盘上哈希与记录不一致" % p4_rel)
        assert unchanged[p4_rel]["sha256"] == baseline[p4_rel]["sha256"], (
            "记录里的 p4 哈希不等于 p73 改前基线：记录自相矛盾")


#: 受保护记录（只读；本轮不得改写）。
PROTECTED_PREFIXES = tuple(
    ["work/p66-", "work/p67-", "work/p68-", "work/p69-",
     "work/p70-", "work/p71-", "work/p72-"])


def test_protected_records_unchanged_since_p73_baseline():
    """受保护记录 p66–p72 的 sha256 与 p73 改前基线一致（只读核对）。"""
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
    assert checked >= 20, "受保护记录条目太少：%r" % (checked,)
    assert changed == [], "受保护记录被改写：%r" % (changed,)
