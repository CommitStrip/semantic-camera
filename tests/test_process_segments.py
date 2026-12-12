"""过程段整理与静默拆分可逆关联测试（解法②第一版）。

覆盖：
1. segment_observations：间隔分段 / 升序整理乱序输入 / 空输入 / 单观察 /
   全并一段 / region_key 预留钩子不改变本版结果 / 真库 Row 直接分段；
2. 事件级：真 EventStore + EventProjector 造 quiesce_gap 拆分
   （fixture 风格同 tests/test_object_late_alignment.py：merge_gap_s=10,
   quiesce_s=30）→ link 生成（kind='quiesce_split'）、两事件 id/时间
   不变、events 行数不变、describe_split.linked=True（双向）；
3. 可逆：remove 后 list 为空；add 幂等（已存在 False、删除后 True）；
4. 原始观察始终可查：link 存在前后 observations 行数与字段不变；
5. 接线异常安全：注入 add_event_link 抛错的坏 store，观察投影仍成功。

全部合成观察 + tmp_path SQLite，不依赖相机/模型/规则/本机资产。
"""

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation
from scam.process_segments import QUIESCE_SPLIT_KIND, describe_split, \
    segment_observations


@pytest.fixture()
def env(tmp_path):
    with EventStore(tmp_path / "events.db") as store:
        yield store, EventProjector(store, merge_gap_s=10.0,
                                    quiesce_s=30.0)


def _obs_dict(oid, t, kind="change"):
    return {"observation_id": oid, "observed_at": t, "kind": kind}


def _change(camera="cam1", run="run1", t=1000.0, frame=None):
    return Observation.build(
        camera_id=camera, run_id=run, kind="change", observed_at=t,
        frame_id=frame or "chg-%s-%s" % (run, t))


def _event_count(store):
    return store.conn.execute(
        "SELECT COUNT(*) FROM events").fetchone()[0]


def _split_events(env):
    """造一次静默拆分：A=[1000,1008]，观察 1019 与上条间隔 11s 超 10s
    归并窗 → A 以 quiesce_gap 闭合于 1008、B 开于 1019。
    返回 (store, proj, a_id, b_id)。"""
    store, proj = env
    proj.observe(_change(t=1000.0))                # A 开
    proj.observe(_change(t=1008.0))                # A 推进
    decisions = proj.observe(_change(t=1019.0))    # A 闭合，B 开
    assert [d.action for d in decisions] == ["closed", "opened"]
    a_id, b_id = decisions[0].event_id, decisions[1].event_id
    assert a_id != b_id
    return store, proj, a_id, b_id


class TestSegmentObservations:
    def test_gap_over_threshold_splits_segments(self):
        """相邻间隔 > gap_s → 新段；段号连续、kinds 去重排序。"""
        obs = [_obs_dict("o1", 0.0), _obs_dict("o2", 1.0),
               _obs_dict("o3", 2.0, "motion"), _obs_dict("o4", 10.0),
               _obs_dict("o5", 11.0)]
        segs = segment_observations(obs, gap_s=5.0)
        assert len(segs) == 2
        assert segs[0] == {"segment_index": 0, "start": 0.0, "end": 2.0,
                           "observation_ids": ["o1", "o2", "o3"],
                           "kinds": ["change", "motion"]}
        assert segs[1] == {"segment_index": 1, "start": 10.0, "end": 11.0,
                           "observation_ids": ["o4", "o5"],
                           "kinds": ["change"]}

    def test_gap_equal_to_threshold_does_not_split(self):
        """间隔恰等于 gap_s 不拆（">" 语义，与投影器归并判定一致）。"""
        segs = segment_observations([_obs_dict("a", 0.0),
                                     _obs_dict("b", 5.0)], gap_s=5.0)
        assert len(segs) == 1
        assert segs[0]["observation_ids"] == ["a", "b"]

    def test_unsorted_input_is_sorted_by_observed_at(self):
        """调用方不预排序：输入先按 observed_at 升序整理再分段。"""
        obs = [_obs_dict("o4", 10.0), _obs_dict("o1", 0.0),
               _obs_dict("o5", 11.0), _obs_dict("o3", 2.0),
               _obs_dict("o2", 1.0)]
        segs = segment_observations(obs, gap_s=5.0)
        assert [s["observation_ids"] for s in segs] == \
            [["o1", "o2", "o3"], ["o4", "o5"]]
        assert [s["segment_index"] for s in segs] == [0, 1]

    def test_empty_input_returns_empty(self):
        assert segment_observations([]) == []

    def test_single_observation_single_segment(self):
        segs = segment_observations([_obs_dict("solo", 42.0, "object")])
        assert segs == [{"segment_index": 0, "start": 42.0, "end": 42.0,
                         "observation_ids": ["solo"],
                         "kinds": ["object"]}]

    def test_dense_observations_merge_into_one_segment(self):
        obs = [_obs_dict("a", 0.0), _obs_dict("b", 3.0),
               _obs_dict("c", 6.0), _obs_dict("d", 9.0)]
        segs = segment_observations(obs, gap_s=5.0)
        assert len(segs) == 1
        assert segs[0]["observation_ids"] == ["a", "b", "c", "d"]
        assert (segs[0]["start"], segs[0]["end"]) == (0.0, 9.0)
        assert segs[0]["segment_index"] == 0

    def test_region_key_hook_does_not_change_result(self):
        """region_key 是预留钩子（画面区域与已到达轨迹分段，轨迹数据到达
        后接入）：本版传入不改变时间分段结果。"""
        obs = [_obs_dict("a", 0.0), _obs_dict("b", 10.0)]
        base = segment_observations(obs, gap_s=5.0)
        hooked = segment_observations(obs, gap_s=5.0,
                                      region_key=lambda o: "left")
        assert hooked == base

    def test_gap_s_must_be_positive(self):
        with pytest.raises(ValueError):
            segment_observations([_obs_dict("a", 0.0)], gap_s=0.0)

    def test_segments_over_real_store_rows(self, env):
        """真库行（sqlite3.Row）可直接分段：观察经 event_observations
        查回（每条观察仍标明来自哪个事件），整理成过程段。事件归并窗
        （10s）粒度下整段合一段；更紧的 5s 粒度如实拆出两段。"""
        store, proj, a_id, _ = _split_events(env)
        rows = store.conn.execute(
            "SELECT o.observation_id, o.observed_at, o.kind"
            " FROM observations o JOIN event_observations eo"
            " ON eo.observation_id = o.observation_id"
            " WHERE eo.event_id=? ORDER BY o.observed_at",
            (a_id,)).fetchall()
        merged = segment_observations(rows, gap_s=10.0)
        assert len(merged) == 1
        assert (merged[0]["start"], merged[0]["end"]) == (1000.0, 1008.0)
        assert len(merged[0]["observation_ids"]) == 2
        assert merged[0]["kinds"] == ["change"]
        finer = segment_observations(rows, gap_s=5.0)
        assert [s["segment_index"] for s in finer] == [0, 1]
        assert [s["start"] for s in finer] == [1000.0, 1008.0]


class TestQuiesceSplitLink:
    def test_split_creates_link_without_touching_events(self, env):
        """拆分时幂等生成 quiesce_split 关联；两事件 id/时间/编号零改写，
        events 行数不变（不拆并事件行）。"""
        store, proj, a_id, b_id = _split_events(env)
        a, b = store.get_event(a_id), store.get_event(b_id)
        assert (a["state"], a["end_reason"]) == ("closed", "quiesce_gap")
        assert (a["t_start"], a["t_end"]) == (1000.0, 1008.0)
        assert (b["state"], b["t_start"]) == ("open", 1019.0)
        assert _event_count(store) == 2

        links = store.list_event_links(a_id)
        assert len(links) == 1
        row = links[0]
        assert row["kind"] == QUIESCE_SPLIT_KIND == "quiesce_split"
        assert row["a_event_id"] == a_id
        assert row["b_event_id"] == b_id
        assert "11.0" in row["reason"]            # reason 带间隔秒数
        assert row["created_at"] > 0
        # 双向可查：作为 b 的事件也查得到同一条关联。
        from_b = store.list_event_links(b_id)
        assert len(from_b) == 1
        assert from_b[0]["link_id"] == row["link_id"]

    def test_describe_split_reports_linked_both_directions(self, env):
        store, proj, a_id, b_id = _split_events(env)
        d_ab = describe_split(store, a_id, b_id)
        assert d_ab["linked"] is True
        assert d_ab["kind"] == "quiesce_split"
        assert d_ab["reason"] == store.list_event_links(a_id)[0]["reason"]
        assert d_ab["a"]["event_id"] == a_id
        assert d_ab["a"]["t_start"] == 1000.0
        assert d_ab["b"]["event_id"] == b_id
        assert d_ab["b"]["state"] == "open"
        d_ba = describe_split(store, b_id, a_id)
        assert d_ba["linked"] is True
        assert d_ba["kind"] == "quiesce_split"
        assert d_ba["a"]["event_id"] == b_id
        assert d_ba["b"]["event_id"] == a_id
        assert d_ba["b"]["t_end"] == 1008.0

    def test_chained_splits_get_distinct_links(self, env):
        """A–B、B–C 两次静默拆分各得一条关联；A 与 C 之间无关联，
        describe_split 如实报 unlinked。"""
        store, proj, a_id, b_id = _split_events(env)
        proj.observe(_change(t=1023.0))            # B 推进到 1023
        decisions = proj.observe(_change(t=1040.0))  # 间隔 17s：B 闭合，C 开
        assert [d.action for d in decisions] == ["closed", "opened"]
        c_id = decisions[1].event_id
        assert _event_count(store) == 3
        assert len(store.list_event_links(b_id)) == 2   # A–B 与 B–C
        d_ac = describe_split(store, a_id, c_id)
        assert d_ac["linked"] is False
        assert d_ac["kind"] is None
        assert d_ac["reason"] is None
        assert d_ac["a"]["event_id"] == a_id
        assert d_ac["b"]["event_id"] == c_id

    def test_describe_split_survives_missing_events(self, env):
        store, proj, a_id, b_id = _split_events(env)
        d = describe_split(store, "nope", "nada")
        assert d["linked"] is False
        assert d["kind"] is None
        assert d["a"] is None and d["b"] is None


class TestLinkReversibility:
    def test_remove_clears_and_readd_semantics(self, env):
        """可逆：remove 后双向 list 为空；再 add 幂等语义正确——已存在
        返回 False，删除后返回 True；事件行全程零改写。"""
        store, proj, a_id, b_id = _split_events(env)
        # 已存在（投影器已写）：重复登记幂等返回 False，行数与 reason 不变。
        original = store.list_event_links(a_id)[0]
        assert store.add_event_link(a_id, b_id, "quiesce_split",
                                    "重复登记应被拒绝") is False
        again = store.list_event_links(a_id)[0]
        assert again["link_id"] == original["link_id"]
        assert again["reason"] == original["reason"]

        # 删除：True；再删：False（不假装删过）。
        assert store.remove_event_link(a_id, b_id, "quiesce_split") is True
        assert store.list_event_links(a_id) == []
        assert store.list_event_links(b_id) == []
        assert store.remove_event_link(a_id, b_id, "quiesce_split") is False

        # 可逆后可重建：删除再 add → True；重复 add → False。
        assert store.add_event_link(a_id, b_id, "quiesce_split",
                                    "重建关联") is True
        assert store.add_event_link(a_id, b_id, "quiesce_split",
                                    "again") is False
        assert len(store.list_event_links(a_id)) == 1
        assert store.list_event_links(a_id)[0]["reason"] == "重建关联"

        # 全程事件行零改写。
        a = store.get_event(a_id)
        assert (a["event_id"], a["t_start"], a["t_end"],
                a["end_reason"]) == (a_id, 1000.0, 1008.0, "quiesce_gap")
        assert _event_count(store) == 2


class TestRawObservationsAlwaysQueryable:
    def test_observations_unchanged_by_link_operations(self, env):
        """原始观察始终可查：link 存在前后 observations 行数与字段不变，
        归属行不变；每条观察仍可经 event_observations 查回所属事件。"""
        store, proj, a_id, b_id = _split_events(env)

        def snapshot():
            return [dict(r) for r in store.conn.execute(
                "SELECT * FROM observations"
                " ORDER BY observed_at, observation_id").fetchall()]

        before = snapshot()
        assert len(before) == 3
        attachments_before = store.conn.execute(
            "SELECT * FROM event_observations"
            " ORDER BY observation_id").fetchall()
        assert len(attachments_before) == 3

        store.add_event_link(a_id, b_id, "quiesce_split", "关联后查")
        assert snapshot() == before
        store.remove_event_link(a_id, b_id, "quiesce_split")
        assert snapshot() == before

        attachments_after = store.conn.execute(
            "SELECT * FROM event_observations"
            " ORDER BY observation_id").fetchall()
        assert [(r["event_id"], r["observation_id"], r["role"])
                for r in attachments_after] == \
            [(r["event_id"], r["observation_id"], r["role"])
             for r in attachments_before]
        a_obs = store.conn.execute(
            "SELECT observation_id FROM event_observations"
            " WHERE event_id=?", (a_id,)).fetchall()
        assert len(a_obs) == 2
        assert len(store.conn.execute(
            "SELECT observation_id FROM event_observations"
            " WHERE event_id=?", (b_id,)).fetchall()) == 1


class _LinkExplodingStore:
    """add_event_link 一律抛错的坏 store；其余委托真库（测试异常隔离）。"""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def add_event_link(self, *args, **kwargs):
        raise RuntimeError("注入的关联写入失败")


class TestWiringFailureIsolation:
    def test_link_failure_does_not_break_projection(self, env):
        """接线异常安全：关联写入抛错被 try/except 吸收，观察投影主链
        照常提交（闭合+开新事件+观察归属全部落库，不回滚事件语义）。"""
        store, proj, a_id, b_id = _split_events(env)
        proj.observe(_change(t=1023.0, frame="chg-1023"))   # B 推进
        guarded = EventProjector(_LinkExplodingStore(store),
                                 merge_gap_s=10.0, quiesce_s=30.0)
        decisions = guarded.observe(_change(t=1040.0, frame="chg-1040"))
        assert [d.action for d in decisions] == ["closed", "opened"]
        assert decisions[0].event_id == b_id                # B 闭合
        c_id = decisions[1].event_id
        b_row = store.get_event(b_id)
        assert (b_row["state"], b_row["end_reason"],
                b_row["t_end"]) == ("closed", "quiesce_gap", 1023.0)
        assert store.get_event(c_id)["state"] == "open"

        # 坏 store 下 B–C 关联缺席，既有 A–B 关联完好，事件行数只随主链走。
        assert store.list_event_links(c_id) == []
        assert len(store.list_event_links(b_id)) == 1
        assert _event_count(store) == 3

        # 观察已落库且归属正确：主链未回滚。
        obs_id = decisions[0].observation_id
        attachment = store.attachment_of(obs_id)
        assert attachment is not None
        assert attachment["event_id"] == c_id
        assert attachment["role"] == "member"
        row = store.get_observation(obs_id)
        assert (row["observed_at"], row["kind"]) == (1040.0, "change")
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0] == 5

    def test_duplicate_redelivery_does_not_duplicate_link(self, env):
        """重复投递被去重（dropped_duplicate），不再追加关联。"""
        store, proj, a_id, b_id = _split_events(env)
        dup = _change(t=1019.0)                            # 同一观察重投
        decisions = proj.observe(dup)
        assert decisions[0].action == "dropped_duplicate"
        assert len(store.list_event_links(a_id)) == 1
        assert _event_count(store) == 2
