"""用户反馈学习（闭环第 7、8 步）：标误报 → 相同情形不再打扰；改名 → 沿用。

安全边界同样要测：情形不同不静默、出现新对象立即恢复、规则升级永不静默、
可撤销、事件事实照常落库。
"""

from __future__ import annotations

import json
import threading
import urllib.request

import numpy as np

from scam import convergence_feedback as feedback
from scam.convergence_notify import ConvergenceNotifier
from scam.event_store import EventStore
from scam.observation import Observation
from scam.server import WorkbenchServer, WorkbenchState
from scam.win11_convergence import ConvergenceRuntime


GRAY = np.full((120, 160, 3), 90, dtype=np.uint8)
WHITE = np.full((120, 160, 3), 250, dtype=np.uint8)
TOP_LEFT = [{"bbox": [2, 2, 8, 8], "area": 64}]
BOTTOM_RIGHT = [{"bbox": [30, 22, 8, 6], "area": 48}]
SIZE = [30, 40]


class NullAdapter:
    def read(self):
        return False, []

    def close(self):
        pass


class Outlet:
    def __init__(self):
        self.published = []

    def publish(self, payload):
        self.published.append(payload)
        return True

    def stop(self):
        pass

    def status(self):
        return {}


def _runtime(tmp_path):
    return ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events-v3.db"),
        adapter_factory=lambda _camera: NullAdapter())


def _open(runtime, t, *, frame=GRAY, boxes=TOP_LEFT, run="run1"):
    """经真实投影器开一个事件，再走运行时的打开流程。"""
    obs = Observation.build(
        camera_id="cam1", run_id=run, kind="motion", observed_at=t,
        frame_id="f%s" % t,
        payload={"boxes": boxes, "fast_size": SIZE,
                 "vus_event_type": "motion_start"})
    decisions = runtime.projector.observe(obs)
    event_id = [d.event_id for d in decisions if d.action == "opened"][0]
    runtime._on_event_opened("cam1", event_id, frame, t, [obs])
    return event_id


def _close_all(runtime):
    runtime.store.close_all_open("manual_close")


def _initial(runtime, event_id):
    rows = [dict(r) for r in runtime.store.notifications_of(event_id)
            if r["kind"] == "initial_fact"]
    for row in rows:
        row["payload"] = json.loads(row["payload"] or "{}")
    return rows


def _mark(runtime, event_id, **kwargs):
    result = feedback.record_feedback(runtime.store.conn, event_id, **kwargs)
    assert result["status"] == "recorded"


def test_same_situation_after_misreport_is_quiet_and_skips_model(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    assert not _initial(runtime, first)[0]["payload"].get("quiet")
    _close_all(runtime)
    _mark(runtime, first, misreport=True)

    second = _open(runtime, 2000.0)
    note = _initial(runtime, second)[0]
    assert note["payload"]["quiet"] is True
    assert note["payload"]["quiet_by_event"] == first
    # 事件事实照常落库，只是不推送、不花模型钱。
    assert runtime.store.get_event(second) is not None
    assert second in runtime._quiet_pending
    assert runtime.understanding.status().get("submitted", 0) in (0, None)
    assert runtime.status()["learning"]["quiet"] == 1
    runtime.stop()


def test_notifier_skips_quiet_but_still_pushes_normal(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)
    _open(runtime, 2000.0)
    runtime.stop()
    notifier = ConvergenceNotifier(str(tmp_path / "events-v3.db"),
                                   {"webhook": {"url": "http://x"}})
    notifier.webhook = Outlet()
    notifier.round()
    assert [p["event_id"] for p in notifier.webhook.published] == [first]


def test_different_scene_or_region_is_not_suppressed(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)

    other_scene = _open(runtime, 2000.0, frame=WHITE)
    assert not _initial(runtime, other_scene)[0]["payload"].get("quiet")
    _close_all(runtime)
    other_place = _open(runtime, 3000.0, boxes=BOTTOM_RIGHT)
    assert not _initial(runtime, other_place)[0]["payload"].get("quiet")
    runtime.stop()


def test_new_object_class_lifts_quiet_and_resumes_understanding(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)
    second = _open(runtime, 2000.0)
    assert second in runtime._quiet_pending

    person = Observation.build(
        camera_id="cam1", run_id="run1", kind="object", observed_at=2001.0,
        frame_id="f2001", object_ref="t1",
        payload={"cls": "person", "conf": 0.9})
    fresh = runtime._recheck_quiet("cam1", [person], GRAY)
    assert fresh == ["person"]
    notes = _initial(runtime, second)
    lifted = [n for n in notes if n["dedupe_key"] == "unquiet"]
    assert len(lifted) == 1 and not lifted[0]["payload"].get("quiet")
    assert second not in runtime._quiet_pending
    assert feedback.learning_state(runtime.store.conn, second)["quiet"] is False
    # 再来一次同类对象不重复提醒。
    assert runtime._recheck_quiet("cam1", [person], GRAY) is None
    runtime.stop()


def test_class_present_at_misreport_does_not_lift_quiet(tmp_path):
    runtime = _runtime(tmp_path)
    cat = Observation.build(
        camera_id="cam1", run_id="run1", kind="object", observed_at=999.0,
        frame_id="f999", object_ref="c1", payload={"cls": "cat"})
    runtime.store.record_observation(cat)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)
    second = _open(runtime, 2000.0)
    cat2 = Observation.build(
        camera_id="cam1", run_id="run1", kind="object", observed_at=2001.0,
        frame_id="f2001", object_ref="c1", payload={"cls": "cat"})
    assert runtime._recheck_quiet("cam1", [cat2]) is None
    assert feedback.learning_state(runtime.store.conn, second)["quiet"] is True
    runtime.stop()


def test_undo_misreport_stops_learning(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True, now=1500.0)
    _mark(runtime, first, misreport=False, now=1600.0)
    second = _open(runtime, 2000.0)
    assert not _initial(runtime, second)[0]["payload"].get("quiet")
    runtime.stop()


def test_expired_learning_does_not_apply(tmp_path):
    runtime = _runtime(tmp_path)
    runtime.feedback_ttl_s = 10.0
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True, now=1.0)
    second = _open(runtime, 2000.0)
    assert not _initial(runtime, second)[0]["payload"].get("quiet")
    runtime.stop()


def test_rename_is_reused_for_same_situation(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, display_name="快递员送件")
    second = _open(runtime, 2000.0)
    note = _initial(runtime, second)[0]
    assert note["payload"]["label"] == "快递员送件"
    assert "快递员送件" in note["text"]
    # 命名不等于误报：照常推送。
    assert not note["payload"].get("quiet")
    runtime.stop()


def test_rule_escalation_is_never_quiet(tmp_path):
    runtime = _runtime(tmp_path)
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)
    second = _open(runtime, 2000.0)
    runtime.store.add_notification("rule:x", second, "escalation",
                                   "规则触发", dedupe_key="x",
                                   created_at=2000.5)
    runtime.stop()
    notifier = ConvergenceNotifier(str(tmp_path / "events-v3.db"),
                                   {"webhook": {"url": "http://x"}})
    notifier.webhook = Outlet()
    notifier.round()
    kinds = [(p["event_id"], p["kind"]) for p in notifier.webhook.published]
    assert (second, "escalation") in kinds
    assert (second, "initial_fact") not in kinds


def test_feedback_validation_and_idempotency(tmp_path):
    runtime = _runtime(tmp_path)
    event_id = _open(runtime, 1000.0)
    conn = runtime.store.conn
    assert feedback.record_feedback(conn, event_id)["status"] == \
        "invalid_feedback"
    assert feedback.record_feedback(conn, "nope", misreport=True)["status"] \
        == "event_not_found"
    assert feedback.record_feedback(
        conn, event_id, display_name="x" * 17)["status"] == "invalid_feedback"
    first = feedback.record_feedback(conn, event_id, misreport=True,
                                     request_id="r1")
    again = feedback.record_feedback(conn, event_id, misreport=True,
                                     request_id="r1")
    assert first["status"] == "recorded" and again["status"] == "idempotent"
    assert len(feedback.feedback_rows(conn, event_id)) == 1
    runtime.stop()


def test_workbench_feedback_goes_to_convergence_db(tmp_path):
    runtime = _runtime(tmp_path)
    event_id = _open(runtime, 1000.0)
    runtime.stop()
    state = WorkbenchState(str(tmp_path / "legacy.db"))
    state.convergence_db = str(tmp_path / "events-v3.db")
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % (server.server_address[1],)
    try:
        request = urllib.request.Request(
            base + "/api/event-facts/feedback", method="POST",
            data=json.dumps({"event_id": event_id, "misreport": True,
                             "display_name": "树影晃动"}).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
        assert result["status"] == "recorded"
        with urllib.request.urlopen(base + "/api/event-facts/" + event_id,
                                    timeout=5) as response:
            detail = json.loads(response.read().decode("utf-8"))
        assert detail["user_feedback_write_supported"] is True
        assert detail["user_feedback_current"] == {
            "display_name": "树影晃动", "misreport": True}
        assert len(detail["user_feedback"]) == 1
        listing = state.list_event_facts_v2()
        rows = listing.get("events") if isinstance(listing, dict) else listing
        row = [r for r in rows if r["event_id"] == event_id][0]
        assert row["learning"]["user_misreport"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_signature_helpers():
    assert feedback.scene_distance(feedback.scene_vector(GRAY),
                                   feedback.scene_vector(GRAY)) == 0
    assert feedback.scene_distance(feedback.scene_vector(GRAY),
                                   feedback.scene_vector(WHITE)) > 5
    cells = feedback.regions_from_boxes(TOP_LEFT, SIZE)
    assert cells == {0, 1, 4, 5}   # 框跨过网格线，四个格都算
    assert feedback.region_overlap(set(), set()) == 1.0
    assert feedback.region_overlap({0}, set()) == 0.0


# ------------------------------------------------------------ 推送分级

def _policy_runtime(tmp_path, push, detects=True):
    runtime = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events-v3.db"),
        adapter_factory=lambda _camera: NullAdapter(),
        notify_cfg={"push": push})
    runtime._camera_detects["cam1"] = detects
    return runtime


def _person(t):
    return Observation.build(
        camera_id="cam1", run_id="run1", kind="object", observed_at=t,
        frame_id="f%s" % t, object_ref="p1",
        payload={"cls": "person", "conf": 0.9})


def test_auto_policy_keeps_pixel_change_in_workbench_until_object(tmp_path):
    runtime = _policy_runtime(tmp_path, "auto")
    event_id = _open(runtime, 1000.0)
    first = _initial(runtime, event_id)[0]
    assert first["payload"]["quiet"] is True
    assert first["payload"]["quiet_reason"] == "no_object_yet"
    # 纯画面变化仍然照常理解（不是误报，只是不打扰）。
    assert event_id not in runtime._quiet_pending
    assert runtime._push_object_arrival("cam1", [_person(1001.0)]) == \
        ["person"]
    pushed = [n for n in _initial(runtime, event_id)
              if n["dedupe_key"] == "object"]
    assert len(pushed) == 1 and not pushed[0]["payload"].get("quiet")
    assert "person" in pushed[0]["text"]
    # 同一事件只推一次。
    assert runtime._push_object_arrival("cam1", [_person(1002.0)]) is None
    runtime.stop()


def test_object_already_present_pushes_immediately(tmp_path):
    runtime = _policy_runtime(tmp_path, "objects")
    runtime.store.record_observation(_person(999.5))
    event_id = _open(runtime, 1000.0)
    assert not _initial(runtime, event_id)[0]["payload"].get("quiet")
    assert runtime._push_object_arrival("cam1", [_person(1001.0)]) is None
    runtime.stop()


def test_without_detector_objects_policy_falls_back_to_all(tmp_path):
    """没有检测器还“检出对象才推”= 永远不推；不打扰不能以漏报为代价。"""
    runtime = _policy_runtime(tmp_path, "objects", detects=False)
    event_id = _open(runtime, 1000.0)
    assert not _initial(runtime, event_id)[0]["payload"].get("quiet")
    runtime.stop()


def test_all_policy_pushes_every_change(tmp_path):
    runtime = _policy_runtime(tmp_path, "all")
    event_id = _open(runtime, 1000.0)
    assert not _initial(runtime, event_id)[0]["payload"].get("quiet")
    runtime.stop()


def test_rules_policy_keeps_initial_quiet_but_rules_go_out(tmp_path):
    runtime = _policy_runtime(tmp_path, "rules")
    event_id = _open(runtime, 1000.0)
    assert _initial(runtime, event_id)[0]["payload"]["quiet_reason"] == \
        "rules_only"
    runtime.store.add_notification("rule:y", event_id, "escalation",
                                   "规则触发", dedupe_key="y",
                                   created_at=1000.5)
    runtime.stop()
    notifier = ConvergenceNotifier(str(tmp_path / "events-v3.db"),
                                   {"webhook": {"url": "http://x"}})
    notifier.webhook = Outlet()
    notifier.round()
    assert [p["kind"] for p in notifier.webhook.published] == ["escalation"]


def test_misreport_quiet_event_does_not_push_known_object(tmp_path):
    """误报情形里本来就有的对象，不能借“检出对象”再推一次。"""
    runtime = _policy_runtime(tmp_path, "auto")
    runtime.store.record_observation(_person(999.5))
    first = _open(runtime, 1000.0)
    _close_all(runtime)
    _mark(runtime, first, misreport=True)
    runtime.store.record_observation(_person(1999.5))
    second = _open(runtime, 2000.0)
    assert feedback.learning_state(runtime.store.conn, second)["quiet"]
    assert runtime._recheck_quiet("cam1", [_person(2001.0)]) is None
    assert runtime._misreport_quiet("cam1") is True
    runtime.stop()


def test_config_rejects_unknown_push_policy():
    from scam.config import _validate_notify
    assert _validate_notify({"notify": {"push": "objects"}}) == []
    assert _validate_notify({"notify": {"push": "loud"}})


# ------------------------------------------------------------ VUS 按相机参数

def test_vus_pipeline_config_is_validated():
    import pytest
    from scam.vus_adapter import VusContractError, validate_pipeline_config
    assert validate_pipeline_config(None) is None
    assert validate_pipeline_config({"motion_thresh": 30,
                                     "keyframe_interval_hz": 0.5}) == {
        "motion_thresh": 30, "keyframe_interval_hz": 0.5}
    for bad in ({"motion_tresh": 30}, {"motion_thresh": 999},
                {"motion_thresh": 2.5}, {"fast_scale": True}, [1]):
        with pytest.raises(VusContractError):
            validate_pipeline_config(bad)


def test_venue_validation_reports_bad_vus_config():
    from scam.config import validate_venue
    venue = {"cameras": [{"id": "c1", "source": "0",
                          "detector": {"engine": "none"},
                          "vus": {"motion_tresh": 30}}]}
    errors = validate_venue(venue)
    assert any("motion_tresh" in e for e in errors)
