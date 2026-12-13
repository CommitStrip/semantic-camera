"""首页与全局状态：检测故障可见性（第 49 轮）。

覆盖 runtime -> API 投影 -> 页面消费 的完整链，四类状态：
  正常 / 画面在线但检测不可用 / 视频断线 / 仅预览

后端断言走真实 build_runtime + start() + ui_api.snapshots()；
前端消费断言按源码契约（项目无 JS 单测框架），真实渲染由浏览器验证覆盖。
"""

from __future__ import annotations

import time

import pytest


PERSON = "models/rtmdet-n-person.onnx"
MISSING = "models/definitely-not-here.onnx"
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


def _disabled(cid, source=MEDIA):
    cam = _cam(cid, PERSON, ["person"], source)
    cam["enabled"] = False
    return cam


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
        while time.monotonic() < deadline:
            if state.runtime.latest_frame(camera_id) is not None:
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


def _snap(state):
    from scam import ui_api
    payload = ui_api.snapshots(state)
    return {item["camera"]: item for item in payload["snapshots"]}


# ==================== 一、/api/snapshots 的预览地址 ====================

def test_detector_unavailable_still_has_preview_url(env):
    """画面在线但检测不可用：必须继续给预览地址，不能丢画面。"""
    state = env.make([_cam("c1", MISSING, ["person"])])
    assert env.wait_online(state, "c1"), "相机线程未产出首帧"
    item = _snap(state)["c1"]
    assert item["state"] == "detector_unavailable", item["state"]
    assert item["url"], "检测故障不能让预览地址变空"
    assert item["online"] is True


def test_detector_unavailable_carries_reason(env):
    state = env.make([_cam("c1", MISSING, ["person"])])
    item = _snap(state)["c1"]
    assert item["detector_issue"] == "detector_missing"
    assert item["detector_detail"]
    assert item["detector_unavailable"] is True


def test_online_still_has_preview(env):
    state = env.make([_cam("good", PERSON, ["person"])])
    assert env.wait_online(state, "good")
    item = _snap(state)["good"]
    assert item["state"] == "online"
    assert item["url"]
    assert item["capability"] == "alerting"


def test_offline_state_has_no_preview():
    """视频断线：地址为空（保留原有语义）。

    用纯函数构造该行而不是起 runtime：源打不开时 build_runtime/start 会
    直接抛 ConvergenceStartupError（既有行为），那不是"运行中变成断线"。
    这里直接验证 snapshots() 对 offline 行的投影规则。
    """
    from scam.ui_api import snapshots

    class _FakeRuntime:
        def snapshot(self):
            return {"cameras": [{"camera": "c1", "online": False,
                                 "has_frame": False, "state": "offline",
                                 "capability": "alerting"}]}

    class _FakeState:
        runtime = _FakeRuntime()

        def cameras(self):
            return [{"id": "c1"}]

        def cameras_result(self):
            return {"ok": True, "cameras": [{"id": "c1"}]}

    payload = snapshots(_FakeState())
    item = payload["snapshots"][0]
    assert item["state"] == "offline"
    assert item["url"] is None, "断线不该给预览地址"


def test_preview_mode_semantics_unchanged(env):
    """仅预览：不算检测可用，也不假装在线检测。"""
    state = env.make([_preview("p1")])
    item = _snap(state)["p1"]
    assert item["monitor_only"] is True
    assert item["capability"] == "monitor_only"


def test_disabled_semantics_unchanged(tmp_path):
    """停用相机：状态仍是 disabled，不被检测逻辑改变。

    build_runtime 会在装配前过滤掉 enabled=False 的相机（既有行为），
    所以这里用真实配置文件 + 状态投影函数验证。
    """
    import json

    from scam.ui_api import camera_rows

    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"cameras": [
        {"id": "d1", "enabled": False,
         "detector": {"engine": "none"}}]}, ensure_ascii=False),
        encoding="utf-8")

    class _FakeState:
        runtime = None
        config_path = str(config)

        def cameras(self):
            return [{"id": "d1"}]

        def cameras_result(self):
            return {"ok": True, "cameras": [{"id": "d1"}]}

    rows = camera_rows(_FakeState())
    row = {r["id"]: r for r in rows}["d1"]
    assert row["state"] == "disabled"


# ==================== 二、四状态同场景共存 ====================

def test_three_runtime_states_coexist_with_correct_preview(env):
    """同时存在：正常 / 检测不可用 / 仅预览（三者都能在 runtime 里装起来）。"""
    state = env.make([
        _cam("online", PERSON, ["person"]),
        _cam("detfail", MISSING, ["person"]),
        _preview("preview"),
    ])
    env.wait_online(state, "online")
    items = _snap(state)
    assert items["online"]["state"] == "online"
    assert items["online"]["url"]
    assert items["detfail"]["state"] == "detector_unavailable"
    assert items["detfail"]["url"], "检测故障仍有画面"
    assert items["preview"]["monitor_only"] is True


# ==================== 三、前端消费契约（源码级） ====================

def _read(rel):
    import os
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(repo, rel), encoding="utf-8") as fh:
        return fh.read()


def test_camera_tile_treats_detector_unavailable_as_online():
    """画面格必须把该状态算作"画面在线"，否则会落入未连接分支。"""
    src = _read("scam/ui/js/components/camera-tile.js")
    assert "detectorDown" in src
    assert "detector_unavailable" in src
    # 有帧分支里要叠加检测提示
    assert "tile-detector-note" in src


def test_home_passes_preview_for_detector_failure():
    src = _read("scam/ui/js/pages/home.js")
    assert "detector_unavailable" in src
    assert "liveStates" in src or "hasPreview" in src


def test_store_counts_use_shared_status():
    """全局计数必须与首页/设备页同一判断（cameraStatusOf）。"""
    src = _read("scam/ui/js/store.js")
    assert "cameraStatusOf" in src
    assert "detectorDown" in src


def test_status_pill_does_not_report_ok_when_detector_down():
    """有检测故障时不能落到绿色"全部正常"。"""
    src = _read("scam/ui/js/lib/states.js")
    assert "detectorDown" in src
    assert "detector_degraded" in src
    assert "detectorDegraded" in src


def test_topbar_passes_detector_down_and_labels_rows():
    src = _read("scam/ui/js/components/topbar.js")
    assert "detectorDown: counts.detectorDown" in src
    # 弹层用同一判断，不能把检测故障显示成离线
    assert "cameraStatusOf" in src
    assert "detectorUnavailable" in src


def test_camera_status_order_puts_detector_first():
    """detector_unavailable 必须先于 online 判断（否则分支不可达）。"""
    src = _read("scam/ui/js/lib/states.js")
    idx_det = src.index("if (raw === 'detector_unavailable')")
    idx_online = src.index("if (raw === 'online' || row.online === true)")
    assert idx_det < idx_online, "顺序错误会让该分支永远到不了"


# ==================== 四、不静默换权重/类别 ====================

def test_no_silent_weight_fallback(env):
    """检测失败不得被换成别的权重或类别。"""
    state = env.make([_cam("bad", MISSING, ["person"])])
    item = _snap(state)["bad"]
    assert item["detector_issue"] == "detector_missing"
    # 配置本身没有被改写
    from scam import ui_api
    row = {r["id"]: r for r in ui_api.camera_rows(state)}["bad"]
    assert row["capability"] == "detector_unavailable"


def test_runtime_recorders_drive_recording_flag(tmp_path):
    """收敛运行时持有录像器时，设备卡片的 recording 取自运行时而不是恒为 False。"""
    import json

    from scam.ui_api import camera_rows

    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"cameras": [
        {"id": "r1", "enabled": True, "record_enabled": True,
         "detector": {"engine": "none"}},
        {"id": "r2", "enabled": True, "record_enabled": True,
         "detector": {"engine": "none"}}]}, ensure_ascii=False),
        encoding="utf-8")

    class _Recorder:
        def __init__(self, camera_id, running):
            self.camera_id = camera_id
            self.running = running

    class _Runtime:
        recorders = [_Recorder("r1", True), _Recorder("r2", False)]

    class _FakeState:
        runtime = _Runtime()
        recorders = None
        config_path = str(config)

        def cameras(self):
            return [{"id": "r1"}, {"id": "r2"}]

        def cameras_result(self):
            return {"ok": True, "cameras": self.cameras()}

    rows = {r["id"]: r for r in camera_rows(_FakeState())}
    assert rows["r1"]["recording"] is True
    assert rows["r2"]["recording"] is False


def test_frozen_stream_reports_stalled(tmp_path):
    """断流后最后一帧仍在环形缓冲里：超过 30 秒无新帧必须显示 stalled 而不是 online。"""
    import json
    import time as _time

    from scam.ui_api import camera_rows

    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"cameras": [
        {"id": "s1", "enabled": True, "detector": {"engine": "none"}}]}),
        encoding="utf-8")

    class _Runtime:
        def snapshot(self):
            return {"cameras": [{"camera": "s1", "online": True,
                                 "has_frame": True,
                                 "frame_at": _time.time() - 95}]}

    class _FakeState:
        runtime = _Runtime()
        recorders = None
        config_path = str(config)

        def cameras(self):
            return [{"id": "s1"}]

        def cameras_result(self):
            return {"ok": True, "cameras": self.cameras()}

    row = {r["id"]: r for r in camera_rows(_FakeState())}["s1"]
    assert row["state"] == "stalled"
    assert row["stalled_seconds"] >= 90
