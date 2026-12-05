"""运行时检测故障在工作台可见（第 48 轮）。

覆盖四类错误，全部经**真实装配**（build_runtime + start）与
**真实 API 投影**（ui_api.camera_rows），不是直调 plan_detector：
  1. 缺失模型      detector_missing
  2. 未知权重      detector_unknown_weight
  3. 类别不兼容    detector_class_mismatch
  4. 实际加载失败  detector_load_failed（损坏的 ONNX，不是文件不存在）

关键概念：runtime snapshot 的 online 语义 = **有帧**（不是"源已打开"）。
相机线程异步产出首帧，断言前必须等到首帧，否则会把"还没读到帧"误判成故障。
"""

from __future__ import annotations

import time

import pytest


PERSON = "models/rtmdet-n-person.onnx"
MISSING = "models/definitely-not-here.onnx"
UNKNOWN = "models/person-detector.onnx"
MEDIA = "work/bench-material/Burglary033_slow1fps.mp4"


def _cam(cid, model, classes, source=MEDIA):
    return {"id": cid, "name": cid, "enabled": True,
            "source": source, "source_kind": "file",
            "detector": {"engine": "onnx", "model": model,
                         "classes": classes},
            "grid": {"rows": 18, "cols": 22}, "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}]}


def _preview(cid, source=MEDIA):
    return {"id": cid, "name": cid, "enabled": True,
            "source": source, "source_kind": "file",
            "detector": {"engine": "none"},
            "grid": {"rows": 18, "cols": 22}, "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}]}


@pytest.fixture()
def broken_onnx(tmp_path):
    """文件存在但内容不是合法 ONNX：触发**实际加载失败**路径。"""
    path = tmp_path / "corrupted.onnx"
    path.write_bytes(b"\x00" * 32 + b"not-an-onnx-graph" * 8)
    return str(path)


class _Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.created = []

    def make(self, cameras):
        from scam.event_store import EventStore
        from scam.server import WorkbenchState
        from scam.win11_convergence import build_runtime

        db = str(self.tmp / ("events_%d.db" % len(self.created)))
        venue = {"version": "0.3", "policy_defaults": "generic",
                 "venue": "win11-workstation", "cameras": cameras}
        runtime = build_runtime(venue, cameras, event_db=db,
                                baseline_db=str(self.tmp / "base.db"))
        runtime.start()
        EventStore(db).close()
        state = WorkbenchState(str(self.tmp / "legacy.db"))
        state.convergence_db = db
        state.runtime = runtime
        self.created.append(runtime)
        return state

    def wait_online(self, state, camera_id, timeout=10.0):
        deadline = time.monotonic() + timeout
        runtime = state.runtime
        while time.monotonic() < deadline:
            if runtime.latest_frame(camera_id) is not None:
                return True
            time.sleep(0.05)
        return False

    def close(self):
        for runtime in self.created:
            try:
                runtime.stop()
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture()
def env(tmp_path):
    holder = _Env(tmp_path)
    try:
        yield holder
    finally:
        holder.close()


def _rows(state):
    from scam import ui_api
    return {row["id"]: row for row in ui_api.camera_rows(state)}


def _rows_online(env, state, *camera_ids):
    for camera_id in camera_ids:
        assert env.wait_online(state, camera_id), (
            "相机线程未产出首帧：%s" % camera_id)
    return _rows(state)


# ============ 一、四类错误经真实装配 + API 投影 ============

def test_missing_model_is_visible_through_api(env):
    state = env.make([_cam("c1", MISSING, ["person"])])
    row = _rows(state)["c1"]
    assert row["detector_issue"] == "detector_missing"
    assert row["capability"] == "detector_unavailable"
    assert row["detector_detail"]


def test_unknown_weight_is_visible_through_api(env):
    state = env.make([_cam("c1", UNKNOWN, ["person"])])
    row = _rows(state)["c1"]
    assert row["detector_issue"] == "detector_unknown_weight"


def test_class_mismatch_is_visible_through_api(env):
    state = env.make([_cam("c1", PERSON, ["person", "car"])])
    row = _rows(state)["c1"]
    assert row["detector_issue"] == "detector_class_mismatch"


def test_real_load_failure_is_visible_through_api(env, broken_onnx):
    """文件存在但损坏 → detector_load_failed，**不是** missing。"""
    state = env.make([_cam("c1", broken_onnx, ["person"])])
    row = _rows(state)["c1"]
    assert row["detector_issue"] == "detector_load_failed", row
    assert row["detector_issue"] != "detector_missing"


# ============ 二、画面在线 ≠ 检测可用 ============

def test_online_with_detector_failure_is_not_reported_as_online(env):
    state = env.make([_cam("c1", MISSING, ["person"])])
    row = _rows_online(env, state, "c1")["c1"]
    assert row["online"] is True, "有帧即画面在线"
    assert row["state"] == "detector_unavailable", row["state"]
    assert row["detector_unavailable"] is True


def test_detector_failure_is_not_reported_as_offline(env):
    state = env.make([_cam("c1", MISSING, ["person"])])
    row = _rows_online(env, state, "c1")["c1"]
    assert row["state"] != "offline", "检测故障不是相机断线"
    assert row["online"] is True


def test_healthy_camera_unchanged(env):
    state = env.make([_cam("good", PERSON, ["person"])])
    row = _rows_online(env, state, "good")["good"]
    assert row["state"] == "online", row["state"]
    assert row["capability"] == "alerting"
    assert row["detector_unavailable"] is False


def test_preview_camera_reports_monitor_only(env):
    state = env.make([_preview("p1")])
    row = _rows(state)["p1"]
    assert row["monitor_only"] is True
    assert row["capability"] == "monitor_only"


# ============ 三、坏相机不拖垮正常相机 ============

def test_broken_camera_does_not_affect_healthy(env, broken_onnx):
    state = env.make([
        _cam("good", PERSON, ["person"]),
        _cam("bad", MISSING, ["person"]),
        _cam("corrupt", broken_onnx, ["person"]),
        _cam("mismatch", PERSON, ["person", "car"]),
        _preview("preview"),
    ])
    rows = _rows_online(env, state, "good")
    assert rows["good"]["state"] == "online"
    assert rows["good"]["capability"] == "alerting"
    assert rows["bad"]["detector_issue"] == "detector_missing"
    assert rows["corrupt"]["detector_issue"] == "detector_load_failed"
    assert rows["mismatch"]["detector_issue"] == "detector_class_mismatch"
    assert rows["preview"]["capability"] == "monitor_only"


# ============ 四、换成有效配置并重启后错误消失 ============

def test_error_state_clears_after_fix_and_restart(env):
    from scam import ui_api

    bad = env.make([_cam("c1", MISSING, ["person"])])
    bad_rows = ui_api.camera_rows(bad)
    assert bad_rows[0]["detector_issue"] == "detector_missing"

    good = env.make([_cam("c1", PERSON, ["person"])])
    row = _rows_online(env, good, "c1")["c1"]
    assert row["state"] == "online", row
    assert row["capability"] == "alerting"
    assert row["detector_issue"] is None


# ============ 五、字段不只在 /api/health 可见 ============

def test_detector_fields_present_in_camera_rows(env):
    """/api/cameras 走的正是 camera_rows；四类字段必须在行里。"""
    state = env.make([_cam("c1", MISSING, ["person"])])
    row = _rows(state)["c1"]
    for key in ("capability", "detector_unavailable", "detector_issue",
                "detector_detail", "monitor_only"):
        assert key in row, key
