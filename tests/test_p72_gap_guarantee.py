# -*- coding: utf-8 -*-
"""第 72 轮验收（条线 A）：习惯化**重启后仍拿同级全文**。

本轮缺口（第 71 轮遗留）：p4_habituation.put() 只把 model_full_text 放在内存
条目里；落盘 pattern_cache 没有这一列，进程重启后 get() 回查到只有 text 的
条目，只能标 stored_text_only。

本轮选 **a（不升 schema）**：pattern_cache 已有 source_event_id 列。回查命中
时用 source_event_id 去 description_versions 里找**同事件同文本**那一版，
从 payload 取该事件写入的 model_full_text（第 71 轮起有界写入，带
model_full_text_source / model_full_text_truncated）。

重启链路（本文件第 1 组用例实测的就是这一条）：
    进程重启 → 内存 _entries 为空
    → get() 回查 pattern_cache
    → 拿到 source_event_id
    → 回查 description_versions 里同事件同文本那一版的 payload
    → 得到 model_full_text（有界副本）
    → 判定侧按 model_full_text 判，标 gap_guard_basis=model_full_text

覆盖与证据等级（逐条标注）：
  1) real_write_isolated_db：重启链路真跑（真实 EventStore + HabituationCache
     (event_db=...)），断言条目确实来自落盘回查（from_store=True、
     新实例 _entries 先为空），且判定的**全文**来自描述 payload 而不是内存残留。
  2) real_write_isolated_db：回查不到全文的对照——必须 stored_text_only，
     payload 不带来源键，**该类条目不是同级判定，系统保证对它未收口**。
  3) real_write_isolated_db：L4 无全文不判定回归（judged=False、
     gap_blocked_terms=[]、basis 不是 l4_render）。
  4) real_db_sample（只读）：p69 两库 sha256 读后不变（da8f39f8…e461 /
     d6e24106…4d，事件 43fd512f627b65aa41f07869320be6f1）；/3 终盘无命中保持钉子。
  5) real_model_write（外部证据，**只作机制痕迹**）：p71 叙事真实写入隔离库
     p71_narrative_real.sqlite3（sha256 43DA98AF9C9811AB…）只校验哈希与自述；
     **真实写入但原文无词表命中，不构成拦截有效或机制失效证据**。不重跑模型。
  6) 词表：保留「破坏了」；已知过拦「门锁看起来被破坏了」按已接受取舍保留。

证据边界：本文件除第 5 组外，provider 全部是桩（stub-provider）。桩只证机制。
本模块不写任何受保护文件：样例库只读，隔离库在 tmp_path，证据目录只读。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from scam import event_store as event_store_mod
from scam import p4_habituation as p4
from scam import understanding_worker as uw
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.experience import fact_signature
from scam.observation import Observation
from scam.p3_pipeline import L4Result

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"
ROOT = Path(__file__).resolve().parents[1]
SAMPLE_A = ROOT / "work" / "p69-cost-a.sqlite3"
SAMPLE_B = ROOT / "work" / "p69-cost-b.sqlite3"
EVENT = "43fd512f627b65aa41f07869320be6f1"
SHA_A = "da8f39f82eaa2c2e718cb60d39a6ab7cc6f2c90a2e395959e424124faaebe461"
SHA_B = "d6e2410636ba7f44db65a0a3af4356d85c12bc7eaae25f0e8a870eacdf9da14d"

#: /3 终盘隔离库与记录（只读；记录 schema 见 work/p68-quality-record.json）。
TERMINAL_DB = Path(r"/tmp/p68b-real-ixa0itrz/real.db")
TERMINAL_RECORD = ROOT / "work" / "p68-quality-record.json"

#: 第 71 轮叙事真实写入证据（只读；本轮只校验哈希与自述，不重跑模型）。
EVIDENCE_DIR = Path("/tmp/scam-dsh"
                    "/p71-20261129-evidence")
NARRATIVE_DB = EVIDENCE_DIR / "p71_narrative_real.sqlite3"
NARRATIVE_EVIDENCE = EVIDENCE_DIR / "p71_narrative_real.json"
NARRATIVE_DB_SHA = ("43da98af9c9811abc71f98759325e9e1c4e809fd696ed00796"
                    "ed643ac7eebc74")

#: 本轮“回查不到全文”的固定措辞：这句话是结论，不是修饰。
NOT_SAME_LEVEL = "该类条目不是同级判定，系统保证对它未收口"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _frame(value=40):
    return np.full((360, 640, 3), value, np.uint8)


def _gap_note():
    from scam.l1_material import SelectionLedger
    ledger = SelectionLedger()
    ledger.gaps.append({"kind": "detection_gated", "round": 0, "at": 1000.0,
                        "detail": {"count": 1}})
    note = uw._render_gaps_for_prompt(ledger)
    assert note, "生产渲染函数没有产出缺口提示"
    return note


def _seed_event(db, at=1000.0, camera="cam1", run="run1"):
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=at, frame_id="f1"))
        event_id = [d.event_id for d in decisions if d.action == "opened"][-1]
        store.conn.commit()
    return event_id


def _worker(db, model_ref="stub:p72"):
    worker = uw.UnderstandingWorker(str(db), None, model_ref=model_ref)
    worker._last_gap_note = _gap_note()
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_request_manifest = None
    worker._last_model_output = None
    worker._last_model_output_event = None
    return worker


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def _payload(row):
    return json.loads(row["payload"] or "{}")


def _cache_key(camera="cam1", model_ref="stub:p72", facts=("person",)):
    baseline = p4.scene_baseline_hash(_frame())
    grid = p4.motion_grid_signature([])
    classes = tuple(str(f).split("×")[0] for f in facts if isinstance(f, str))
    return p4.pattern_key(camera_id=camera, baseline_hash=baseline,
                          grid_signature=grid, classes=classes,
                          model_ref=model_ref)


# =====================================================================
# 1. 重启链路真跑：落盘 → 新实例 → 回查到全文 → 生产判定
# =====================================================================

#: 落库文本：**不含任何词表词**。这样“有没有拦到”只能由全文解释。
STORED_TEXT = "一个人在夜晚的房屋前。"
#: 模型全文：断言只出现在「依据」行——抽取后的描述文本里没有它。
MODEL_FULL_TEXT = NL.join([
    "描述：一个人在夜晚的房屋前。",
    "依据：这个人正在翻找门口的物品。",
])


def _persist_source_description(db, event_id, *, model_text=MODEL_FULL_TEXT,
                                stored_text=STORED_TEXT, facts=("person×1",)):
    """用生产 _persist_description 写一版原始描述（带模型全文的 payload）。"""
    worker = _worker(db)
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            stored_text, [_frame()], facts, source="vlm",
            model_text=model_text)
    return _versions(db, event_id)[0]


def _confirm_into_cache(cache, key, row, *, facts=("person×1",),
                        source_event_id=None):
    """模拟 server.convergence_confirm_description 的入缓存动作。"""
    extra = {
        "fact_signature": fact_signature(None, list(facts)),
        "camera_id": "cam1",
        "source_event_id": (source_event_id if source_event_id is not None
                            else row["event_id"]),
    }
    assert cache.put(key, row["text"], confirmed=True, extra=extra) is True


def test_restart_recovers_model_full_text_and_judges_on_it(tmp_path):
    """重启后仍拿同级全文：落盘回查 → 描述 payload → model_full_text。"""
    db = tmp_path / "restart_full.db"
    event_id = _seed_event(db)
    source_row = _persist_source_description(db, event_id)
    # 前置条件：源描述确实把有界全文写进了 payload（否则本用例没有意义）。
    source_payload = _payload(source_row)
    assert source_payload["model_full_text"] == MODEL_FULL_TEXT, source_payload
    assert source_payload["model_full_text_truncated"] is False

    key = _cache_key()
    first = p4.HabituationCache(max_entries=8, event_db=str(db))
    _confirm_into_cache(first, key, source_row)
    # 确认入缓存时**没有**把全文写进内存条目——全文只能靠回查还原。
    assert "model_full_text" not in first._entries[key], sorted(
        first._entries[key])
    del first                                   # 丢弃实例：模拟进程重启

    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    assert restarted._entries == {}, "新实例必须是空内存（不是在吃内存残留）"
    hit = restarted.get(key)
    assert hit is not None, "重启后没能从落盘回查到条目"
    assert hit.get("from_store") is True, "条目不是落盘回查来的：%r" % (hit,)
    assert hit["text"] == source_row["text"]
    # 全文来自描述 payload，并带来源标注与来源事件号。
    assert hit.get("model_full_text") == MODEL_FULL_TEXT, sorted(hit)
    assert hit.get("model_full_text_source") == p4.FULL_TEXT_SOURCE_DESCRIPTION
    assert hit.get("model_full_text_source") == "description_payload"
    assert hit.get("model_full_text_event_id") == event_id
    assert hit.get("model_full_text_truncated") is False
    assert restarted.status()["full_text_recovered"] == 1
    assert restarted.status()["full_text_recovery_missed"] == 0

    # 走生产命中路径：_habituation_hit → _persist_description。
    worker = _worker(db)
    worker.habituation = restarted
    cached = worker._habituation_hit({"camera_id": "cam1", "event_id": event_id},
                                     [_frame()], ("person×1",))
    assert cached is not None, "生产命中路径没有拿到条目"
    assert isinstance(cached, str)
    assert cached == source_row["text"]
    assert cached.model_full_text == MODEL_FULL_TEXT

    _cached_full = getattr(cached, "model_full_text", "") or ""
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], ("person×1",),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text=_cached_full,
            model_text_from_habituation=bool(_cached_full))
    payload = _payload(_versions(db, event_id)[-1])
    # 判定依据是同级全文，不是落库文本。
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["model_text_chars"] == len(MODEL_FULL_TEXT)
    # 有来源标注：来源键必须存在。（判定侧的路径标签是 habituation_entry；
    # 重启还原这一层的来源标在缓存条目上 = description_payload，见上一个断言。）
    assert payload.get("model_full_text_source") in (
        "habituation_entry", "description_payload"), payload
    # 关键：落库文本里没有词表词；拦到「翻找」只可能来自全文。
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]
    assert GAP_MARK in _versions(db, event_id)[-1]["text"]


def test_restart_recovery_is_what_produces_full_text(tmp_path, monkeypatch):
    """反向对照（钉子有牙）：把回查关掉，同一条重启链路就只剩 stored_text_only。

    这条用例证明上一条用例的 model_full_text **不是**别处漏进来的：
    同样的落盘、同样的新实例、同样的命中，只要回查不产出全文，判定就退回
    stored_text_only——即“该类条目不是同级判定，系统保证对它未收口”。
    """
    db = tmp_path / "teeth.db"
    event_id = _seed_event(db)
    source_row = _persist_source_description(db, event_id)
    key = _cache_key()
    cache = p4.HabituationCache(max_entries=8, event_db=str(db))
    _confirm_into_cache(cache, key, source_row)
    del cache

    monkeypatch.setattr(p4.HabituationCache, "_recover_model_full_text",
                        lambda self, store, row: {})
    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    hit = restarted.get(key)
    assert hit is not None and hit.get("from_store") is True
    assert not hit.get("model_full_text"), sorted(hit)
    assert "model_full_text_source" not in hit, sorted(hit)

    worker = _worker(db)
    worker.habituation = restarted
    cached = worker._habituation_hit({"camera_id": "cam1", "event_id": event_id},
                                     [_frame()], ("person×1",))
    assert cached is not None
    assert getattr(cached, "model_full_text", "") == ""
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], ("person×1",),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text="", model_text_from_habituation=False)
    payload = _payload(_versions(db, event_id)[-1])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED, payload
    assert "model_full_text_source" not in payload, payload

def test_restart_keeps_full_text_out_of_pattern_cache_schema(tmp_path):
    """选 a 的证据：pattern_cache 不加列、user_version 仍是 13。"""
    db = tmp_path / "schema.db"
    with EventStore(str(db)) as store:
        columns = [row[1] for row in
                   store.conn.execute("PRAGMA table_info(pattern_cache)")]
        version = store.conn.execute("PRAGMA user_version").fetchone()[0]
    assert "model_full_text" not in columns, columns
    assert "source_event_id" in columns, columns
    assert version == 13, version
    assert event_store_mod.SCHEMA_VERSION == 13


# =====================================================================
# 2. 回查不到全文的对照：stored_text_only，不得称系统保证
# =====================================================================

def test_restart_without_full_text_source_is_stored_text_only(tmp_path):
    """回查不到全文 → stored_text_only，payload 不带来源键。

    结论写死：**该类条目不是同级判定，系统保证对它未收口。**
    （提醒：这条不代表“系统完全没拦”——落库文本照样过词表拦截，
    但那是文本级拦截，不是同级全文判定。）
    """
    db = tmp_path / "restart_partial.db"
    event_id = _seed_event(db)
    # 源描述**没有**模型全文（模拟旧库/被清理的版本）。
    with EventStore(str(db)) as store:
        store.add_description(
            "desc:%s:v1" % (event_id,), event_id, 1, "vlm",
            "一个人在夜晚的房屋前忙碌。", "low", model_ref="stub:p72",
            t_created=1001.0, payload={"kind": "observation"})
    row = _versions(db, event_id)[0]
    assert "model_full_text" not in _payload(row)

    key = _cache_key()
    first = p4.HabituationCache(max_entries=8, event_db=str(db))
    _confirm_into_cache(first, key, row)
    del first

    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    assert restarted._entries == {}
    hit = restarted.get(key)
    assert hit is not None and hit.get("from_store") is True
    assert not hit.get("model_full_text"), sorted(hit)
    assert "model_full_text_source" not in hit, sorted(hit)
    assert restarted.status()["full_text_recovery_missed"] == 1
    assert restarted.status()["full_text_recovered"] == 0

    worker = _worker(db)
    worker.habituation = restarted
    # 类别集按生产写法给（"person×1" → "person"），确保真的走到缓存命中。
    cached = worker._habituation_hit({"camera_id": "cam1", "event_id": event_id},
                                     [_frame()], ("person×1",))
    assert cached is not None, "重启后生产命中路径没有拿到条目"
    assert isinstance(cached, str)
    assert getattr(cached, "model_full_text", "") == ""

    _cached_full = getattr(cached, "model_full_text", "") or ""
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], ("person×1",),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text=_cached_full,
            model_text_from_habituation=bool(_cached_full))
    payload = _payload(_versions(db, event_id)[-1])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED, payload
    assert payload["model_text_available"] is False
    assert "model_full_text_source" not in payload, payload
    assert "model_full_text" not in payload, payload
    # 落库文本里的「忙碌」照样被拦——但这不是同级判定。
    assert payload["gap_blocked_terms"] == ["忙碌"], payload["gap_blocked_terms"]
    # 结论必须真的写在测试文本里，不是只存在变量名里。
    assert NOT_SAME_LEVEL in Path(__file__).read_text(encoding="utf-8")


def test_restart_with_missing_source_event_is_stored_text_only(tmp_path):
    """source_event_id 指向不存在的事件 → 同样没有全文，如实 stored_text_only。"""
    db = tmp_path / "restart_missing_evt.db"
    event_id = _seed_event(db)
    key = _cache_key()
    cache = p4.HabituationCache(max_entries=8, event_db=str(db))
    extra = {"fact_signature": fact_signature(None, ["person×1"]),
             "camera_id": "cam1",
             "source_event_id": "evt:does-not-exist"}
    assert cache.put(key, "一个人在夜晚的房屋前忙碌。", confirmed=True,
                     extra=extra) is True
    del cache

    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    hit = restarted.get(key)
    assert hit is not None and hit.get("from_store") is True
    assert not hit.get("model_full_text"), sorted(hit)
    assert "model_full_text_source" not in hit, sorted(hit)
    assert restarted.status()["full_text_recovery_missed"] == 1
    assert event_id  # 事件本身存在，只是条目不指向它——这不应“借用”别的事件全文


def test_restart_truncated_copy_is_not_treated_as_full_text(tmp_path):
    """源描述全文副本被截断时，不拿截断副本冒充同级全文。"""
    db = tmp_path / "restart_truncated.db"
    event_id = _seed_event(db)
    long_full = "描述：" + ("很长" * 1200)      # 超过 2048 字符上限 → 截断
    source_row = _persist_source_description(db, event_id, model_text=long_full,
                                             stored_text="一个人在夜晚的房屋前。")
    payload = _payload(source_row)
    assert payload["model_full_text_truncated"] is True, sorted(payload)

    key = _cache_key()
    cache = p4.HabituationCache(max_entries=8, event_db=str(db))
    _confirm_into_cache(cache, key, source_row)
    del cache

    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    hit = restarted.get(key)
    assert hit is not None and hit.get("from_store") is True
    assert not hit.get("model_full_text"), sorted(hit)
    assert "model_full_text_source" not in hit, sorted(hit)
    assert restarted.status()["full_text_recovery_truncated"] == 1
    assert restarted.status()["full_text_recovered"] == 0


def test_production_confirm_then_restart_judges_on_full_text(tmp_path):
    """生产确认入口 → 落盘 → 重启 → 命中 → 同级全文判定（端到端一条链）。

    这条用例不加任何桩：确认真走 WorkbenchState.convergence_confirm_description，
    缓存真用 EventStore 落盘，重启是新实例，判定走生产 _persist_description。
    """
    from scam.convergence_evidence import save_event_frame
    from scam.server import WorkbenchState

    db = tmp_path / "e2e.db"
    event_id = _seed_event(db)
    source_row = _persist_source_description(db, event_id)
    save_event_frame(str(db), "cam1", event_id, _frame(), observed_at=1000.0)
    # 落库文本已被拦截器追加缺口声明（这是第 69 轮起的既有行为），
    # 起头仍是原文；命中侧比对的是“同一条落库文本”，不是模型原文。
    assert source_row["text"].startswith(STORED_TEXT), source_row["text"]
    assert _payload(source_row)["model_full_text"] == MODEL_FULL_TEXT

    cache = p4.HabituationCache(max_entries=8, event_db=str(db))
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(db)
    result = state.convergence_confirm_description(
        event_id, source_row["description_id"], cache=cache)
    assert result.get("ok") is True, result
    key = result["key"]
    # 入缓存的内存条目确认时带了全文（第 71 轮行为）；重启后要靠回查还原。
    assert cache._entries[key].get("model_full_text") == MODEL_FULL_TEXT
    del cache

    restarted = p4.HabituationCache(max_entries=8, event_db=str(db))
    assert restarted._entries == {}
    hit = restarted.get(key)
    assert hit is not None and hit.get("from_store") is True, hit
    assert hit.get("model_full_text") == MODEL_FULL_TEXT, sorted(hit)
    assert hit.get("model_full_text_source") == "description_payload"
    assert restarted.status()["full_text_recovered"] == 1

    worker = _worker(db)
    worker.habituation = restarted
    cached = worker._habituation_hit({"camera_id": "cam1", "event_id": event_id},
                                     [_frame()], ("person×1",))
    assert cached is not None, "确认后的条目在重启实例里没有命中"
    assert getattr(cached, "model_full_text", "") == MODEL_FULL_TEXT
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], ("person×1",),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text=cached.model_full_text,
            model_text_from_habituation=True)
    payload = _payload(_versions(db, event_id)[-1])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_full_text_source"] == "habituation_entry", payload
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]


# =====================================================================
# 3. L4 无全文不判定（回归钉子）
# =====================================================================

def test_l4_without_same_level_text_never_judges(tmp_path):
    """L4 无同事件全文、无 L3 文本 → judged=False、不退回渲染文本。"""
    db = tmp_path / "l4_no_text.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前忙碌。",
                          summary="s", status="partial", version_id="v-p72")
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_NO_MODEL_TEXT, payload
    assert payload["gap_guard_basis"] != uw.GAP_BASIS_L4_RENDER, payload
    assert payload["judged"] is False
    assert payload["gap_blocked_terms"] == []
    assert payload["model_text_available"] is False
    # 渲染文本里的「忙碌」没有被当成命中，也没有被改写。
    assert GAP_MARK not in _versions(db, event_id)[0]["text"]


# =====================================================================
# 4. p69 两库只读钉 + /3 终盘无命中钉子
# =====================================================================

def test_p69_samples_unchanged_and_read_only():
    assert SAMPLE_A.is_file() and SAMPLE_B.is_file()
    assert _sha256(SAMPLE_A) == SHA_A
    assert _sha256(SAMPLE_B) == SHA_B
    conn = _ro(SAMPLE_A)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM description_versions")
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM description_versions WHERE event_id=?"
            " ORDER BY version", (EVENT,)).fetchall()]
    finally:
        conn.close()
    assert rows, "A 库没有事件 %s 的描述版本" % (EVENT,)
    assert json.loads(rows[0]["payload"] or "{}").get("gap_blocked_terms") == [
        "忙碌"]
    # 读后哈希不变（只读断言）。
    assert _sha256(SAMPLE_A) == SHA_A
    assert _sha256(SAMPLE_B) == SHA_B


def test_terminal_slash3_has_no_interception_hit():
    """/3 终盘本身无命中：保持钉子，不倒填、不声称有样本。"""
    if not TERMINAL_DB.is_file():
        pytest.skip("终盘隔离库不在本机：%s" % (TERMINAL_DB,))
    assert TERMINAL_RECORD.is_file()
    record = json.loads(TERMINAL_RECORD.read_text(encoding="utf-8"))
    assert record.get("schema") == "p68-quality-record/3"
    conn = _ro(TERMINAL_DB)
    try:
        rows = [dict(row) for row in conn.execute(
            "SELECT event_id, version, source, text, payload"
            " FROM description_versions ORDER BY event_id, version").fetchall()]
    finally:
        conn.close()
    assert rows, "终盘库没有描述版本"
    for row in rows:
        payload = json.loads(row["payload"] or "{}")
        assert payload.get("gap_blocked_terms") == [], (
            "终盘出现拦截命中：%r" % (row,))


# =====================================================================
# 5. 叙事真实写入：只作机制痕迹，不作有效性/失效证据
# =====================================================================

def test_narrative_real_write_is_mechanism_trace_only():
    """p71 叙事真实写入：只校验哈希与自述，**不**声称拦截有效或机制失效。

    真实写入但原文无词表命中，不构成拦截有效或机制失效证据。
    """
    if not (NARRATIVE_EVIDENCE.is_file() and NARRATIVE_DB.is_file()):
        pytest.skip("叙事真实写入证据不在本机：%s" % (NARRATIVE_DB,))
    assert _sha256(NARRATIVE_DB) == NARRATIVE_DB_SHA, "叙事证据库哈希变了"
    doc = json.loads(NARRATIVE_EVIDENCE.read_text(encoding="utf-8"))
    assert doc.get("schema") == "p71-narrative-real-model/1"
    assert doc.get("run_narrative_ok") is True
    assert doc.get("narrative_count") == 1
    narr = doc["narrative"]
    assert narr["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL
    # 原文没有命中：observed_interception 必须是 False，结论文本必须自述“不能当作证据”。
    assert doc.get("observed_interception") is False, doc
    assert doc.get("wordlist_hits_on_raw_text") == [], doc
    assert narr["gap_blocked_terms"] == []
    verdict = doc.get("verdict") or ""
    assert "不能" in verdict, verdict
    assert "机制未观察到" in verdict or "未观察到" in verdict, verdict
    # 校验哈希后仍不变（只读）。
    assert _sha256(NARRATIVE_DB) == NARRATIVE_DB_SHA


# =====================================================================
# 6. 词表：保留「破坏了」+ 已知过拦作为已接受取舍
# =====================================================================

def test_wordlist_keeps_po_huai_le_and_known_overblock():
    assert "破坏了" in uw._DEFINITE_CONCLUSION_TERMS
    assert set(uw._definite_conclusions("嫌疑人破坏了门锁后进入室内。")) == {
        "破坏了", "进入室内"}
    assert uw._definite_conclusions("门锁是坏的，门是关上的。") == []
    # 已知过拦：含糊句仍命中（子串匹配，不做语义判决）——已接受取舍，不得悄悄移除。
    assert uw._definite_conclusions("门锁看起来被破坏了。") == ["破坏了"]
    assert len(uw._DEFINITE_CONCLUSION_TERMS) == 23, uw._DEFINITE_CONCLUSION_TERMS


# =====================================================================
# 7. 结构核查：改动只落在 p4（不在理解侧偷偷改判定逻辑）
# =====================================================================

def test_recovery_logic_lives_in_p4_not_in_judging_side():
    """重启还原的入口在 p4；理解侧判定函数签名未被本轮改动。"""
    assert hasattr(p4.HabituationCache, "_recover_model_full_text")
    source = inspect.getsource(p4.HabituationCache._recover_model_full_text)
    assert "description_versions" in source
    assert "model_full_text" in source
    sig = inspect.signature(uw.UnderstandingWorker._persist_description)
    # 判定侧仍是既有的 model_text / model_text_from_habituation 两参数：
    # 本轮没有在理解侧新开一条“从库取全文”的旁路。
    assert "model_text" in sig.parameters
    assert "model_text_from_habituation" in sig.parameters
