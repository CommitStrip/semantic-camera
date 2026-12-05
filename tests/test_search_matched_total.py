"""P2：关键词匹配超过两万条时，matched 不得少报。

原缺陷（本轮复现）：hard_cap=20000 同时限制了计数与卡片构建，
20001 条匹配时接口返回 matched=20000 且不提示截断。

修复：把"筛行"与"建卡片"拆开——matched 用完整筛选结果计数，
只为当前页构建卡片。
"""

from __future__ import annotations

import pytest


def _bulk(tmp_path, n, keyword="ZEBRAKEY"):
    from scam.event_store import EventStore
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    base = 1700000000.0
    st.conn.execute("BEGIN")
    for i in range(n):
        eid = "e%05d" % i
        st.conn.execute(
            "INSERT INTO events (event_id, camera_id, run_id, t_start,"
            " t_last, state, opened_by_observation, observation_count,"
            " created_at, updated_at, pinned)"
            " VALUES (?,?,?,?,?,'closed','o',0,?,?,0)",
            (eid, "c%05d" % i, "r", base + i, base + i, base, base))
        st.conn.execute(
            "INSERT INTO description_versions (description_id, event_id,"
            " version, source, text, uncertainty, evidence_refs, model_ref,"
            " fingerprint, t_created, payload)"
            " VALUES (?,?,1,'vlm',?,'low','[]','m','f',?,?)",
            ("d%05d" % i, eid, keyword + " 事件", base + i,
             '{"layer":"l4"}'))
    st.conn.commit()
    st.close()
    from scam.server import WorkbenchState
    s = WorkbenchState(db)
    s.convergence_db = db
    return s, db


def test_matched_reports_full_total_beyond_cap(tmp_path):
    """20001 条匹配：matched 必须是 20001，不是 20000。"""
    from scam import ui_api
    state, db = _bulk(tmp_path, 20001)
    page = ui_api.event_page(state, q="ZEBRAKEY", limit=30)
    assert page["matched"] == 20001, \
        "matched 少报：%d（应 20001）" % page["matched"]


def test_first_page_still_30_and_paginates(tmp_path):
    from scam import ui_api
    state, _ = _bulk(tmp_path, 20001)
    page = ui_api.event_page(state, q="ZEBRAKEY", limit=30)
    assert len(page["events"]) == 30, "只为当前页构建卡片"
    assert page.get("next_cursor"), "应能通过游标继续翻页"


def test_database_count_matches_api_count(tmp_path):
    """数据库计数与 API 计数必须一致。"""
    from scam import ui_api
    from scam.event_store import EventStore
    state, db = _bulk(tmp_path, 20001)
    st = EventStore(db)
    db_count = st.conn.execute(
        "SELECT COUNT(*) FROM description_versions"
        " WHERE text LIKE '%ZEBRAKEY%'").fetchone()[0]
    st.close()
    page = ui_api.event_page(state, q="ZEBRAKEY", limit=30)
    assert db_count == page["matched"] == 20001


def test_stable_order_with_same_t_start(tmp_path):
    """相同 t_start 下排序仍稳定（按 event_id 次序）。"""
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    from scam import ui_api
    db = str(tmp_path / "same.db")
    st = EventStore(db)
    for i in range(10):
        st.open_event("s%02d" % i, "c%02d" % i, "r", "o", 1700000000.0)
    st.close()
    state = WorkbenchState(db)
    state.convergence_db = db
    a = [e["event_id"] for e in ui_api.event_page(state, order="newest",
                                                  limit=10)["events"]]
    b = [e["event_id"] for e in ui_api.event_page(state, order="newest",
                                                  limit=10)["events"]]
    assert a == b, "相同 start 下排序不稳定"
    assert a == sorted(a, reverse=True), "应按 event_id 降序稳定排序"
