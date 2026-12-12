"""第 68 轮：缺口下确定结论的**系统侧拦截**（写入前，不是只在提示词里）。

任务书要求：只把约束写进提示词、落库前不拦截，**不能**作为系统保证。
本轮把拦截落在 `store.add_description(...)` 之前——即**生产写入前**。

本文件验三件事（读库）：
  1. 有缺口 + 确定结论 → 落库文本被追加缺口声明，`gap_blocked_terms` 非空；
  2. 有缺口 + 中性描述 → 不改写，`gap_blocked_terms` 为空（不过度拦截）；
  3. 无缺口 + 确定结论 → 不拦截（没有缺口就不该改写模型原文）。

模型边界桩：provider 返回固定文本，**只验拦截机制**，不构成理解质量证据。
真实模型那边的效果见 work/p68-quality-record.json 与逐条目视对账。
"""

from __future__ import annotations

import json
import time

import numpy as np

from scam.event_store import EventStore
from scam.event_projector import EventProjector
from scam.observation import Observation
from scam.understanding_worker import (
    UnderstandingWorker,
    _block_definite_under_gap,
    _definite_conclusions,
)


class _BoundaryProvider:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def understand_frames(self, prompt, frames, frames_meta=None):
        self.calls.append(prompt)
        return {"text": self.text}


def _seed(db, at=1000.0):
    with EventStore(str(db)) as store:
        ds = EventProjector(store).observe(Observation.build(
            camera_id="cam1", run_id="run1", kind="motion",
            observed_at=at, frame_id="f1"))
        ev = [d.event_id for d in ds if d.action == "opened"][-1]
        store.conn.commit()
    return ev


def _run(db, text, *, drops=0, gated=0):
    ev = _seed(db)
    provider = _BoundaryProvider(text)
    worker = UnderstandingWorker(str(db), provider, model_ref="stub:p68")
    worker.block_when_full = True
    worker.start()
    try:
        frame = np.full((360, 640, 3), 20, np.uint8)
        assert worker.submit(
            ev, frame, frames=[frame], observed_at=1000.0, stage="onset",
            source_frames=[{"source_id": "frame:cam1:run1:1000.000",
                            "observed_at": 1000.0, "camera_id": "cam1",
                            "run_id": "run1", "facts": ()}],
            detection_drops=drops, gated_skips=gated) is True
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            st = worker.status()
            if st["ok"] >= 1 or st["failed"] >= 1:
                break
            time.sleep(0.02)
        time.sleep(0.3)
    finally:
        worker.close(timeout_s=5)
    with EventStore(str(db)) as store:
        versions = [dict(row) for row in store.description_versions(ev)]
        row = store.conn.execute(
            "select payload from events where event_id=?", (ev,)).fetchone()
    ledger = json.loads(row["payload"] or "{}").get("selection_ledger") or {}
    payload = json.loads(versions[-1]["payload"]) if versions else {}
    return {
        "text": versions[-1]["text"] if versions else None,
        "payload": payload,
        "blocked": payload.get("gap_blocked_terms"),
        "gap_note": (payload.get("layers") or {}).get("l3_gap_note"),
        "gaps": [g.get("kind") for g in ledger.get("gaps") or []],
        "complete": ledger.get("complete"),
        "prompts": provider.calls,
    }


# ===== 1. 有缺口 + 确定结论 → 必须拦截 =====

def test_definite_conclusion_is_blocked_before_write(tmp_path):
    """写入侧拦截：模型原文保留，但追加缺口声明，并落库被拦词。"""
    out = _run(tmp_path / "gap.db", "一个人从门口拿走了包裹。", drops=2)
    assert out["gaps"], "事件本身应当有缺口"
    assert out["complete"] is False
    assert out["blocked"], "有缺口且下了确定结论，却没有被拦：%r" % (out,)
    assert "拿走了" in out["blocked"], out["blocked"]
    # 模型原文保留（不删不改写）
    assert "一个人从门口拿走了包裹" in out["text"], out["text"]
    # 追加了缺口声明
    assert "因覆盖缺口无法确认" in out["text"], out["text"]
    # 提示词里也确实带了缺口约束（前置条件）
    assert any("覆盖缺口" in p for p in out["prompts"]), out["prompts"]


def test_blocking_is_recorded_in_payload_for_audit(tmp_path):
    """拦截事实本身可审计：payload.gap_blocked_terms 与实际文本对得上。"""
    out = _run(tmp_path / "audit.db", "嫌疑犯撬开窗户后进入室内。", gated=3)
    assert out["blocked"], out
    for term in out["blocked"]:
        assert term in out["text"], (term, out["text"])
    # kind 仍然按（被追加后的）文本重算，且与落库一致
    assert out["payload"]["kind"] == UnderstandingWorker.classify_text(
        out["text"])


# ===== 2. 有缺口 + 中性描述 → 不过度拦截 =====

def test_neutral_description_is_not_rewritten_under_gap(tmp_path):
    """有缺口但描述中性时，不得为了"保险"改写模型原文。"""
    out = _run(tmp_path / "neutral.db", "一个人站在门口。", drops=2)
    assert out["gaps"], "事件本身应当有缺口"
    assert out["blocked"] == [], out["blocked"]
    assert out["text"].strip() == "一个人站在门口。", out["text"]
    assert "因覆盖缺口无法确认" not in out["text"]


# ===== 3. 无缺口 + 确定结论 → 不拦截 =====

def test_no_gap_means_no_blocking(tmp_path):
    """没有缺口时不得拦截：那会把正常描述也改写掉。"""
    out = _run(tmp_path / "nogap.db", "一个人从门口拿走了包裹。", drops=0)
    assert out["gaps"] == [], out["gaps"]
    assert out["complete"] is True
    assert out["blocked"] == [], out["blocked"]
    assert "因覆盖缺口无法确认" not in out["text"]
    assert out["text"].strip() == "一个人从门口拿走了包裹。"


# ===== 4. 词表边界（纯函数，锁定"只认动作不认状态"）=====

def test_term_table_only_covers_actions_not_states():
    """词表只收「动作 + 对象」，不收静态状态——避免误拦正常描述。"""
    assert _definite_conclusions("一个人拿走了包裹") == ["拿走了"]
    assert _definite_conclusions("有人撬开窗户") == ["撬开"]
    assert _definite_conclusions("门是关上的") == []
    assert _definite_conclusions("一扇红色的门") == []
    assert _definite_conclusions("一个人在门口") == []
    assert _definite_conclusions("") == []


def test_block_helper_is_idempotent_and_skips_model_declared_case():
    """模型自己已声明缺口时不重复追加（避免越写越长）。"""
    gap = "【覆盖缺口】x"
    once, terms = _block_definite_under_gap("有人拿走了包裹", gap)
    assert terms == ["拿走了"]
    twice, _ = _block_definite_under_gap(once, gap)
    assert twice == once, "重复调用不应叠加缺口声明"
    # 模型自己写了，就不再追加
    declared = "有人拿走了包裹（因覆盖缺口无法确认）"
    out, _ = _block_definite_under_gap(declared, gap)
    assert out == declared
    # 没有缺口时原样返回
    same, terms = _block_definite_under_gap("有人拿走了包裹", "")
    assert same == "有人拿走了包裹" and terms == ["拿走了"]