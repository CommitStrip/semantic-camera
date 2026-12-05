"""诊断信息必须由高级页「调试信息」按后端投影展示。

旧页面把 ``description_lag_s`` / ``understanding_attempts`` / ``rule_decisions``
直接写在内联脚本里。新界面没有这份 DOM：诊断字段统一走
``/api/ui/events/<id>`` 的 ``debug`` 块，可解释状态走 ``analysis`` 与
``understanding``，页面只负责原样展示，并使用 ``advanced.debugNote`` 说明
「仅在反馈问题时需要」。
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.ui_assets import copy_flat, read_ui_js


def _debug_section() -> str:
    advanced = read_ui_js("pages/advanced.js")
    return advanced[
        advanced.index("function debugSection"):
        advanced.index("function legacySection")]


def test_advanced_debug_section_renders_event_debug_payload():
    section = _debug_section()
    assert "advanced.debugTitle" in section
    assert "id: 'debug-body'" in section
    assert "api.uiEventDetail(eventId)" in section
    assert "detail.debug" in section
    assert "JSON.stringify(debug, null, 2)" in section
    assert "'data-testid': 'debug-json'" in section


def test_debug_reads_only_ui_events_detail_endpoint():
    advanced = read_ui_js("pages/advanced.js")
    api = read_ui_js("api.js")

    # 页面只用 uiEventDetail；不再直接碰旧版 v2/旧库详情端点。
    assert "api.uiEventDetail" in advanced
    assert "api.eventDetail(" not in advanced
    assert "/api/event-facts" not in advanced
    assert "/api/events/" not in advanced

    # 地址只在 api.js 里固定一次，且确实是 /api/ui/events/<id>。
    match = re.search(
        r"uiEventDetail:\s*\(id\)\s*=>\s*request\(`([^`]+)`", api)
    assert match, "api.js 缺少 uiEventDetail 端点"
    assert match.group(1) == "/api/ui/events/${encodeURIComponent(id)}"


def test_debug_note_says_only_needed_when_reporting():
    section = _debug_section()
    note = copy_flat()["advanced.debugNote"]
    assert "仅在反馈问题时需要" in note
    assert "advanced.debugNote" in section


def test_debug_section_shows_empty_state_without_payload():
    section = _debug_section()
    # 没有 debug 块时给明确空态，不渲染空 JSON 框、也不编造字段。
    assert "if (!debug)" in section
    assert "title: t('advanced.debugEmpty')" in section
    assert "testid: 'debug-empty'" in section
    assert section.index("if (!debug)") < section.index("JSON.stringify(debug")


def test_ui_api_detail_projection_returns_analysis_and_understanding():
    """详情投影仍给前端可解释状态（来自描述版本与理解尝试）。"""
    source = (Path(__file__).resolve().parents[1]
              / "scam" / "ui_api.py").read_text(encoding="utf-8")

    projection = source[
        source.index("def event_detail("):source.index("def _learning(")]
    assert '"analysis": _analysis_of(store, event, latest, understanding)' \
        in projection
    assert '"understanding": understanding' in projection
    assert '"debug": {' in projection
    assert '"debug_only": True' in projection

    analysis = source[
        source.index("def _analysis_of("):source.index("def _keyframes(")]
    for key in ('"state"', '"reason"', '"skip"', '"uncertainty"',
                '"versions"', '"updated_at"'):
        assert key in analysis, key
    assert '"reason": reason' in analysis

    understanding = source[
        source.index("def _understanding("):source.index("def _event_rows(")]
    assert "store.understanding_state(event_id)" in understanding
