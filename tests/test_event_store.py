"""EventStore（新运行时事件库 schema v2）测试：迁移钉版、幂等、生命周期、
迟到归档、证据完整性、持久化重开。

全部合成 SQLite（tmp_path），不碰旧库与本机资产；对应收敛设计 §5.1。
"""

import json

import pytest

import scam.event_store as es
from scam.event_store import SCHEMA_VERSION, EventStore, init_schema
from scam.observation import Observation


def _obs(oid="o1", camera="cam1", run="run1", t=1000.0, kind="change",
         obj=None, payload=None):
    return Observation.build(camera_id=camera, run_id=run, kind=kind,
                             observed_at=t, frame_id=oid,
                             object_ref=obj, payload=payload or {})


@pytest.fixture()
def store(tmp_path):
    with EventStore(tmp_path / "events.db") as s:
        yield s


class TestSchema:
    def test_init_idempotent_and_version_pinned(self, tmp_path):
        import scam.event_store as esmod
        conn = esmod.connect(tmp_path / "db.sqlite")
        init_schema(conn)
        init_schema(conn)               # 幂等
        assert conn.execute(
            "PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        conn.close()

    def test_future_version_rejected(self, tmp_path):
        conn = es.connect(tmp_path / "db.sqlite")
        init_schema(conn)
        conn.execute("PRAGMA user_version=99")
        conn.commit()
        conn.close()
        conn = es.connect(tmp_path / "db.sqlite")
        with pytest.raises(RuntimeError, match="版本不符"):
            init_schema(conn)
        conn.close()

    def test_missing_column_refuses_to_continue(self, tmp_path):
        conn = es.connect(tmp_path / "db.sqlite")
        conn.execute(
            "CREATE TABLE events (event_id TEXT PRIMARY KEY,"
            " camera_id TEXT NOT NULL)")       # 残缺结构
        with pytest.raises(RuntimeError, match="缺列"):
            init_schema(conn)
        conn.close()

    def test_new_store_physical_file_separate_from_legacy(self, tmp_path):
        with EventStore(tmp_path / "v2.db"):
            pass
        assert (tmp_path / "v2.db").exists()

    def test_observation_stream_watermark(self, store):
        assert store.latest_observed_at("cam1") is None
        store.record_observation(_obs(t=1000.0, oid="f1"))
        store.record_observation(_obs(t=1003.0, oid="f2"))
        assert store.latest_observed_at("cam1") == 1003.0
        assert store.latest_observed_at("cam2") is None


class TestObservations:
    def test_record_and_get(self, store):
        obs = _obs(payload={"score": 0.3})
        assert store.record_observation(obs) is True
        row = store.get_observation(obs.observation_id)
        assert row["kind"] == "change"
        assert json.loads(row["payload"])["score"] == 0.3
        assert json.loads(row["evidence_refs"]) == []

    def test_record_idempotent(self, store):
        obs = _obs()
        assert store.record_observation(obs, received_at=111.0) is True
        assert store.record_observation(obs, received_at=222.0) is False
        assert store.get_observation(
            obs.observation_id)["received_at"] == 111.0   # 行不变


class TestEventLifecycle:
    def test_open_advance_close_full_cycle(self, store):
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        store.advance_event("e1", t_last=1005.0, t_start=1005.0,
                            kind="change", object_ref="obj-9")
        store.advance_event("e1", t_last=1010.0, kind="motion")
        row = store.get_event("e1")
        assert row["state"] == "open"
        assert row["observation_count"] == 2
        assert json.loads(row["kinds_seen"]) == ["change", "motion"]
        assert json.loads(row["object_refs"]) == ["obj-9"]
        assert store.close_event("e1", 1010.0, "quiesce_timeout") is True
        row = store.get_event("e1")
        assert row["state"] == "closed"
        assert row["end_reason"] == "quiesce_timeout"

    def test_advance_monotonic_time(self, store):
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        store.advance_event("e1", t_last=1005.0)
        store.advance_event("e1", t_last=1003.0)          # 乱序不回撤终点
        store.advance_event("e1", t_start=1002.0)         # 起点可回撤
        row = store.get_event("e1")
        assert row["t_start"] == 1000.0
        assert row["t_last"] == 1005.0

    def test_close_rejects_bad_inputs(self, store):
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        with pytest.raises(ValueError):
            store.close_event("e1", 999.0, "quiesce_timeout")
        with pytest.raises(ValueError):
            store.close_event("e1", 1000.0, "mystery")
        assert store.close_event("e1", 1000.0, "shutdown") is True
        assert store.close_event("e1", 1000.0, "shutdown") is False

    def test_advance_or_close_on_missing_or_closed_is_false(self, store):
        assert store.advance_event("ghost", t_last=1.0) is False
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        store.close_event("e1", 1000.0, "run_end")
        assert store.advance_event("e1", t_last=1001.0) is False

    def test_one_open_event_per_camera_enforced(self, store):
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        with pytest.raises(RuntimeError, match="唯一开放"):
            store.open_event("e2", "cam1", "run1", "o2", 1001.0)
        store.open_event("e2", "cam2", "run1", "o2", 1001.0)  # 他机不受限

    def test_close_all_open_terminates_at_last_observation(self, store):
        for cam, t in (("cam1", 1000.0), ("cam2", 2000.0)):
            eid = "e-" + cam
            store.open_event(eid, cam, "run1", "o-" + cam, t)
            store.advance_event(eid, t_last=t + 5.0)
        assert store.close_all_open("shutdown") == 2
        for cam, t in (("cam1", 1005.0), ("cam2", 2005.0)):
            row = store.get_event("e-" + cam)
            assert row["state"] == "closed"
            assert row["t_end"] == t               # 终止=最后观察时刻


class TestSpanningAndAttachment:
    def test_find_events_spanning_closed_and_open(self, store):
        store.open_event("e1", "cam1", "run1", "o1", 1000.0)
        store.advance_event("e1", t_last=1000.0)
        store.close_event("e1", 1000.0, "quiesce_gap")
        store.open_event("e2", "cam1", "run1", "o2", 1100.0)
        hits = store.find_events_spanning("cam1", 1000.0)
        ids = {row["event_id"] for row in hits}
        assert "e1" in ids and "e2" not in ids      # 1100 之后才开放 e2
        hits = store.find_events_spanning("cam1", 1100.0)
        assert {row["event_id"] for row in hits} == {"e2"}
        assert store.find_events_spanning("cam1", 999.0) == []

    def test_attach_roles_unique_per_pair(self, store):
        obs = _obs()
        store.record_observation(obs)
        store.open_event("e1", "cam1", "run1", obs.observation_id, 1000.0)
        assert store.attach_observation(
            "e1", obs.observation_id, "member") is True
        assert store.attach_observation(
            "e1", obs.observation_id, "late_archive") is False  # 不改角色
        assert store.attachment_of(obs.observation_id)["role"] == "member"

    def test_attach_rejects_unknown_role(self, store):
        obs = _obs()
        store.record_observation(obs)
        store.open_event("e1", "cam1", "run1", obs.observation_id, 1000.0)
        with pytest.raises(ValueError):
            store.attach_observation("e1", obs.observation_id, "shadow")


class TestEvidence:
    def test_record_and_state_transitions(self, store):
        assert store.record_evidence(
            "ev1", "cam1", "frame", "storage/frames/f1.jpg",
            "a" * 64, 1024, t_start=1000.0, source="vus_adapter") is True
        assert store.record_evidence(
            "ev1", "cam1", "frame", "storage/frames/f1.jpg",
            "a" * 64, 1024) is False                  # 幂等
        assert store.mark_evidence_state("ev1", "corrupt") is True
        assert store.mark_evidence_state(
            "no-such-evidence", "corrupt") is False      # 行不存在
        with pytest.raises(ValueError):
            store.mark_evidence_state("ev1", "gone")     # 未知状态必须抛错

    def test_record_rejects_bad_inputs(self, store):
        with pytest.raises(ValueError):
            store.record_evidence("ev1", "cam1", "audio", "p", "h", 1)
        with pytest.raises(ValueError):
            store.record_evidence("ev1", "cam1", "frame", "p", "h", -1)


class TestPersistence:
    def test_reopen_preserves_state(self, tmp_path):
        path = tmp_path / "events.db"
        with EventStore(path) as store:
            obs = _obs()
            store.record_observation(obs)
            store.open_event("e1", "cam1", "run1", obs.observation_id,
                             1000.0)
            store.advance_event("e1", t_last=1004.0, kind="change")
        with EventStore(path) as store:
            row = store.get_event("e1")
            assert row["state"] == "open"
            assert row["observation_count"] == 1
            assert store.get_observation(
                obs.observation_id) is not None
