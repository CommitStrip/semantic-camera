# -*- coding: utf-8 -*-
"""第 71 轮验收（条线 A）：习惯化与 L4 的判定依据收口 + 叙事真实模型写入证据。

覆盖与证据等级（逐条标注，不把桩当真实）：
  1) real_db_sample：只读打开 work/p69-cost-{a,b}.sqlite3（file:...?mode=ro），
     断言事件 43fd512f... 的 v1/v2：gap_blocked_terms=["忙碌"]、文本尾部缺口声明、
     payload.layers.l3_gap_note 非空、B 库 v2 layer=="l4" 同样被拦；读后 sha256 不变。
  2) real_db_sample（无命中钉子）：/3 终盘库（p68-quality-record/3 口径）只读打开，
     逐版本断言 gap_blocked_terms==[]——终盘本身无命中，不倒填、不声称有样本。
  3) real_write_isolated_db：习惯化路径。**新条目**（确认时带 model_full_text）
     走 model_full_text + model_full_text_source="habituation_entry"；
     **旧条目**（没有全文）走 stored_text_only，且 payload 不带 model_full_text，
     测试里写死“该路径不是同级全文判定、系统保证对这一类条目未收口”。
  4) real_write_isolated_db：L4 三种依据。同事件全文 → model_full_text；
     否则 result.layers['l3']['text'] → l3_text；都没有 → no_model_text +
     judged=False + gap_blocked_terms=[]（**不拿渲染文本判**）。
  5) real_model_write（外部证据）：真实 InternVL 驱动生产 _run_narrative 的一次性
     写入结果，从证据 JSON 读回；本测试只核对“证据文件怎么自述”，不重跑模型。
  6) 词表：保留「破坏了」；已知过拦「门锁看起来被破坏了」作为**已接受取舍**
     固定下来（并断言本文件没有悄悄收窄词表）。
  7) 结构核查：server.convergence_confirm_description 把描述 payload 的
     model_full_text 带进缓存条目；p4_habituation.put 只接受非空字符串。

证据边界：本文件里除叙事证据外，provider 全部是桩（stub-provider）。
**桩只证机制**——证明「写入前拦截、判定依据落库、分类分支被走到」，
不证明模型质量、真实命中率或真实模型会这样说话。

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

from scam import p4_habituation as p4
from scam import server as server_mod
from scam import understanding_worker as uw
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.experience import build_entry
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

#: 本轮叙事真实写入的证据（由 p71_narrative_real.py + readback 产出）。
EVIDENCE_DIR = Path("/tmp/scam-dsh"
                    "/p71-20261129-evidence")
NARRATIVE_EVIDENCE = EVIDENCE_DIR / "p71_narrative_real.json"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ro(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _ro_versions(path, event_id=EVENT):
    conn = _ro(path)
    try:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM description_versions WHERE event_id=?"
            " ORDER BY version", (event_id,)).fetchall()]
    finally:
        conn.close()


def _payload(row):
    return json.loads(row["payload"] or "{}")


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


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


def _frame():
    return np.full((360, 640, 3), 40, np.uint8)


def _worker(db):
    worker = uw.UnderstandingWorker(str(db), None, model_ref="stub:p71")
    worker._last_gap_note = _gap_note()
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_request_manifest = None
    worker._last_model_output = None
    worker._last_model_output_event = None
    return worker


# =====================================================================
# 1. real_db_sample：p69 两库只读钉（与 p70 同一批样本，这里只做本轮的钉子）
# =====================================================================

def test_real_samples_hash_and_read_only():
    assert SAMPLE_A.is_file() and SAMPLE_B.is_file()
    assert _sha256(SAMPLE_A) == SHA_A
    assert _sha256(SAMPLE_B) == SHA_B
    conn = _ro(SAMPLE_A)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM description_versions")
    finally:
        conn.close()
    assert _sha256(SAMPLE_A) == SHA_A


def test_real_sample_a_v1_gap_fields():
    rows = _ro_versions(SAMPLE_A)
    assert rows, "A 库没有事件 %s 的描述版本" % (EVENT,)
    first = rows[0]
    payload = _payload(first)
    assert payload.get("gap_blocked_terms") == ["忙碌"]
    assert GAP_MARK in first["text"]
    assert "本段材料缺 忙碌" in first["text"]
    assert first["text"].rstrip().endswith("）")
    assert (payload.get("layers") or {}).get("l3_gap_note")
    assert payload.get("layer") is None
    # 真实样本产生于第 70/71 轮新增字段之前：如实没有，不补写。
    assert "gap_guard_basis" not in payload
    assert "model_full_text" not in payload
    assert "judged" not in payload


def test_real_sample_b_v1_and_v2_l4():
    rows = _ro_versions(SAMPLE_B)
    assert len(rows) >= 2
    v1, v2 = rows[0], rows[1]
    p1, p2 = _payload(v1), _payload(v2)
    assert p1.get("gap_blocked_terms") == ["忙碌"]
    assert GAP_MARK in v1["text"]
    assert (p1.get("layers") or {}).get("l3_gap_note")
    assert p2.get("layer") == "l4"
    assert p2.get("gap_blocked_terms") == ["忙碌"]
    assert GAP_MARK in v2["text"]
    assert v2["text"].startswith("（材料不全）")
    # 当时 L4 没有 l3_gap_note：这正是本轮要补判定依据字段的直接原因。
    assert "l3_gap_note" not in (p2.get("layers") or {})
    # 读后哈希不变。
    assert _sha256(SAMPLE_A) == SHA_A
    assert _sha256(SAMPLE_B) == SHA_B


# =====================================================================
# 2. /3 终盘：本身无命中，保持钉子（不倒填、不声称有样本）
# =====================================================================

def test_terminal_slash3_has_no_interception_hit():
    """/3 终盘没有任何拦截命中——这是已知事实，写死在这里防倒填。"""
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
        # 第 71 轮字段在终盘产生时还不存在：不得倒填。
        assert "gap_guard_basis" not in payload
        assert "judged" not in payload
    # 记录里也不得声称有命中样本。
    text = json.dumps(record, ensure_ascii=False)
    assert "gap_blocked_terms" not in text or "[]" in text


# =====================================================================
# 3. 习惯化：新条目（有全文）vs 旧条目（无全文）
# =====================================================================

def _habituation_cache():
    return p4.HabituationCache(max_entries=8, event_db=None)


def _cache_key(camera="cam1", model_ref="stub:p71", facts=()):
    baseline = p4.scene_baseline_hash(_frame())
    grid = p4.motion_grid_signature([])
    classes = tuple(str(f).split("×")[0] for f in facts
                    if isinstance(f, str))
    return p4.pattern_key(camera_id=camera, baseline_hash=baseline,
                          grid_signature=grid, classes=classes,
                          model_ref=model_ref)


def _put_entry(cache, key, text, *, model_text=None, facts=()):
    entry = build_entry(text=text, structured=None, object_facts=facts,
                        model_ref="stub:p71")
    entry["camera_id"] = "cam1"
    entry["source_event_id"] = "evt:stub"
    if model_text is not None:
        entry["model_full_text"] = model_text
        entry["model_full_text_truncated"] = False
    assert cache.put(key, text, confirmed=True, extra=entry) is True


def _worker_with_cache(db, cache):
    worker = _worker(db)
    worker.habituation = cache
    return worker


def test_habituation_new_entry_carries_full_text_into_judgement(tmp_path):
    """新条目（确认时带模型全文）→ 判 model_full_text，来源标 habituation_entry。"""
    model_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "依据：人正在翻找。",
    ])
    stored_text = "一个人在夜晚的房屋前。"
    cache = _habituation_cache()
    key = _cache_key()
    _put_entry(cache, key, stored_text, model_text=model_text)
    hit = cache.get(key)
    assert hit and hit.get("model_full_text") == model_text, sorted(hit)

    db = tmp_path / "hab_new.db"
    event_id = _seed_event(db)
    worker = _worker_with_cache(db, cache)
    cached = worker._habituation_hit({"camera_id": "cam1"}, [_frame()], ())
    assert isinstance(cached, str), cached
    assert cached == stored_text
    assert cached.model_full_text == model_text
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], (),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text=cached.model_full_text,
            model_text_from_habituation=True)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["model_full_text_source"] == "habituation_entry", payload
    # 断言在「依据」里：只有拿全文判才拦得到。
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]
    assert payload["model_full_text"] == model_text
    assert payload["model_full_text_truncated"] is False


def test_habituation_old_entry_without_full_text_is_not_full_text_judgement(tmp_path):
    """旧条目（没有全文）→ stored_text_only；不得被描述成「系统保证已覆盖」。

    这条路径的判定文本只是已落库描述，不是模型全文。契约写死：
    **习惯化路径对无全文的旧条目不是同级全文判定，系统保证对该类条目未收口。**
    """
    stored_text = "一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。"
    cache = _habituation_cache()
    key = _cache_key()
    _put_entry(cache, key, stored_text)          # 不带 model_full_text
    hit = cache.get(key)
    assert hit is not None
    assert not hit.get("model_full_text"), hit

    db = tmp_path / "hab_old.db"
    event_id = _seed_event(db)
    worker = _worker_with_cache(db, cache)
    cached = worker._habituation_hit({"camera_id": "cam1"}, [_frame()], ())
    assert isinstance(cached, str)
    assert getattr(cached, "model_full_text", "") in (None, "")
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            str(cached), [_frame()], (),
            source="pattern", extra_payload={"habituation_hit": True},
            model_text="", model_text_from_habituation=False)
    row = _versions(db, event_id)[0]
    payload = _payload(row)
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED, payload
    assert payload["model_text_available"] is False
    assert "model_full_text" not in payload
    # 旧条目没有全文来源：payload 不带来源键。
    assert "model_full_text_source" not in payload
    # 落库文本照样被拦（这是文本级拦截，不等于同级判定）。
    assert payload["gap_blocked_terms"] == ["忙碌"]
    assert GAP_MARK in row["text"]


def test_persist_description_string_hit_from_legacy_stub_is_stored_only(tmp_path):
    """旧调用方返回纯字符串（无全文）时，写入侧仍标 stored_text_only。"""
    db = tmp_path / "hab_str.db"
    event_id = _seed_event(db)
    worker = _worker(db)
    with EventStore(str(db)) as store:
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            "一个人在夜晚的房屋前忙碌。", [_frame()], (),
            source="pattern", extra_payload={"habituation_hit": True})
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED
    assert payload["model_text_available"] is False


# =====================================================================
# 4. L4 三种依据
# =====================================================================

def test_l4_model_full_text_tier(tmp_path):
    db = tmp_path / "l4_full.db"
    event_id = _seed_event(db)
    model_text = NL.join(["描述：一个人在夜晚的房屋前。", "依据：人正在翻找。"])
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._last_model_output = {"text": model_text}
        worker._last_model_output_event = event_id
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前。",
                          summary="s", status="partial", version_id="v-a")
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["judged"] is True
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]


def test_l4_l3_text_tier(tmp_path):
    db = tmp_path / "l4_l3.db"
    event_id = _seed_event(db)
    l3_text = NL.join(["描述：一个人在夜晚的房屋前。", "依据：人正在翻找。"])
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前。",
                          summary="s", status="partial", version_id="v-b",
                          layers={"l3": {"text": l3_text}})
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_L3_TEXT, payload
    assert payload["model_text_available"] is True
    assert payload["judged"] is True
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]


def test_l4_no_model_text_tier_never_judges_on_rendered_text(tmp_path):
    """两者都没有 → 不判定：no_model_text / judged=False / 词表为空。

    渲染文本里明明有「忙碌」，但渲染文本不是同级依据——不许拿它判。
    """
    db = tmp_path / "l4_none.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前忙碌。",
                          summary="s", status="partial", version_id="v-c")
        worker._publish_l4(store, event, event_id, result, None)
    row = _versions(db, event_id)[0]
    payload = _payload(row)
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_NO_MODEL_TEXT, payload
    assert payload["judged"] is False
    assert payload["model_text_available"] is False
    # 渲染文本里的「忙碌」**没有**被当成命中：这一版没有同级判定。
    assert payload["gap_blocked_terms"] == []
    assert GAP_MARK not in row["text"]
    # 但文本原样保留，不因“没判”而改写。
    assert row["text"] == "（材料不全）描述：一个人在夜晚的房屋前忙碌。"


def test_l4_l3_tier_ignores_non_string_and_empty(tmp_path):
    """layers['l3']['text'] 为空/非字符串时同样落到 no_model_text。"""
    db = tmp_path / "l4_empty.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：画面中检测到目标。",
                          summary="s", status="partial", version_id="v-d",
                          layers={"l3": {"text": None}})
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_NO_MODEL_TEXT
    assert payload["judged"] is False
    assert payload["gap_blocked_terms"] == []


# =====================================================================
# 5. 叙事真实模型写入（读外部证据，不重跑）
# =====================================================================

def test_narrative_real_model_evidence_is_honest():
    """真实 InternVL 驱动生产 _run_narrative 的一次性写入：核对证据怎么自述。

    证据等级：real_model_write（模型是真的，写入是生产函数，库是证据目录隔离库）。
    本用例**不重跑模型**，只核对证据文件的字段与结论措辞一致性。
    """
    if not NARRATIVE_EVIDENCE.is_file():
        pytest.skip("叙事真实写入证据不在本机：%s" % (NARRATIVE_EVIDENCE,))
    doc = json.loads(NARRATIVE_EVIDENCE.read_text(encoding="utf-8"))
    assert doc.get("schema") == "p71-narrative-real-model/1"
    assert doc.get("run_narrative_ok") is True, doc
    assert doc.get("narrative_count") == 1, doc
    narr = doc["narrative"]
    # 判定依据：叙事路径手上一定有模型全文。
    assert narr["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, narr
    assert narr["model_text_available"] is True
    # 模型原文与词表命中必须自洽：命中了就必须有 gap_blocked_terms。
    raw = doc.get("model_raw_text") or ""
    hits = uw._definite_conclusions(uw._strip_uncertainty_field(raw))
    assert set(hits) == set(doc.get("wordlist_hits_on_raw_text") or []), (
        raw, hits, doc.get("wordlist_hits_on_raw_text"))
    assert set(narr["gap_blocked_terms"] or []) <= set(hits), narr
    # 结论措辞必须与实测一致：没有命中就不得写成“观察到”。
    observed = bool(narr["gap_blocked_terms"]) and GAP_MARK in narr["text"]
    assert doc.get("observed_interception") is observed, doc
    verdict = doc["verdict"]
    if observed:
        assert "机制观察到" in verdict
    else:
        assert "机制未观察到" in verdict or "未观察到" in verdict
        assert "不能" in verdict, verdict
    # 耗时如实记录（正数，秒）。
    assert float(doc.get("run_wall_s") or 0) > 0


# =====================================================================
# 6. 词表：保留「破坏了」+ 已知过拦作为已接受取舍
# =====================================================================

def test_po_huai_le_kept_and_known_overblock_is_accepted_tradeoff():
    """「破坏了」不许被悄悄拿掉；「门锁看起来被破坏了」的过拦是**已接受取舍**。

    第 71 轮复核结论：可行的收紧（把「看起来/似乎/可能」这类自述含糊行按
    已标注不确定剔除）会改变这条已接受的取舍、且需要语义判决，因此不做，
    只登记。这个用例把现状固定下来，防止以后把过拦说成“语义正确”。
    """
    assert "破坏了" in uw._DEFINITE_CONCLUSION_TERMS
    # 行为断言：拦。
    assert set(uw._definite_conclusions("嫌疑人破坏了门锁后进入室内。")) == {
        "破坏了", "进入室内"}
    # 静态状态：不拦。
    assert uw._definite_conclusions("门锁是坏的，门是关上的。") == []
    # 已知过拦：含糊句仍命中（子串匹配，不做语义判决）——**已接受取舍**。
    overblock = uw._definite_conclusions("门锁看起来被破坏了。")
    assert overblock == ["破坏了"], overblock
    # 词表本身没有被本轮的“收紧”动过：仍是 23 个词（不许悄悄增删），
    # 且这一批关键词都在。
    assert len(uw._DEFINITE_CONCLUSION_TERMS) == 23, uw._DEFINITE_CONCLUSION_TERMS
    for term in ("忙碌", "翻找", "破坏了", "拿走了"):
        assert term in uw._DEFINITE_CONCLUSION_TERMS, term


def test_strip_uncertainty_field_does_not_hide_assertions():
    """剔除的是「不确定」整行；不过滤含糊措辞，否则等于做语义判决。"""
    text = NL.join([
        "描述：一个人在夜晚的房屋前忙碌。",
        "不确定：不确定是否有人拿走了包裹。",
    ])
    stripped = uw._strip_uncertainty_field(text)
    assert "拿走了" not in stripped
    assert "忙碌" in stripped          # 描述行里的断言仍在


# =====================================================================
# 7. 结构核查：server 确认路径与 p4 put 的全文传递
# =====================================================================

def test_server_confirm_carries_model_full_text_into_cache():
    src = inspect.getsource(server_mod.WorkbenchState
                            .convergence_confirm_description)
    assert 'payload.get("model_full_text")' in src.replace(
        "_parsed.get", "payload.get") or "model_full_text" in src
    assert 'entry["model_full_text"] = model_full_text' in src
    assert "model_full_text_truncated" in src


def test_habituation_cache_keeps_full_text_only_when_non_empty():
    cache = p4.HabituationCache(max_entries=4, event_db=None)
    key = "k1"
    entry = build_entry(text="t", object_facts=())
    entry["camera_id"] = "cam1"
    entry["model_full_text"] = "  "
    cache.put(key, "t", confirmed=True, extra=entry)
    assert not cache.get(key).get("model_full_text")

    cache2 = p4.HabituationCache(max_entries=4, event_db=None)
    entry2 = build_entry(text="t", object_facts=())
    entry2["camera_id"] = "cam1"
    entry2["model_full_text"] = "模型全文"
    entry2["model_full_text_chars"] = 4
    entry2["model_full_text_truncated"] = False
    cache2.put("k2", "t", confirmed=True, extra=entry2)
    hit = cache2.get("k2")
    assert hit.get("model_full_text") == "模型全文"
    assert hit.get("model_full_text_chars") == 4


def test_bounded_model_text_has_cap_and_marker():
    assert uw.MODEL_FULL_TEXT_MAX_CHARS >= 512
    small = uw._bounded_model_text("x" * (uw.MODEL_FULL_TEXT_MAX_CHARS + 10))
    assert small["model_full_text_truncated"] is True
    assert len(small["model_full_text"]) == uw.MODEL_FULL_TEXT_MAX_CHARS
    assert small["model_full_text_chars"] == uw.MODEL_FULL_TEXT_MAX_CHARS + 10
    assert uw._bounded_model_text("") is None
    assert uw._bounded_model_text(None) is None


def test_main_l3_payload_carries_bounded_full_text(tmp_path):
    """主 L3 写入也要把全文有界副本落库（否则确认入缓存时没东西可带）。"""
    class _P(object):
        stub = True
        model_ref = "stub:p71"

        def understand_frames(self, prompt, frames, frames_meta=None):
            return {"text": NL.join([
                "描述：一个人在夜晚的房屋前。",
                "依据：人正在翻找。",
                "不确定：无。",
            ])}

    db = tmp_path / "main.db"
    event_id = _seed_event(db)
    worker = uw.UnderstandingWorker(str(db), _P(), model_ref="stub:p71")
    worker.block_when_full = True
    worker.start()
    try:
        frame = _frame()
        assert worker.submit(
            event_id, frame, frames=[frame], observed_at=1000.0,
            stage="onset",
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0, "camera_id": "cam1",
                            "run_id": "run1", "facts": ()}],
            detection_drops=2, gated_skips=0) is True
        import time
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if worker.status()["ok"] >= 1 or worker.status()["failed"] >= 1:
                break
            time.sleep(0.01)
    finally:
        worker.close(timeout_s=5)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_full_text"], payload
    assert payload["model_full_text_chars"] >= len(payload["model_full_text"])
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]
