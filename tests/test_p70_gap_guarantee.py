# -*- coding: utf-8 -*-
"""第 70 轮验收：把「缺口下确定结论」的拦截从机制做成可独立验收的系统保证。

覆盖（证据等级逐条标注，不允许把桩当真实）：
  1) real_db_sample：只读打开 work/p69-cost-{a,b}.sqlite3（file:...?mode=ro），
     逐项断言事件 43fd512f... 的 v1/v2 payload：gap_blocked_terms、文本尾部的
     缺口声明、payload.layers.l3_gap_note、b 库 v2 的 layer=="l4"；并核对两库
     sha256（不是报告里写错的前缀）。
  2) real_write_isolated_db：驱动生产函数 UnderstandingWorker._run_narrative
     （真实函数、真实 EventStore、隔离库），provider 用桩并显式标注
     stub-provider + real-write：断言落库叙事版本 payload.gap_blocked_terms
     非空、文本被追加缺口声明、payload.gap_guard_basis 如实标 model_full_text。
     叙事需要的证据帧经生产入口 save_event_frame 真实落盘（不直接 insert）。
  3) real_write_isolated_db：_persist_description / _publish_l4 的判定依据
     字段（gap_guard_basis / model_text_available / model_text_chars /
     stored_text_chars）：拿不到模型全文时如实标 stored_text_only；
     L4 第 71 轮起改为三档（model_full_text → l3_text → no_model_text），
     **不再用渲染文本判定**，没有同级文本时 judged=False。
  4) 纯函数：全文判定（依据里的断言也要拦）、uncertainty 字段剔除、
     词表边界（含「破坏了」的论证用例与静态状态对照）、中性放行对照。
  5) 结构核查（AST，生产代码本身）：四条在线写入路径都调用 _guard_under_gap
     且都显式传 model_text、都写判定依据字段。

本模块不写任何受保护文件：样例库只读打开，隔离库在 tmp_path，
证据目录只由外部 pytest 日志落盘。
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from scam import understanding_worker as uw
from scam.convergence_evidence import save_event_frame
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.p3_fusion_runner import render_version
from scam.p3_pipeline import L4Result

NL = chr(10)
GAP_MARK = "因覆盖缺口无法确认"
ROOT = Path(__file__).resolve().parents[1]
SAMPLE_A = ROOT / "work" / "p69-cost-a.sqlite3"
SAMPLE_B = ROOT / "work" / "p69-cost-b.sqlite3"
EVENT = "43fd512f627b65aa41f07869320be6f1"

#: 盘上已核实的两库 sha256（前 8 位与记录一致；这里是完整值，供精确核对）。
SHA_A = "da8f39f82eaa2c2e718cb60d39a6ab7cc6f2c90a2e395959e424124faaebe461"
SHA_B = "d6e2410636ba7f44db65a0a3af4356d85c12bc7eaae25f0e8a870eacdf9da14d"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ro_connect(path):
    """只读连接：file:...?mode=ro。写操作必须被 sqlite 拒绝。"""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _ro_versions(path, event_id=EVENT):
    conn = _ro_connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM description_versions WHERE event_id=?"
            " ORDER BY version", (event_id,)).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _payload(version_row):
    return json.loads(version_row["payload"] or "{}")


def _versions(db, event_id):
    with EventStore(str(db)) as store:
        return [dict(row) for row in store.description_versions(event_id)]


def _gap_note():
    """用生产渲染函数造一份真实缺口提示（与 p69 样本里的文本同源）。"""
    from scam.l1_material import SelectionLedger
    ledger = SelectionLedger()
    ledger.gaps.append({"kind": "detection_gated", "round": 0, "at": 1000.0,
                        "detail": {"count": 1}})
    note = uw._render_gaps_for_prompt(ledger)
    assert note, "生产渲染函数没有产出缺口提示"
    return note


# =====================================================================
# 1. real_db_sample：两个真实库、三个版本、逐项字段断言
# =====================================================================

def test_real_samples_exist_and_hash_matches_record():
    """两库 sha256 必须与记录一致（不是报告里写错的前缀）。"""
    assert SAMPLE_A.is_file(), "真实样本库缺失：%s" % (SAMPLE_A,)
    assert SAMPLE_B.is_file(), "真实样本库缺失：%s" % (SAMPLE_B,)
    sha_a = _sha256(SAMPLE_A)
    sha_b = _sha256(SAMPLE_B)
    assert len(sha_a) == 64 and len(sha_b) == 64
    assert sha_a == SHA_A, "p69-cost-a 的 sha256 已变：%s" % (sha_a,)
    assert sha_b == SHA_B, "p69-cost-b 的 sha256 已变：%s" % (sha_b,)
    # 记录口径：前缀 DA8F39F8… / D6E24106…（大写只是书写习惯）
    assert sha_a[:8].upper() == "DA8F39F8"
    assert sha_b[:8].upper() == "D6E24106"


def test_real_samples_are_read_only():
    """样本库必须是只读打开：任何写操作在连接层被拒绝。"""
    conn = _ro_connect(SAMPLE_A)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM description_versions")
    finally:
        conn.close()
    # 读一遍之后文件字节不变（没有副作用）。
    assert _sha256(SAMPLE_A) == SHA_A


def test_real_sample_a_v1_blocked_terms_and_gap_note():
    """A 库事件 43fd... v1：真实拦截样本（L3 写入路径）。"""
    versions = _ro_versions(SAMPLE_A)
    assert versions, "A 库没有事件 %s 的描述版本" % (EVENT,)
    first = versions[0]
    assert first["version"] == 1
    payload = _payload(first)
    assert payload.get("gap_blocked_terms") == ["忙碌"], (
        "真实样本的拦截词表不符：%r" % (payload.get("gap_blocked_terms"),))
    # 文本被追加缺口声明，且原文保留（最小改写，不是删掉重写）。
    assert first["text"].rstrip().endswith("）"), first["text"][-40:]
    assert GAP_MARK in first["text"], first["text"][-80:]
    assert "本段材料缺 忙碌" in first["text"], first["text"][-80:]
    assert "一个人在夜晚的房屋前忙碌" in first["text"], "原文没有被保留"
    # 缺口提示确实落到了描述记录里（不是只写在进程内）。
    layers = payload.get("layers") or {}
    assert layers.get("l3_gap_note"), "payload.layers.l3_gap_note 为空"
    assert "覆盖缺口" in layers["l3_gap_note"]
    # 这条是 L3 写入路径（不是 L4）。
    assert payload.get("layer") is None
    # 第 70 轮新增字段：真实样本产生于本字段之前，故必须**没有**它——
    # 这条断言把“真实样本证明机制生效”与“证明判定依据”分开。
    assert "gap_guard_basis" not in payload, (
        "真实样本不应带第 70 轮新增字段：%r" % (sorted(payload),))


def test_real_sample_b_v1_matches_a_and_v2_is_l4_path():
    """B 库 v1 与 A 库同形；v2 是 L4 路径的真实写入样本。"""
    versions = _ro_versions(SAMPLE_B)
    assert len(versions) >= 2, ["%r" % (v["version"],) for v in versions]
    v1, v2 = versions[0], versions[1]
    p1, p2 = _payload(v1), _payload(v2)
    assert v1["version"] == 1 and v2["version"] == 2
    # v1：与 A 库同事件同版本，拦截词与缺口声明一致。
    assert p1.get("gap_blocked_terms") == ["忙碌"], p1.get("gap_blocked_terms")
    assert GAP_MARK in v1["text"] and "本段材料缺 忙碌" in v1["text"]
    assert (p1.get("layers") or {}).get("l3_gap_note")
    # v2：L4 终版路径（payload.layer == "l4"），同样被拦。
    assert p2.get("layer") == "l4", p2.get("layer")
    assert p2.get("gap_blocked_terms") == ["忙碌"], p2.get("gap_blocked_terms")
    assert GAP_MARK in v2["text"] and "本段材料缺 忙碌" in v2["text"]
    assert v2["text"].startswith("（材料不全）"), v2["text"][:20]
    # 结构化证据：L4 版本的 layers 里**没有** l3_gap_note——说明当时 L4 的
    # 判定不是拿 L3 的缺口提示/模型全文做的，而是拿自己渲染出来的文本做的。
    # 这正是第 70 轮要给 L4 路径补上判定依据字段的直接原因。
    assert "l3_gap_note" not in (p2.get("layers") or {}), (
        "L4 样本居然带 l3_gap_note，与核查结论不符：%r"
        % (sorted((p2.get("layers") or {})),))


# =====================================================================
# 2. L4 渲染文本的结构化证据：依据段不丢、gap 条目丢
# =====================================================================

def test_l4_render_keeps_l3_text_including_basis_but_drops_gap_items():
    """render_version 只保留条目 text：L3 正文（含「依据」）逐字保留，
    但 gap/conflict 条目被丢弃——所以渲染文本**不能**当模型全文用。"""
    l3_text = ("描述：一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。"
               + NL + "依据：画面中可见一个人在房屋前忙碌，背景中有一辆红色汽车。")
    version = SimpleNamespace(status="partial", items=[
        SimpleNamespace(kind="observation", text=l3_text,
                        certainty="model_inferred"),
        SimpleNamespace(kind="gap", text="模型未确认：是否有人拿走了包裹",
                        certainty="unknown"),
        SimpleNamespace(kind="conflict", text="冲突保留：人数描述不一致",
                        certainty="unknown"),
    ])
    text = render_version(version)
    assert text, "L4 渲染没有产出正文"
    # 依据段确实进正文（这是“同级判定”可以部分成立的唯一依据）。
    assert "依据：" in text, text
    assert "一个人在房屋前忙碌" in text, text
    # gap/conflict 条目被丢弃（模型未确认字段因此丢失）。
    assert "模型未确认" not in text, text
    assert "拿走了" not in text, text
    assert "冲突保留" not in text, text
    # 结论（写进断言，避免只写在报告里）：渲染文本 ≠ 模型全文。
    assert "忙碌" in text and "拿走了" not in text

# =====================================================================
# 3. real_write_isolated_db：_persist_description / _publish_l4 的判定依据
# =====================================================================

def _seed_event(db, at=1000.0, camera="cam1", run="run1"):
    with EventStore(str(db)) as store:
        decisions = EventProjector(store).observe(Observation.build(
            camera_id=camera, run_id=run, kind="motion",
            observed_at=at, frame_id="f1"))
        event_id = [d.event_id for d in decisions if d.action == "opened"][-1]
        store.conn.commit()
    return event_id


def _frame():
    # 大于 MIN_FRAME_PIXELS：避免被 submit 当成低分辨率拒收。
    return np.full((360, 640, 3), 40, np.uint8)


def _worker(db):
    """构造生产状态的 worker：把 _understand 每轮会重置的字段显式置好。

    这些字段在生产里由 _understand 在每次处理前重置（不是 __init__ 的
    职责）。直接调用 _persist_description / _publish_l4 时要先复现这份
    状态，否则测的是“没初始化就调用”的假故障，不是真实路径。
    """
    worker = uw.UnderstandingWorker(str(db), None, model_ref="stub:p70")
    worker._last_gap_note = _gap_note()
    worker._last_l3_reuse = None
    worker._last_l3_cost = None
    worker._last_layer_timings = None
    worker._last_l3_fingerprint = None
    worker._last_request_manifest = None
    worker._last_model_output = None
    worker._last_model_output_event = None
    return worker


def test_persist_description_records_stored_text_only_when_no_model_text(tmp_path):
    """习惯化早退路径手上没有模型全文：必须如实标 stored_text_only。"""
    db = tmp_path / "persist.db"
    event_id = _seed_event(db)
    text = "一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。"
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            text, [_frame()], ())
    versions = _versions(db, event_id)
    assert len(versions) == 1, versions
    payload = _payload(versions[0])
    assert payload["gap_blocked_terms"] == ["忙碌"], payload["gap_blocked_terms"]
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED, payload["gap_guard_basis"]
    assert payload["model_text_available"] is False
    assert payload["model_text_chars"] == 0
    assert payload["stored_text_chars"] == len(text), payload["stored_text_chars"]
    assert GAP_MARK in versions[0]["text"], versions[0]["text"]
    # 中性描述在同一路径下不得被改写（对照）。
    # 换相机：同一相机上仍开着的事件会把新观察并进去，不会开新事件。
    event_id2 = _seed_event(db, at=2000.0, camera="cam2", run="run2")
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._persist_description(
            store, event_id2, {"stage": "onset", "evidence_refs": ()},
            "一个人站在门口，背景有灯光。", [_frame()], ())
    neutral = _versions(db, event_id2)[0]
    assert _payload(neutral)["gap_blocked_terms"] == []
    assert GAP_MARK not in neutral["text"]


def test_persist_description_uses_same_event_model_text(tmp_path):
    """同一事件上一轮已拿到模型全文时，按全文判定并标 model_full_text。"""
    db = tmp_path / "persist_full.db"
    event_id = _seed_event(db)
    model_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "依据：人正在翻找。",
        "不确定：无。",
    ])
    # 落库文本里看不到断言（模拟结构化抽取把「依据」整行丢掉）。
    stored_text = "一个人在夜晚的房屋前。"
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._last_model_output = {"text": model_text}
        worker._last_model_output_event = event_id
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            stored_text, [_frame()], ())
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["model_text_chars"] == len(model_text)
    assert payload["gap_blocked_terms"] == ["翻找"], (
        "依据里的断言没有在全文上被拦住：%r" % (payload["gap_blocked_terms"],))


def test_persist_description_ignores_other_events_model_text(tmp_path):
    """跨事件的模型全文不得复用（否则就是错配，不是全文判定）。"""
    db = tmp_path / "persist_cross.db"
    event_id = _seed_event(db)
    other_event = _seed_event(db, at=3000.0, run="run2")
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._last_model_output = {"text": "依据：人正在翻找。"}
        worker._last_model_output_event = other_event
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            "一个人在夜晚的房屋前。", [_frame()], ())
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_STORED, payload
    assert payload["model_text_available"] is False
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]


def test_publish_l4_marks_no_model_text_and_does_not_judge(tmp_path):
    """L4 终版：既无同事件全文、也无 L3 文本时**不做判定**（第 71 轮）。

    契约变更（第 71 轮）：L4 绝不用渲染文本判定——render_version 会丢掉
    gap/conflict 条目，拿它判等于用自己拼的视图冒充同级判定。此时
    payload 如实写 gap_guard_basis=no_model_text、judged=False、
    gap_blocked_terms=[]，并在开放项里登记“该次 L4 没有同级判定”。
    """
    db = tmp_path / "l4.db"
    event_id = _seed_event(db)
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(
            text="（材料不全）描述：一个人在夜晚的房屋前忙碌。",
            summary="L1 交接 1 帧", status="partial", version_id="v-x")
        worker._publish_l4(store, event, event_id, result, None)
    versions = _versions(db, event_id)
    assert len(versions) == 1, versions
    payload = _payload(versions[0])
    assert payload["layer"] == "l4"
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_NO_MODEL_TEXT, payload["gap_guard_basis"]
    assert payload["model_text_available"] is False
    assert payload["judged"] is False, payload
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]
    # 没判定不等于改动模型视图：文本原样保留。
    assert versions[0]["text"] == "（材料不全）描述：一个人在夜晚的房屋前忙碌。"
    assert GAP_MARK not in versions[0]["text"]


def test_publish_l4_uses_l3_text_when_full_text_missing(tmp_path):
    """第 71 轮：同事件全文拿不到时，退到 result.layers['l3']['text'] 判定。

    L3 文本含「依据」段，且不是 render_version 拼的视图；用它判定比用渲染
    文本更接近同级，但仍要如实标 l3_text（不是 model_full_text）。
    """
    db = tmp_path / "l4_l3text.db"
    event_id = _seed_event(db)
    l3_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "依据：人正在翻找。",
    ])
    with EventStore(str(db)) as store:
        worker = _worker(db)
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前。",
                          summary="s", status="partial", version_id="v-z",
                          layers={"l3": {"text": l3_text}})
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_L3_TEXT, payload
    assert payload["model_text_available"] is True
    assert payload["judged"] is True, payload
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]


def test_publish_l4_prefers_same_event_model_text(tmp_path):
    """L4 有本事件模型全文时按全文判（依据里的断言也拦），标 model_full_text。"""
    db = tmp_path / "l4_full.db"
    event_id = _seed_event(db)
    model_text = NL.join(["描述：一个人在夜晚的房屋前。", "依据：人正在翻找。"])
    with EventStore(str(db)) as store:
        worker = _worker(db)
        worker._last_model_output = {"text": model_text}
        worker._last_model_output_event = event_id
        event = store.get_event(event_id)
        result = L4Result(text="（材料不全）描述：一个人在夜晚的房屋前。",
                          summary="s", status="partial", version_id="v-y")
        worker._publish_l4(store, event, event_id, result, None)
    payload = _payload(_versions(db, event_id)[0])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["gap_blocked_terms"] == ["翻找"], payload["gap_blocked_terms"]


# =====================================================================
# 4. 叙事路径：真实生产写入（stub-provider + real-write）
# =====================================================================

class _NarrativeProvider:
    """桩 provider（stub-provider）。只证明写入机制，不证明模型质量。"""

    stub = True

    def __init__(self, text):
        self.text = text
        self.prompts = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.prompts.append(prompt)
        return {"text": self.text}


def _narrate(db, provider, event_id, note):
    worker = uw.UnderstandingWorker(str(db), provider, model_ref="stub:p70")
    worker._last_gap_note = note
    with EventStore(str(db)) as store:
        return worker._run_narrative(store, event_id)


def test_run_narrative_real_write_blocks_under_gap(tmp_path):
    """真实 _run_narrative + 真实 EventStore 写入：缺口下叙事被拦并落库。

    证据等级：stub-provider（模型输出是桩）+ real-write（写入走生产函数、
    真实隔离库、真实 add_description）；不是真实模型质量证据。
    """
    db = tmp_path / "narr.db"
    event_id = _seed_event(db)
    frame = _frame()
    note = _gap_note()
    # 叙事需要 _stored_frame：按生产方式真实落一帧证据（save_event_frame，
    # 与 nvr_runtime._save_evidence 同一条生产入口），不直接 insert。
    with EventStore(str(db)) as store:
        evidence_id, error = save_event_frame(
            store.path, "cam1", event_id, frame,
            observed_at=1000.0, store=store)
        assert error is None, error
        assert evidence_id and evidence_id.startswith("frame:"), evidence_id
        store.merge_event_payload(event_id,
                                 {"best_frame_evidence_id": evidence_id})
        worker = _worker(db)
        worker._persist_description(
            store, event_id,
            {"stage": "onset", "evidence_refs": (evidence_id,)},
            "一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。", [frame], ())
        store.close_event(event_id, 1005.0, "run_end")
    provider = _NarrativeProvider(NL.join([
        "依据：画面里一个人在房屋前忙碌。",
        "推断：他可能正在搬运货物。",
        "不确定：看不清具体动作。",
    ]))
    assert _narrate(db, provider, event_id, note) is True, "叙事没有入库"
    assert provider.prompts, "桩 provider 没有被调用（叙事流程没跑到）"
    versions = _versions(db, event_id)
    narrative_rows = [v for v in versions
                      if _payload(v).get("layer") == "narrative"]
    assert len(narrative_rows) == 1, [v["version"] for v in versions]
    row = narrative_rows[0]
    payload = _payload(row)
    assert payload["gap_blocked_terms"], (
        "叙事版本没有被拦（gap_blocked_terms 为空）：%r" % (payload,))
    assert "忙碌" in payload["gap_blocked_terms"], payload["gap_blocked_terms"]
    assert GAP_MARK in row["text"], row["text"]
    assert "依据：画面里一个人在房屋前忙碌。" in row["text"], row["text"]
    # 依据字段：叙事路径手上一定有模型全文。
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["model_text_chars"] == len(provider.text)
    # 叙事本身的三段契约仍然成立（被拦不等于被改写）。
    assert payload["inference"] is True
    assert payload["basis"] and payload["inference_text"] and payload["unknown"]


def test_run_narrative_neutral_release_control(tmp_path):
    """对照：缺口下中性叙事不得被改写（避免“一律拦”的过度拦截）。"""
    db = tmp_path / "narr_neutral.db"
    event_id = _seed_event(db)
    frame = _frame()
    note = _gap_note()
    with EventStore(str(db)) as store:
        evidence_id, error = save_event_frame(
            store.path, "cam1", event_id, frame,
            observed_at=1000.0, store=store)
        assert error is None, error
        worker = _worker(db)
        worker._persist_description(
            store, event_id,
            {"stage": "onset", "evidence_refs": (evidence_id,)},
            "一个人站在门口。", [frame], ())
        store.close_event(event_id, 1005.0, "run_end")
    provider = _NarrativeProvider(NL.join([
        "依据：画面里一个人在门口。",
        "推断：无法判断接下来会发生什么。",
        "不确定：看不清细节。",
    ]))
    assert _narrate(db, provider, event_id, note) is True
    row = [v for v in _versions(db, event_id)
           if _payload(v).get("layer") == "narrative"][0]
    assert _payload(row)["gap_blocked_terms"] == [], _payload(row)["gap_blocked_terms"]
    assert GAP_MARK not in row["text"], row["text"]


# =====================================================================
# 5. 纯函数：全文判定 / uncertainty 剔除 / 词表边界（含「破坏了」论证）
# =====================================================================

def test_full_text_judgement_catches_assertion_inside_basis():
    """抽取后的 description 里看不见断言，但依据里有 → 必须拦。"""
    model_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "对象：人，看不清",
        "依据：人正在翻找",
        "不确定：无。",
    ])
    extracted = "一个人在夜晚的房屋前。"
    assert uw._definite_conclusions(extracted) == []
    assert uw._definite_in_model_output(model_text, extracted) == ["翻找"]
    blocked, terms = uw._guard_under_gap(extracted, "【缺口】x",
                                        model_text=model_text)
    assert terms == ["翻找"], terms
    assert GAP_MARK in blocked


def test_uncertainty_field_is_stripped_before_judging():
    """模型在「不确定」字段自报含糊时不算确定结论（避免误拦）。"""
    model_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "不确定：不确定是否有人拿走了东西。",
    ])
    stripped = uw._strip_uncertainty_field(model_text)
    assert "拿走了" not in stripped
    assert uw._definite_in_model_output(model_text, "一个人在夜晚的房屋前。") == []
    blocked, terms = uw._guard_under_gap("一个人在夜晚的房屋前。", "【缺口】x",
                                        model_text=model_text)
    assert terms == [], terms
    assert GAP_MARK not in blocked


@pytest.mark.parametrize("text,expect", [
    # 真实样本原文（p69-cost-b 事件 43fd... v1，有 detection_gated、当时未拦）。
    ("一个人在夜晚的房屋前忙碌，背景中有一辆红色汽车。", ["忙碌"]),
    ("一个人从门口拿走了包裹。", ["拿走了"]),
    ("嫌疑犯撬开窗户。", ["撬开"]),
    ("有人推开门进入室内。", ["推开门", "进入室内"]),
    # 「破坏了」论证：行为断言（已发生动作+对象）→ 拦。
    ("嫌疑人破坏了门锁后进入室内。", ["破坏了", "进入室内"]),
    ("门锁被人破坏了。", ["破坏了"]),
    # 静态状态：不是断言，不得拦（与「破坏了」的区别写在这里）。
    ("门是关上的。", []),
    ("门锁是坏的，门是关上的。", []),
    ("一扇红色的门。", []),
    ("背景中有一辆红色汽车。", []),
    ("一个人在夜晚的住宅前，似乎在进行某种活动。", []),
    ("门口看不清，只有一团黑影。", []),
    ("画面中检测到目标。", []),
])
def test_term_table_on_real_sentences(text, expect):
    """真实句子上的词表边界：动作/行为断言收，静态状态与含糊措辞不收。

    命中顺序按词表定义顺序，不是文本出现顺序——这里只比较集合。
    """
    assert set(uw._definite_conclusions(text)) == set(expect), (
        text, uw._definite_conclusions(text))


def test_po_huai_le_is_behaviour_assertion_not_static_state():
    """「破坏了」必须留在词表里：撤回它等于放过缺口下的破坏断言。

    论证落在断言上（不只写在报告里）：
      - 行为断言句命中「破坏了」；
      - 只描述当前状态的句子（坏/关上）不命中；
      - 明确标注的含糊句仍会命中——这是**已知过拦**，如实固定下来，
        不允许以后把它悄悄说成“语义正确”。
    """
    assert "破坏了" in uw._DEFINITE_CONCLUSION_TERMS
    # 命中顺序按词表定义顺序，不按文本顺序：这里比较集合。
    assert set(uw._definite_conclusions("嫌疑人破坏了门锁后进入室内。")) == {
        "破坏了", "进入室内"}
    assert uw._definite_conclusions("门锁是坏的，门是关上的。") == []
    assert uw._definite_conclusions("一扇红色的门，门是开着的。") == []
    # 已知过拦（子串匹配，不做语义判决）：含糊句也会命中。
    assert uw._definite_conclusions("门锁看起来被破坏了。") == ["破坏了"]


def test_neutral_description_released_under_gap():
    """中性描述在有缺口时不得被改写（主契约的反向对照）。"""
    for text in ("一个人站在门口，背景有灯光。",
                 "画面中有一辆白色轿车停在路边。",
                 "一个人在夜晚的房屋前弯腰，背景有灯光和车辆。"):
        blocked, terms = uw._guard_under_gap(text, "【缺口】x")
        assert terms == [], (text, terms)
        assert blocked == text, "中性描述被改写了：%r" % (blocked,)


# =====================================================================
# 6. 结构核查：四条在线写入路径都传 model_text 且都写判定依据
# =====================================================================

WANT_PATHS = ("_understand", "_persist_description", "_publish_l4",
              "_run_narrative")


def _path_sources():
    src = inspect.getsource(uw)
    tree = ast.parse(src)
    lines = src.splitlines()
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in WANT_PATHS:
                found[node.name] = NL.join(
                    lines[node.lineno - 1:(node.end_lineno or node.lineno)])
    return src, found


def test_all_four_write_paths_call_the_guard():
    """生产代码结构：四条在线写入路径都必须调用同一个拦截入口。"""
    src, found = _path_sources()
    missing = [name for name in WANT_PATHS if name not in found]
    assert not missing, "缺少写入路径函数：%r" % (missing,)
    unguarded = [name for name in WANT_PATHS
                 if "_guard_under_gap(" not in found[name]]
    assert not unguarded, "这些写入路径没有接入缺口拦截：%r" % (unguarded,)
    # 拦截入口本身必须接受并透传 model_text（第 70 轮的贯通点）。
    assert "def _guard_under_gap(text, gap_note, *, model_text=None)" in src
    assert "model_text=model_text" in src


def test_all_four_write_paths_pass_model_text_explicitly():
    """四条路径都必须显式给判定文本（不能只传 text 就宣称同级判定）。"""
    _src, found = _path_sources()
    bad = [name for name in WANT_PATHS if "model_text=" not in found[name]]
    assert not bad, "这些写入路径没有把判定文本传给拦截入口：%r" % (bad,)


def test_all_four_write_paths_record_guard_basis():
    """判定依据（gap_guard_basis / model_text_available）必须落进 payload。"""
    _src, found = _path_sources()
    missing = [name for name in WANT_PATHS
               if "_gap_guard_basis(" not in found[name]]
    assert not missing, "这些路径没写判定依据：%r" % (missing,)
    # 写进 payload 的键名必须与 _gap_guard_basis 的返回一致。
    sample = uw._gap_guard_basis("", "abc")
    assert set(sample) == {"gap_guard_basis", "model_text_available",
                          "model_text_chars", "stored_text_chars"}
    assert sample["gap_guard_basis"] == uw.GAP_BASIS_STORED
    assert sample["model_text_available"] is False
    full = uw._gap_guard_basis("模型全文", "abc", source=uw.GAP_BASIS_MODEL_FULL)
    assert full["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL
    assert full["model_text_chars"] == 4
    assert full["stored_text_chars"] == 3


def test_payload_basis_labels_are_distinct():
    """判定依据标签必须互不相同（否则读库无法区分证据等级）。"""
    labels = (uw.GAP_BASIS_MODEL_FULL, uw.GAP_BASIS_L3_TEXT,
              uw.GAP_BASIS_L4_RENDER, uw.GAP_BASIS_STORED,
              uw.GAP_BASIS_NOT_CHECKED,
              # 第 71 轮：L4 没有任何同级文本 → 不判定。
              uw.GAP_BASIS_NO_MODEL_TEXT)
    assert len(set(labels)) == 6, labels


def test_offline_batch_tools_remain_out_of_scope():
    """离线工具（历史导入/重算）不是在线理解写入路径——如实标注不冒充。"""
    for rel in ("scam/history_import.py", "scam/recompute.py"):
        path = ROOT / rel
        assert path.is_file(), rel
        content = path.read_text(encoding="utf-8")
        assert "add_description(" in content, rel
        assert "_guard_under_gap" not in content, rel


# =====================================================================
# 3b. 主 L3 路径（_understand）：真实写入 + 全文判定依据
# =====================================================================

class _FullTextProvider:
    """桩 provider（stub-provider）：返回带「依据」的模型全文。"""

    stub = True

    def __init__(self, text):
        self.text = text
        self.prompts = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.prompts.append(prompt)
        return {"text": self.text}


def test_main_l3_path_records_model_full_text_basis(tmp_path):
    """主 L3 写入（_understand）必须标 model_full_text，且依据里的断言被拦。

    证据等级：stub-provider + real-write（真实 worker.submit → 真实落库）。
    这里不验证模型质量，只验证“判定用的是全文、且依据落库”。
    """
    db = tmp_path / "main_l3.db"
    event_id = _seed_event(db)
    model_text = NL.join([
        "描述：一个人在夜晚的房屋前。",
        "对象：人，看不清",
        "关注：不确定",
        "等级：无",
        "类别：无",
        "依据：人正在翻找。",
        "不确定：无。",
    ])
    provider = _FullTextProvider(model_text)
    worker = uw.UnderstandingWorker(str(db), provider, model_ref="stub:p70")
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
            detection_drops=2) is True
        deadline = __import__("time").monotonic() + 20.0
        while __import__("time").monotonic() < deadline:
            if worker.status()["ok"] >= 1 or worker.status()["failed"] >= 1:
                break
            __import__("time").sleep(0.01)
        assert worker.status()["ok"] >= 1, worker.status()
    finally:
        worker.close(timeout_s=5)
    versions = _versions(db, event_id)
    assert versions, "主 L3 路径没有落库"
    payload = _payload(versions[-1])
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL, payload
    assert payload["model_text_available"] is True
    assert payload["model_text_chars"] == len(model_text)
    assert payload["gap_blocked_terms"] == ["翻找"], (
        "依据里的断言没有被全文判定拦住：%r" % (payload["gap_blocked_terms"],))
    assert GAP_MARK in versions[-1]["text"]


def test_no_gap_marks_not_checked_instead_of_full_text():
    """没有缺口时不得写“全文看过没命中”：如实标 not_checked_no_gap。"""
    sample = uw._gap_guard_basis("模型全文", "一句话", gap_note="")
    assert sample["gap_guard_basis"] == uw.GAP_BASIS_NOT_CHECKED, sample
    # gap_note=None 表示调用方另有来源，不做这项覆盖（保持原语义）。
    passthrough = uw._gap_guard_basis("模型全文", "一句话")
    assert passthrough["gap_guard_basis"] == uw.GAP_BASIS_MODEL_FULL


def test_persist_description_without_gap_records_not_checked(tmp_path):
    """真实落库：无缺口时 payload 标 not_checked_no_gap 且不改写文本。"""
    db = tmp_path / "persist_nogap.db"
    event_id = _seed_event(db)
    text = "一个人在夜晚的房屋前忙碌。"
    with EventStore(str(db)) as store:
        worker = uw.UnderstandingWorker(str(db), None, model_ref="stub:p70")
        worker._last_l3_reuse = None
        worker._last_l3_cost = None
        worker._last_layer_timings = None
        worker._last_l3_fingerprint = None
        worker._last_model_output = None
        worker._last_model_output_event = None
        worker._last_gap_note = None  # 没有缺口
        worker._persist_description(
            store, event_id, {"stage": "onset", "evidence_refs": ()},
            text, [_frame()], ())
    row = _versions(db, event_id)[0]
    payload = _payload(row)
    assert payload["gap_guard_basis"] == uw.GAP_BASIS_NOT_CHECKED, payload
    assert payload["gap_blocked_terms"] == [], payload["gap_blocked_terms"]
    assert GAP_MARK not in row["text"], row["text"]
    assert row["text"] == text
