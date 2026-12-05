"""门控状态在「铃铛 / 导出 / 分享」等出口的可见性。

p28 复核：
- 顶栏铃铛映射（store.js loadSummary）只取 text，**丢掉 gate** ->
  候选结论在铃铛里和正式告警长得一样；
- 导出是录像片段（exportClip），不带正文，无需改；
- copyLink / copyDiagnostics 不涉及事件正文。

本文件覆盖铃铛映射与文案，不依赖浏览器。
"""

from __future__ import annotations

import json
import os

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _js(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


# ---- 1. 铃铛映射必须保留 gate ----

def test_store_maps_gate_from_attention():
    """store.js 的通知映射要透传后端给的 gate。"""
    src = _js(os.path.join("scam", "ui", "js", "store.js"))
    assert "gate: item.gate" in src, "铃铛映射必须保留 gate"
    # 映射块里三要素都在
    block = src[src.index("state.notifications ="):
                src.index("state.notifications =") + 900]
    assert "event_id" in block
    assert "text" in block
    assert "gate" in block


def test_topbar_renders_bell_gate_badge():
    """铃铛项要渲染门控徽标。"""
    src = _js(os.path.join("scam", "ui", "js", "components", "topbar.js"))
    assert "bell-gate" in src
    assert "gateNotPublished" in src
    assert "item.gate" in src


def test_bell_badge_only_when_gated_true():
    """只有 gate.gated === true 才画徽标，旧记录/未门控不画。"""
    src = _js(os.path.join("scam", "ui", "js", "components", "topbar.js"))
    idx = src.index("bell-gate")
    window = src[max(0, idx - 400):idx + 200]
    assert "item.gate && item.gate.gated === true" in window


# ---- 2. 端到端：真实关注数据 -> 映射 -> 是否画徽标 ----

class _FakeState:
    pass


def test_attention_rows_drive_bell_badges(tmp_path):
    """真实落库的关注行，经映射后只有门控项会画徽标。"""
    import time
    from scam.event_store import EventStore
    from scam import ui_api

    db = str(tmp_path / "e.db")
    store = EventStore(db)
    now = time.time()

    def make(eid, gated, tag):
        store.open_event(eid, "cam-%s" % tag, "run-1", "obs-1", now + tag)
        payload = {"kind": "scene", "stage": "final", "layer": "l4",
                   "summary": "s", "fusion_status": "partial",
                   "fusion_version_id": "f", "evidence_refs": [],
                   "recording_refs": [], "layers": {}, "evaluation_only": False}
        if gated is not None:
            payload["publish_gated"] = gated
        store.add_description("d:%s" % eid, eid, 1, "vlm", "正文", "low",
                              evidence_refs=[], model_ref="m",
                              fingerprint="fp", t_created=now,
                              payload=payload)
        store.add_notification("n:%s" % eid, eid, "escalation", "正文",
                               dedupe_key="k", t_event=now + tag,
                               created_at=now,
                               payload={"attention": {"attend": True}})

    make("evt-gated", True, 3)
    make("evt-ok", False, 2)
    make("evt-legacy", None, 1)

    from scam.server import WorkbenchState
    state = WorkbenchState(db)
    state.convergence_db = db
    rows = ui_api.attention_events(state, limit=5)
    store.close()

    by_id = {r["event_id"]: r for r in rows}
    assert set(by_id) == {"evt-gated", "evt-ok", "evt-legacy"}

    # 模拟 store.js 的映射
    mapped = {eid: {"event_id": eid, "text": r.get("text"),
                    "gate": r.get("gate") or None}
              for eid, r in by_id.items()}
    would_badge = {eid: bool(m["gate"] and m["gate"].get("gated"))
                   for eid, m in mapped.items()}

    assert would_badge["evt-gated"] is True
    assert would_badge["evt-ok"] is False
    assert would_badge["evt-legacy"] is False, "旧记录不得被误标"


# ---- 3. 导出/分享：不含正文，因此无需门控标记 ----

def test_export_clip_is_recording_not_text():
    """导出的是录像片段，不是正文 -> 不存在“正文被当正式结论”。"""
    src = _js(os.path.join("scam", "ui", "js", "components",
                           "event-detail.js"))
    idx = src.index("exportClip")
    window = src[max(0, idx - 300):idx + 120]
    assert "url" in window or "window.open" in window


def test_copy_diagnostics_payload_has_no_event_text():
    """复制诊断带的是运行态，不含事件正文。"""
    src = _js(os.path.join("scam", "ui", "js", "components", "topbar.js"))
    idx = src.index("copyDiagnostics")
    window = src[idx:idx + 1400]
    assert "cameras" in window
    assert "analysis" not in window
    assert "description" not in window


# ---- 4. 文案与界面一致 ----

def test_gate_copy_strings_exist():
    src = _js(os.path.join("scam", "ui", "js", "copy.js"))
    assert "gateNotPublished: '尚未正式发布'" in src
    assert "不作为正式告警" in src
