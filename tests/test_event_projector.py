"""EventProjector 测试：无对象纯运动建事件、相邻归并、间隔闭合、跨运行、
迟到归档不重开、静默闭合、正常停机、幂等重放。

全部合成 Observation + 真实 EventStore（tmp_path SQLite），不依赖相机/
模型/规则/本机资产。这是收敛设计 §1 主链与 §8 阶段 1 退出证据的
投影器部分。
"""

import json

import pytest

from scam.event_projector import EventProjector, event_identity
from scam.event_store import EventStore
from scam.observation import Observation


@pytest.fixture()
def env(tmp_path):
    with EventStore(tmp_path / "events.db") as store:
        yield store, EventProjector(store, merge_gap_s=10.0,
                                    quiesce_s=30.0)


def _obs(camera="cam1", run="run1", t=1000.0, kind="change", frame=None,
         obj=None):
    return Observation.build(
        camera_id=camera, run_id=run, kind=kind, observed_at=t,
        frame_id=frame or "f-%s-%s" % (run, t), object_ref=obj)


def _frameless(t, **kw):
    return Observation.build(camera_id=kw.pop("camera", "cam1"),
                             run_id=kw.pop("run", "run1"), kind="change",
                             observed_at=t, frame_id=None, **kw)


class TestCoreChain:
    def test_pure_motion_creates_event_without_object_or_rule(self, env):
        """收敛主链存立条件：无规则、无对象、无模型，纯画面变化也成事件。"""
        store, proj = env
        decisions = proj.observe(_obs(t=1000.0, kind="change"))
        assert [d.action for d in decisions] == ["opened"]
        row = store.list_open_events()[0]
        assert row["camera_id"] == "cam1"
        assert json.loads(row["kinds_seen"]) == ["change"]
        assert json.loads(row["object_refs"]) == []     # 零对象是一等公民

    def test_frameless_observations_are_not_deduplicated(self, env):
        """回归：无 frame_id 的不同时刻观察不得碰撞成同一条。"""
        store, proj = env
        assert [d.action for d in proj.observe(_frameless(1000.0))] == [
            "opened"]
        assert [d.action for d in proj.observe(_frameless(1000.1))] == [
            "advanced"]
        row = store.list_open_events()[0]
        assert row["observation_count"] == 2
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0] == 2

    def test_consecutive_observations_merge_into_one_event(self, env):
        store, proj = env
        for i in range(5):
            proj.observe(_obs(t=1000.0 + i * 2.0))      # 间隔 2s ≤ 归并窗
        assert len(store.list_open_events()) == 1
        row = store.get_event(store.list_open_events()[0]["event_id"])
        assert row["observation_count"] == 5

    def test_object_observation_enriches_but_not_required(self, env):
        store, proj = env
        proj.observe(_obs(t=1000.0, kind="change"))
        proj.observe(_obs(t=1002.0, kind="object", obj="person-7"))
        row = store.list_open_events()[0]
        assert json.loads(row["object_refs"]) == ["person-7"]
        assert sorted(json.loads(row["kinds_seen"])) == ["change", "object"]


class TestBoundaries:
    def test_gap_exceeds_merge_closes_and_reopens(self, env):
        store, proj = env
        proj.observe(_obs(t=1000.0))
        decisions = proj.observe(_obs(t=1000.0 + 11.0))  # 超过 10s 归并窗
        assert [d.action for d in decisions] == ["closed", "opened"]
        closed = store.get_event(decisions[0].event_id)
        assert closed["state"] == "closed"
        assert closed["end_reason"] == "quiesce_gap"
        assert closed["t_end"] == 1000.0          # 闭合于最后观察时刻
        assert len(store.list_open_events()) == 1

    def test_gap_exactly_at_window_still_merges(self, env):
        store, proj = env
        proj.observe(_obs(t=1000.0))
        decisions = proj.observe(_obs(t=1010.0))   # 恰在窗沿
        assert [d.action for d in decisions] == ["advanced"]

    def test_run_switch_closes_run_end_and_opens_new(self, env):
        store, proj = env
        proj.observe(_obs(run="run1", t=1000.0))
        decisions = proj.observe(_obs(run="run2", t=1002.0))
        assert [d.action for d in decisions] == ["closed", "opened"]
        assert store.get_event(
            decisions[0].event_id)["end_reason"] == "run_end"
        assert store.list_open_events()[0]["run_id"] == "run2"

    def test_tick_quiesce_closes_at_last_observation(self, env):
        store, proj = env
        proj.observe(_obs(t=1000.0))
        proj.observe(_obs(t=1004.0))
        assert proj.tick(now=1020.0) == []               # 未超 30s
        decisions = proj.tick(now=1035.0)
        assert [d.action for d in decisions] == ["closed"]
        row = store.get_event(decisions[0].event_id)
        assert row["end_reason"] == "quiesce_timeout"
        assert row["t_end"] == 1004.0

    def test_shutdown_closes_all_open_with_normal_reason(self, env):
        store, proj = env
        proj.observe(_obs(camera="cam1", t=1000.0))
        proj.observe(_obs(camera="cam2", t=2000.0))
        decisions = proj.shutdown()
        assert {d.action for d in decisions} == {"closed"}
        assert len(store.list_open_events()) == 0
        for d in decisions:
            assert store.get_event(d.event_id)["end_reason"] == "shutdown"

    def test_end_run_closes_only_matching_camera(self, env):
        store, proj = env
        proj.observe(_obs(camera="cam1", t=1000.0))
        assert proj.end_run("cam2", "run1") == []
        decisions = proj.end_run("cam1", "run1")
        assert len(decisions) == 1
        assert store.get_event(
            decisions[0].event_id)["end_reason"] == "run_end"


class TestLateArrivals:
    def test_late_observation_archived_without_reopening(self, env):
        """迟到观察绝不重开已闭合事件、不改写其边界——§4.3 硬边界。
        覆盖两种归档路径：时间窗命中与闭合后缓冲尾邻接。"""
        store, proj = env
        proj.observe(_obs(t=1000.0))                 # A: [1000,1000]
        proj.observe(_obs(t=1000.0 + 11.0))          # A 闭合，B 开放
        # 流水位推进到 B，之后的更早观察才是真正乱序。
        proj.observe(_obs(t=1011.0, frame="watermark"))
        first_id = None
        for row in store.conn.execute(
                "SELECT event_id FROM events WHERE state='closed'"):
            first_id = row["event_id"]
        before = dict(store.get_event(first_id))

        decisions = proj.observe(_obs(t=1000.5, frame="late-tail"))
        assert [d.action for d in decisions] == ["archived_late"]
        assert decisions[0].event_id == first_id     # 缓冲尾归入 A
        decisions = proj.observe(_obs(t=1000.0, frame="late-span"))
        assert decisions[0].action == "archived_late"
        assert decisions[0].event_id == first_id     # 窗内命中归入 A

        after = store.get_event(first_id)
        assert after["t_end"] == before["t_end"]
        assert after["end_reason"] == before["end_reason"]
        assert after["observation_count"] == before["observation_count"]
        roles = {store.attachment_of(
                     _obs(t=t, frame=f).observation_id)["role"]
                 for t, f in ((1000.5, "late-tail"), (1000.0, "late-span"))}
        assert roles == {"late_archive"}
        assert store.list_open_events()[0]["state"] == "open"  # B 不受波及

    def test_far_earlier_observation_archived_without_boundary_change(
            self, env):
        """时钟回跳类病态观察：远早于开放事件起点 → 只归档不改边界。"""
        store, proj = env
        proj.observe(_obs(t=1000.0))
        proj.observe(_obs(t=1002.0))          # 流水位推进
        before = dict(store.list_open_events()[0])
        decisions = proj.observe(_obs(t=1000.0 - 60.0, frame="clock-jump"))
        assert [d.action for d in decisions] == ["archived_late"]
        after = store.list_open_events()[0]
        assert after["t_start"] == before["t_start"]
        assert after["t_last"] == before["t_last"]
        assert after["observation_count"] == before["observation_count"]

    def test_late_within_open_run_extends_start_backward(self, env):
        store, proj = env
        proj.observe(_obs(t=1002.0))
        decisions = proj.observe(_obs(t=1000.0, frame="earlier"))
        assert [d.action for d in decisions] == ["advanced"]
        row = store.list_open_events()[0]
        assert row["t_start"] == 1000.0
        assert row["t_last"] == 1002.0             # 终点不回撤

    def test_late_old_run_observation_does_not_close_new_run(self, env):
        store, proj = env
        proj.observe(_obs(run="run1", t=1000.0))
        proj.observe(_obs(run="run2", t=1002.0))   # 切运行
        proj.observe(_obs(run="run2", t=1003.0))   # 流水位推进到新 run
        decisions = proj.observe(_obs(run="run1", t=1001.0,
                                      frame="run1-late"))
        # 落在 run1 开放→已闭合事件窗内 → 归档；绝不误闭 run2 事件
        assert [d.action for d in decisions] == ["archived_late"]
        open_row = store.list_open_events()[0]
        assert open_row["run_id"] == "run2"
        assert open_row["state"] == "open"

    def test_out_of_order_observation_in_closed_window_is_archived(self, env):
        """真正乱序（早于流水位）的观察才归档进旧事件，且不改写边界。"""
        store, proj = env
        proj.observe(_obs(t=1000.0))
        proj.observe(_obs(t=1011.0))
        closed = [dict(r) for r in store.conn.execute(
            "SELECT * FROM events WHERE state='closed'")]
        assert len(closed) == 1
        decisions = proj.observe(_obs(t=1000.5, frame="late"))
        assert [d.action for d in decisions] == ["archived_late"]
        assert decisions[0].event_id == closed[0]["event_id"]
        after = store.get_event(closed[0]["event_id"])
        assert after["t_end"] == closed[0]["t_end"]
        assert after["observation_count"] == closed[0]["observation_count"]

    def test_same_time_ordered_observation_uses_current_open_event(self, env):
        """同一时间的第二条真实观察按到达顺序处理，不被归档进旧事件。"""
        store, proj = env
        proj.observe(_obs(t=1000.0))
        proj.observe(_obs(t=1011.0))
        decisions = proj.observe(_obs(t=1011.0, frame="same-time-next"))
        assert [d.action for d in decisions] == ["advanced"]
        assert store.list_open_events()[0]["observation_count"] == 2

    def test_ordered_next_observation_after_close_opens_new_event(self, env):
        """正常流水位之后的新观察必须推进/开新，绝不归档进历史。"""
        store, proj = env
        proj.observe(_obs(t=1000.0))
        proj.observe(_obs(t=1011.0))                 # A 闭合，B 开放
        decisions = proj.observe(_obs(t=1012.0, frame="next"))
        assert [d.action for d in decisions] == ["advanced"]
        assert store.list_open_events()[0]["observation_count"] == 2

    def test_late_old_run_without_archive_window_is_unassigned(self, env):
        """旧 run 乱序观察无可归档窗时不得关闭当前 run 或伪造归属。"""
        store, proj = env
        proj.observe(_obs(run="run1", t=1000.0))
        proj.observe(_obs(run="run2", t=1002.0))
        proj.observe(_obs(run="run2", t=1003.0))
        # run1 只有 [1000,1000] 闭合；t=900 远在缓冲尾（1000+10）之外，
        # 且早于当前流水位 1003，属于无窗可归的旧运行乱序观察。
        decisions = proj.observe(_obs(run="run1", t=900.0,
                                      frame="run1-unassigned"))
        assert [d.action for d in decisions] == ["unassigned_late"]
        assert decisions[0].event_id is None
        assert store.attachment_of(decisions[0].observation_id) is None
        open_row = store.list_open_events()[0]
        assert open_row["run_id"] == "run2" and open_row["state"] == "open"


class TestTransactionalConsistency:
    def test_crash_during_projection_rolls_back_everything(self, env, monkeypatch):
        """回归：创建事件中途异常不得留下空事件或未归属观察。"""
        store, proj = env
        calls = {"n": 0}
        original = store.attach_observation

        def fail_on_first_attach(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated crash")
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "attach_observation", fail_on_first_attach)
        with pytest.raises(RuntimeError, match="simulated crash"):
            proj.observe(_obs(t=1000.0))
        assert store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0] == 0
        assert store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0] == 0
        assert store.conn.execute(
            "SELECT COUNT(*) FROM event_observations").fetchone()[0] == 0

        # 重试从干净状态开始，结果与未发生异常时一致。
        decisions = proj.observe(_obs(t=1000.0))
        assert [d.action for d in decisions] == ["opened"]
        event = store.get_event(decisions[0].event_id)
        assert event["observation_count"] == 1
        assert store.attachment_of(_obs(t=1000.0).observation_id)["role"] == \
            "member"

    def test_failure_after_event_insert_leaves_no_orphan(self, env, monkeypatch):
        store, proj = env
        original = store.advance_event

        def fail_advance(*args, **kwargs):
            raise RuntimeError("simulated advance failure")

        monkeypatch.setattr(store, "advance_event", fail_advance)
        with pytest.raises(RuntimeError, match="simulated advance failure"):
            proj.observe(_obs(t=1000.0))
        for table in ("events", "observations", "event_observations"):
            assert store.conn.execute(
                "SELECT COUNT(*) FROM %s" % table).fetchone()[0] == 0


class TestIdempotence:
    def test_duplicate_delivery_dropped(self, env):
        store, proj = env
        obs = _obs(t=1000.0)
        proj.observe(obs)
        row = store.list_open_events()[0]
        decisions = proj.observe(obs)              # 同一观察重投
        assert [d.action for d in decisions] == ["dropped_duplicate"]
        assert store.list_open_events()[0][
            "observation_count"] == row["observation_count"]

    def test_replay_after_crash_between_record_and_attach(self, env):
        """崩溃窗口：观察已落库未归属——重放必须正确续接，不丢不重。"""
        store, proj = env
        obs = _obs(t=1000.0)
        store.record_observation(obs)              # 模拟崩溃于归属前
        decisions = proj.observe(obs)
        assert [d.action for d in decisions] == ["opened"]
        assert store.get_event(decisions[0].event_id)[
            "observation_count"] == 1

    def test_full_stream_replay_yields_same_event_identity(self, tmp_path):
        stream = [_obs(t=1000.0 + i * 2.0) for i in range(4)]
        ids = []
        for _ in range(2):                         # 两座全新库重放同一流
            with EventStore(tmp_path / ("r%d.db" % len(ids))) as store:
                proj = EventProjector(store)
                last = None
                for obs in stream:
                    out = proj.observe(obs)
                    last = out[-1]
                ids.append(last.event_id)
        assert ids[0] == ids[1]

    def test_event_identity_deterministic(self):
        a = event_identity("cam1", "run1", "obs-x")
        assert a == event_identity("cam1", "run1", "obs-x")
        assert a != event_identity("cam1", "run2", "obs-x")


class TestGuardrails:
    def test_rejects_non_observation_input(self, env):
        _, proj = env
        with pytest.raises(TypeError):
            proj.observe({"kind": "change"})

    def test_rejects_non_positive_time_window(self, tmp_path):
        with EventStore(tmp_path / "e.db") as store:
            with pytest.raises(ValueError):
                EventProjector(store, merge_gap_s=0)
            with pytest.raises(ValueError):
                EventProjector(store, quiesce_s=-1)

    def test_shutdown_rejects_abnormal_reason(self, env):
        _, proj = env
        with pytest.raises(ValueError):
            proj.shutdown(reason="crash_recovery")

    def test_crash_recovery_via_store_batch_close(self, env):
        """异常遗留的闭合路径在装配根启动时执行，原因如实为
        crash_recovery（§7：崩溃恢复只用于异常遗留）。"""
        store, proj = env
        proj.observe(_obs(camera="cam1", t=1000.0))
        proj.observe(_obs(camera="cam2", t=2000.0))
        assert store.close_all_open("crash_recovery") == 2
        for row in store.conn.execute(
                "SELECT * FROM events WHERE state='closed'"):
            assert row["end_reason"] == "crash_recovery"
