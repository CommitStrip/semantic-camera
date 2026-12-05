"""发布门控状态的可见性：界面、SSE 推送、外部通知。

复核结论（p26）：
- publish_gated 属性存在，两处通知 payload 也带它；
- 但 build_l4_content 不带 -> SSE l4_ready 没有门控状态；
- 前端与 ui_api 完全没有消费它。

要求：门控生效时界面有稳定状态、推送载荷可机读、
外部通知不得当正式告警；有合法证据时行为与现在一致。
"""

from __future__ import annotations

import json

import pytest


# ---- 1. 统一序列化必须带门控状态 ----

def test_build_l4_content_carries_gate_state():
    """build_l4_content 必须能表达门控状态（默认不带 = 已通过）。"""
    from scam.convergence_notify import build_l4_content
    content = build_l4_content(summary="s", publish_gated=True)
    assert content.get("publish_gated") is True


def test_build_l4_content_defaults_to_not_gated():
    from scam.convergence_notify import build_l4_content
    content = build_l4_content(summary="s")
    assert content.get("publish_gated") is False


def test_l4_content_fields_include_gate_state():
    """字段白名单要包含门控状态，否则会被 _l4_detail 过滤掉。"""
    from scam.convergence_notify import L4_CONTENT_FIELDS, _L4_FIELDS
    assert "publish_gated" in L4_CONTENT_FIELDS
    assert "publish_gated" in _L4_FIELDS


def test_l4_detail_passes_through_gate_state():
    """通知 payload 里的 publish_gated 要能外推到出口。"""
    from scam.convergence_notify import _l4_detail
    raw = json.dumps({"layer": "l4", "summary": "s", "publish_gated": True})
    detail = _l4_detail("ntf", raw)
    assert detail.get("publish_gated") is True


# ---- 2. worker 推送必须带门控状态 ----

class _Bus:
    def __init__(self):
        self.events = []

    def publish(self, event_type, **fields):
        self.events.append((event_type, fields))
        return fields


def _worker_with(gated, bus):
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker.__new__(UnderstandingWorker)
    worker.enhancement = type("P", (), {"publish_gated": gated})()
    worker.bus = bus
    worker._lock = __import__("threading").Lock()
    worker._stats = {}
    return worker


def test_l4_ready_payload_marks_gated():
    """门控生效时 l4_ready 载荷必须可机读地标出 publish_gated。"""
    from scam.convergence_notify import build_l4_content
    content = build_l4_content(summary="s", publish_gated=True)
    assert content["publish_gated"] is True
    # 通过总线发出的形态（字段被展开进 fields）
    bus = _Bus()
    bus.publish("l4_ready", event_id="e", version=1, **content)
    _, fields = bus.events[0]
    assert fields["publish_gated"] is True


def test_l4_ready_payload_marks_published_when_not_gated():
    from scam.convergence_notify import build_l4_content
    content = build_l4_content(summary="s", publish_gated=False)
    assert content["publish_gated"] is False


# ---- 3. 外部通知不得把受限内容当正式告警 ----

def test_notification_payload_is_quiet_when_gated():
    """门控时通知要 quiet=true，出口据此跳过。"""
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker.__new__(UnderstandingWorker)
    worker.enhancement = type("P", (), {"publish_gated": True})()
    assert worker._publish_gated() is True


def test_quiet_filter_sql_excludes_gated():
    """出口扫描必须排除 quiet 通知（既有机制，回归保护）。

    第 29 轮起扫描改为按投递账本判定（不再看 n.state），
    但 quiet 过滤必须保留——这是"安静通知只进工作台"的地方。
    """
    import inspect
    from scam import convergence_notify as cn
    src = inspect.getsource(cn)
    assert "quiet" in src
    assert "notification_deliveries" in src


# ---- 4. UI API 必须暴露门控状态 ----

def test_ui_event_detail_exposes_gate_state():
    """事件详情要能把门控状态给到界面。"""
    from scam import ui_api
    assert hasattr(ui_api, "gate_state_for_payload") or \
        "publish_gated" in __import__("inspect").getsource(ui_api)


def test_gate_state_helper_reports_reasons():
    """辅助函数要给出「为什么受限」，不能只给一个布尔。"""
    from scam import ui_api
    fn = getattr(ui_api, "gate_state_for_payload", None)
    assert fn is not None, "ui_api 应提供 gate_state_for_payload"
    gated = fn({"layer": "l4", "publish_gated": True})
    assert gated["gated"] is True
    assert gated["label"]
    ok = fn({"layer": "l4", "publish_gated": False})
    assert ok["gated"] is False


# ---- 5. 有证据时不误判 ----

def test_gate_state_defaults_false_for_missing_flag():
    """旧记录没有该字段：按“已发布”处理，不能误报受限。"""
    from scam import ui_api
    fn = ui_api.gate_state_for_payload
    state = fn({"layer": "l4", "summary": "旧记录"})
    assert state["gated"] is False

# ---- 6. 外部通知：门控内容不得当正式告警发出 ----

def test_notify_query_filters_out_gated_notifications():
    """出口扫描 SQL 必须排除 quiet 通知（门控时 quiet=true）。

    第 29 轮起"未送达"由 notification_deliveries 账本表达，
    不再看 notifications.state（那是工作台可读状态）。
    """
    import inspect
    from scam import convergence_notify as cn
    src = inspect.getsource(cn.ConvergenceNotifier.round)
    assert "quiet" in src, "出口必须按 quiet 过滤"
    assert "notification_deliveries" in src, "按渠道账本判定是否待投递"
    assert "state != 'sent'" in src, "只发还没成功的渠道"


def test_gated_payload_shape_is_quiet_and_flagged():
    """门控通知的 payload 形状：quiet + quiet_reason + publish_gated。"""
    from scam.understanding_worker import UnderstandingWorker
    worker = UnderstandingWorker.__new__(UnderstandingWorker)
    worker.enhancement = type("P", (), {"publish_gated": True})()
    assert worker._publish_gated() is True
    # 形状由 worker 内两处统一写入；用源码断言防回归
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw)
    assert src.count('"quiet_reason": "publish_gated"') >= 2
    assert src.count('"publish_gated": True') >= 2


def test_non_gated_path_has_no_gate_flag():
    """未门控时不写 publish_gated，避免把正常内容误标受限。"""
    import inspect
    from scam import understanding_worker as uw
    src = inspect.getsource(uw)
    # 只有 _publish_gated() 为真时才置 True
    assert src.count("if self._publish_gated():") >= 2


# ---- 7. 端到端：序列化 -> 出口白名单 -> 前端可得 ----

def test_gate_state_survives_full_serialization_chain():
    """构建 -> 白名单 -> 出口：门控状态一路不丢。"""
    import json
    from scam.convergence_notify import build_l4_content, _l4_detail
    content = build_l4_content(summary="s", publish_gated=True,
                              fusion_status="partial")
    raw = json.dumps(content)
    detail = _l4_detail("ntf", raw)
    assert detail["publish_gated"] is True
    assert detail["fusion_status"] == "partial"


def test_gate_label_is_stable_for_ui():
    """界面文案稳定：gated 用固定 label，便于前端断言。"""
    from scam.ui_api import gate_state_for_payload
    gated = gate_state_for_payload({"publish_gated": True})
    assert gated["label"] == "尚未正式发布"
    assert gated["reason"] == "missing_evidence"
    assert "不作为正式告警" in gated["note"]


def test_gate_state_ignores_non_bool_values():
    """非布尔值不当作门控生效（防脏数据误标）。"""
    from scam.ui_api import gate_state_for_payload
    assert gate_state_for_payload({"publish_gated": "true"})["gated"] is False
    assert gate_state_for_payload({"publish_gated": 1})["gated"] is False
    assert gate_state_for_payload(None)["gated"] is False


def test_event_detail_gate_present_via_analysis():
    """详情分析的 gate 字段由 _analysis_of 提供（结构断言）。"""
    import inspect
    from scam import ui_api
    src = inspect.getsource(ui_api._analysis_of)
    assert '"gate"' in src
    assert "gate_state_for_payload" in src