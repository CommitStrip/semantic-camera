"""对象结果迟到对齐测试（解法③）：attach_observation 收到的对象观察
与变化观察共用同一条迟到规则——

1. 时间落在已闭合事件窗内 → late_archive 进该事件（不重开、不改边界、
   event_id 不变）；
2. 时间落在闭合后 merge_gap_s 缓冲尾 → 同样 late_archive；
3. 有开放事件且时间在窗口语义内 → attached（member，现行为不回归）；
4. 对不上任何事件 → unassociated，且可经
   EventStore.list_unattached_observations 按时间查询；
5. 全程绝不新建事件（events 表行数不变）；
6. record_observation 时间戳/去重语义不回归。

全部合成 Observation + 真实 EventStore（tmp_path SQLite），不依赖相机/
模型/规则/本机资产。fixture 风格与 test_event_projector.py 一致。
"""

import pytest

from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


@pytest.fixture()
def env(tmp_path):
    with EventStore(tmp_path / "events.db") as store:
        yield store, EventProjector(store, merge_gap_s=10.0,
                                    quiesce_s=30.0)


def _obj(camera="cam1", run="run1", t=1000.0, frame=None,
         obj="person-9"):
    return Observation.build(
        camera_id=camera, run_id=run, kind="object", observed_at=t,
        frame_id=frame or "obj-%s-%s" % (run, t), object_ref=obj)


def _change(camera="cam1", run="run1", t=1000.0, frame=None):
    return Observation.build(
        camera_id=camera, run_id=run, kind="change", observed_at=t,
        frame_id=frame or "chg-%s-%s" % (run, t))


def _event_count(store):
    return store.conn.execute(
        "SELECT COUNT(*) FROM events").fetchone()[0]


def _env_with_history(env):
    """造一段带跨度的闭合事件 A=[1000,1008]（两条变化观察推进）＋
    开放事件 B=[1019,1019]（间隔 11s 超 10s 归并窗触发 A 闭合）。"""
    store, proj = env
    proj.observe(_change(t=1000.0))                # A 开
    proj.observe(_change(t=1008.0))                # A 推进 [1000,1008]
    decisions = proj.observe(_change(t=1019.0))    # A 闭合，B 开
    closed_id = decisions[0].event_id
    closed = store.get_event(closed_id)
    assert closed["state"] == "closed"
    assert (closed["t_start"], closed["t_end"]) == (1000.0, 1008.0)
    assert len(store.list_open_events()) == 1
    assert _event_count(store) == 2
    return store, proj, closed_id


class TestObjectLateArchive:
    def test_object_in_closed_window_archives_without_reopen(self, env):
        """分支1：对象时间落在已闭合事件窗内 → late_archive 进该事件；
        state/t_start/t_end/event_id 全部不变，绝不重开。"""
        store, proj, closed_id = _env_with_history(env)
        before = dict(store.get_event(closed_id))
        decision = proj.attach_observation(_obj(t=1004.0, frame="obj-win"))
        assert decision.action == "archived_late"
        assert decision.event_id == closed_id
        after = store.get_event(closed_id)
        assert after["event_id"] == before["event_id"]
        assert after["state"] == "closed"
        assert after["t_start"] == before["t_start"]
        assert after["t_end"] == before["t_end"]
        assert after["end_reason"] == before["end_reason"]
        assert after["observation_count"] == \
            before["observation_count"]
        attachment = store.attachment_of(decision.observation_id)
        assert attachment["event_id"] == closed_id
        assert attachment["role"] == "late_archive"
        # 开放事件 B 不受波及，事件总数不变（绝不新建）。
        assert len(store.list_open_events()) == 1
        assert _event_count(store) == 2

    def test_object_in_post_close_buffer_tail_archives(self, env):
        """分支2：无开放事件时，对象时间落在闭合后 merge_gap_s 缓冲尾
        （t_end < t ≤ t_end + merge_gap_s）→ 同样 late_archive。"""
        store, proj, closed_id = _env_with_history(env)
        proj.end_run("cam1")                       # B 也闭合，无开放事件
        assert store.list_open_events() == []
        before = dict(store.get_event(closed_id))
        decision = proj.attach_observation(_obj(t=1013.0, frame="obj-tail"))
        assert decision.action == "archived_late"
        assert decision.event_id == closed_id      # 1008 < 1013 ≤ 1018
        after = store.get_event(closed_id)
        assert after["state"] == "closed"
        assert after["t_start"] == before["t_start"]
        assert after["t_end"] == before["t_end"]
        assert after["event_id"] == before["event_id"]
        assert store.attachment_of(
            decision.observation_id)["role"] == "late_archive"
        assert _event_count(store) == 2

    def test_object_within_open_window_still_attached_member(self, env):
        """分支3：有开放事件且时间在窗口语义内（含起点前 merge_gap_s
        缓冲）→ attached/member，现行为不回归，边界不被对象推进。"""
        store, proj, closed_id = _env_with_history(env)
        open_id = store.list_open_events()[0]["event_id"]
        before = dict(store.get_event(open_id))
        decision = proj.attach_observation(
            _obj(t=1020.0, frame="obj-open", obj="person-7"))
        assert decision.action == "attached"
        assert decision.event_id == open_id
        after = store.get_event(open_id)
        assert after["t_start"] == before["t_start"]
        assert after["t_last"] == before["t_last"]  # 边界不被对象推进
        assert after["observation_count"] == \
            before["observation_count"]
        assert "person-7" in after["object_refs"]
        assert store.attachment_of(
            decision.observation_id)["role"] == "member"
        # 起点前缓冲内（1010 ≥ 1019 - 10）的对象观察仍归开放事件。
        decision = proj.attach_observation(
            _obj(t=1010.0, frame="obj-open-buffer"))
        assert decision.action == "attached"
        assert decision.event_id == open_id
        # 缓冲之外但落在闭合事件窗内的对象观察归历史事件。
        decision = proj.attach_observation(
            _obj(t=1005.0, frame="obj-open-earlier"))
        assert decision.action == "archived_late"
        assert decision.event_id == closed_id
        assert _event_count(store) == 2

    def test_object_matching_nothing_stays_unassociated(self, env):
        """分支4：对象观察对不上开放事件也找不到已闭合归档窗 →
        unassociated，保持未归属；事件行数不变。"""
        store, proj, _ = _env_with_history(env)
        before = _event_count(store)
        # 990 早于开放事件窗口缓冲（< 1019 - 10），也不落在 A 的窗内
        # 或缓冲尾 → 无处可归。
        decision = proj.attach_observation(_obj(t=990.0, frame="obj-gone"))
        assert decision.action == "unassociated"
        assert decision.event_id is None
        assert store.attachment_of(decision.observation_id) is None
        assert _event_count(store) == before


class TestNeverCreatesEvents:
    def test_attach_never_creates_events_on_empty_store(self, env):
        """硬边界：空库上对象观察无论什么时间都不新建事件。"""
        store, proj = env
        for t in (500.0, 900.0, 1500.0):
            decision = proj.attach_observation(
                _obj(t=t, frame="obj-empty-%s" % t))
            assert decision.action == "unassociated"
            assert decision.event_id is None
        assert _event_count(store) == 0
        rows = store.list_unattached_observations(camera_id="cam1")
        assert [r["observed_at"] for r in rows] == [500.0, 900.0, 1500.0]


class TestUnattachedQuery:
    def test_unattached_observations_queryable_by_time(self, env):
        """未归属观察可按相机与时间窗查询，时间升序；已归属的不出现。"""
        store, proj, closed_id = _env_with_history(env)
        late = proj.attach_observation(
            _obj(t=1004.0, frame="obj-q-late"))        # 归档 → 有归属
        assert late.action == "archived_late"
        gone_late = proj.attach_observation(
            _obj(t=990.0, frame="obj-q-gone-late"))    # 未归属
        gone_early = proj.attach_observation(
            _obj(t=980.0, frame="obj-q-gone-early"))   # 未归属
        assert gone_late.action == "unassociated"
        assert gone_early.action == "unassociated"

        rows = store.list_unattached_observations(camera_id="cam1")
        assert [r["observed_at"] for r in rows] == [980.0, 990.0]
        assert late.observation_id not in {r["observation_id"] for r in rows}

        # 时间窗过滤（闭区间）。
        rows = store.list_unattached_observations(
            camera_id="cam1", from_ts=985.0)
        assert [r["observed_at"] for r in rows] == [990.0]
        rows = store.list_unattached_observations(
            camera_id="cam1", to_ts=985.0)
        assert [r["observed_at"] for r in rows] == [980.0]
        rows = store.list_unattached_observations(
            camera_id="cam1", from_ts=981.0, to_ts=989.0)
        assert rows == []

        # 相机过滤：别的相机的未归属观察不串台。
        other = proj.attach_observation(
            _obj(camera="cam2", t=900.0, frame="obj-q-cam2"))
        assert other.action == "unassociated"
        assert [r["observed_at"] for r in store.list_unattached_observations(
            camera_id="cam1")] == [980.0, 990.0]
        assert len(store.list_unattached_observations()) == 3

    def test_unattached_query_respects_limit_cap(self, env):
        """limit 截断取最早的一批，且不超过上限常量。"""
        from scam.event_store import MAX_UNATTACHED_LIMIT
        store, proj = env
        for i, t in enumerate((700.0, 710.0, 720.0, 730.0)):
            assert proj.attach_observation(
                _obj(t=t, frame="obj-cap-%d" % i)).action == \
                "unassociated"
        rows = store.list_unattached_observations(limit=2)
        assert [r["observed_at"] for r in rows] == [700.0, 710.0]
        rows = store.list_unattached_observations(
            limit=MAX_UNATTACHED_LIMIT + 500)
        assert len(rows) == 4                       # 上限收窄不炸查询


class TestRecordSemantics:
    def test_record_observation_timestamp_and_dedup_no_regression(self, env):
        """record_observation 既有行为不回归：时间戳如实落库，同一观察
        重投不产生重复行、不新建事件（幂等）。"""
        store, proj, closed_id = _env_with_history(env)
        obs = _obj(t=1004.0, frame="obj-dup")
        decision = proj.attach_observation(obs)
        assert decision.action == "archived_late"
        row = store.get_observation(obs.observation_id)
        assert row["observed_at"] == 1004.0
        assert row["kind"] == "object"
        assert (row["camera_id"], row["run_id"]) == ("cam1", "run1")
        assert row["object_ref"] == "person-9"

        # 同一观察（同身份）重投：observation 与归属行都不重复。
        again = proj.attach_observation(_obj(t=1004.0, frame="obj-dup"))
        assert again.event_id == closed_id
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0] == 4
        assert store.conn.execute(
            "SELECT COUNT(*) FROM event_observations").fetchone()[0] == 4
        assert _event_count(store) == 2
