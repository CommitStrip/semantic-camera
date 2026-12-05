"""问题2：筛选必须在分页截断之前；order 生效且翻页稳定。

原缺陷：先按 limit 取一页再在内存过滤 -> 命中关键词的较早事件被截掉，
matched 与列表互相矛盾；order 没传到后端，"最早在前"无效。
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture()
def state(tmp_path):
    from scam.event_store import EventStore
    from scam.server import WorkbenchState
    db = str(tmp_path / "e.db")
    st = EventStore(db)
    base = 1700000000.0
    # 同一批开始时间相同的用于验证稳定排序
    for i in range(125):
        eid = "evt-%03d" % i
        stamp = base + (i // 5) * 60     # 每 5 条相同 t_start
        st.open_event(eid, "cam%03d" % i, "run1", "obs%d" % i, stamp)
        text = "独特关键词ZEBRA" if i == 0 else "普通事件 %d" % i
        st.add_description("d-%03d" % i, eid, 1, "vlm", text, "low",
                           evidence_refs=[], model_ref="m", fingerprint="f",
                           t_created=stamp, payload={"layer": "l4"})
    st.close()
    s = WorkbenchState(db)
    s.convergence_db = db
    yield s


def test_keyword_hit_on_earliest_event_is_returned(state):
    """125 条里只有最早一条命中：首页必须 matched=1 且包含它。"""
    from scam import ui_api
    page = ui_api.event_page(state, q="ZEBRA", limit=30, order="newest")
    assert page["matched"] == 1
    ids = [e["event_id"] for e in page["events"]]
    assert "evt-000" in ids, "命中项被分页截断丢掉了"


def test_order_oldest_first_page(state):
    from scam import ui_api
    page = ui_api.event_page(state, limit=30, order="oldest")
    ids = [e["event_id"] for e in page["events"]]
    assert ids[0] == "evt-000"


def test_order_newest_first_page(state):
    from scam import ui_api
    page = ui_api.event_page(state, limit=30, order="newest")
    ids = [e["event_id"] for e in page["events"]]
    # 最新在前：首页第一条应是最后创建的，最早的一条要到最后一页才出现。
    assert ids[0] == "evt-124"
    assert "evt-000" not in ids


@pytest.mark.parametrize("order", ["oldest", "newest"])
def test_paging_covers_all_without_duplicates(state, order):
    from scam import ui_api
    seen, cursor, guard = [], None, 0
    while guard < 20:
        page = ui_api.event_page(state, limit=30, order=order,
                                 cursor=cursor)
        ids = [e["event_id"] for e in page["events"]]
        if not ids:
            break
        seen.extend(ids)
        cursor = page.get("next_cursor")
        guard += 1
        if not cursor:
            break
    assert len(seen) == 125, "翻页丢失事件: %d" % len(seen)
    assert len(set(seen)) == 125, "翻页出现重复"
    expected = sorted(seen) if order == "oldest" else sorted(seen, reverse=True)
    assert seen == expected, "排序方向不正确"


def test_status_filter_applies_before_pagination(state):
    """状态筛选也要在截断前生效：确认态事件不能被翻页漏掉。"""
    from scam import ui_api
    # 造一个已确认事件（在最早位置）
    from scam.event_store import EventStore
    st = EventStore(state.convergence_db)
    st.conn.execute("UPDATE notifications SET user_confirmed_at=?"
                    " WHERE event_id='evt-000'", (1700000001.0,))
    st.add_notification("n-conf", "evt-000", "escalation", "x",
                        dedupe_key="kc", t_event=1700000000.0,
                        created_at=1700000001.0, payload={})
    st.conn.execute("UPDATE notifications SET user_confirmed_at=?"
                    " WHERE notification_id='n-conf'", (1700000001.0,))
    st.conn.commit()
    st.close()
    page = ui_api.event_page(state, status="confirmed", limit=30)
    ids = [e["event_id"] for e in page["events"]]
    assert "evt-000" in ids