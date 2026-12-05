"""审计记录的顺序必须确定：新的在前，同一毫秒也不许随机。

真实缺陷：t_audit 是浮点秒，同一毫秒内写入两条会并列；只按 t_audit DESC 排序时
SQLite 的返回顺序不受约束，"新的在前"变成随机顺序（全量测试跑到它必现）。
审计回答的是"谁在什么时候看了什么画面"，顺序不可信等于交不出审计。
"""

from scam.audit import history, record
from scam.event_store import EventStore


def test_same_timestamp_entries_keep_insertion_order(tmp_path):
    db = tmp_path / "events.db"
    same = 1_500_000_000.0
    with EventStore(str(db)) as store:
        record(store, actor="a", role="analyst", action="read_evidence",
               result="denied", when=same)
        record(store, actor="b", role="admin", action="write_config",
               result="ok", when=same)
    entries = history(str(db))
    assert [e["action"] for e in entries] == ["write_config", "read_evidence"]


def test_ordering_is_stable_across_many_reads(tmp_path):
    db = tmp_path / "events.db"
    same = 1_500_000_000.0
    with EventStore(str(db)) as store:
        for index in range(6):
            record(store, actor="a", role="admin",
                   action="write_config", target="t%d" % index,
                   result="ok", when=same)
    first = [e["target"] for e in history(str(db))]
    for _ in range(20):
        assert [e["target"] for e in history(str(db))] == first
    assert first == ["t5", "t4", "t3", "t2", "t1", "t0"]
