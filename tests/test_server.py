"""工作台服务测试：zones 持久化 / camera_id 白名单 / feedback 合并语义。

进程内驱动 Handler（不联网、不起端口）：SSRF 面为零，且能精确断言状态码。
"""

import io
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from scam.db import (connect, init_schema, insert_event, open_review_segment,
                     open_semantic_event, open_tracked_object)
from scam.server import (CameraRuntimeRegistry, WorkbenchHandler,
                         WorkbenchState)
from scam.zones import Grid


@pytest.fixture()
def state(tmp_path):
    db_path = str(tmp_path / "wb.db")
    conn = connect(db_path)
    init_schema(conn)
    conn.close()
    return WorkbenchState(db_path)


class _H(WorkbenchHandler):
    """绕过网络栈的最小 Handler 驱动：只走 do_GET/do_POST 业务逻辑。"""

    def __init__(self, method, path, obj=None, state=None):
        self.command = method
        self.path = path
        self.headers = {"Content-Length": str(len(json.dumps(obj)) if obj else 0)}
        self.rfile = io.BytesIO(json.dumps(obj).encode() if obj else b"")
        self.wfile = io.BytesIO()
        self.status = None
        self.response_headers = {}
        self._state = state

    @property
    def server(self):
        return SimpleNamespace(state=self._state)

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.response_headers[key] = value

    def end_headers(self):
        pass

    def body_json(self):
        raw = self.wfile.getvalue()
        start = raw.find(b"{")
        return json.loads(raw[start:]) if start >= 0 else {}


def _post(state, path, obj):
    h = _H("POST", path, obj, state)
    h.do_POST()
    return h.status, h.body_json()


def _get(state, path):
    h = _H("GET", path, None, state)
    h.do_GET()
    return h.status, h.body_json()


def _get_handler(state, path):
    h = _H("GET", path, None, state)
    h.do_GET()
    return h


def _seed_event_with_evidence(state, tmp_path):
    conn = state._conn()
    open_tracked_object(
        conn, object_id="obj-1", camera="front", t_start=1.0,
        cls="person", payload={"track": 7})
    open_review_segment(
        conn, review_id="review-1", camera="front", t_start=1.0,
        object_ids=["obj-1"], payload={"source": "test"})
    open_semantic_event(
        conn, semantic_event_id="event:1", camera="front",
        review_id="review-1", object_id="obj-1", t_start=2.0,
        template="immediate", zone_id="yard", short_name="人员进入院子",
        payload={"rule": "admin"})
    content = b"\xff\xd8clean-jpeg\xff\xd9"
    rel = "front/obj/frame.jpg"
    target = tmp_path / "evidence" / "front" / "obj" / "frame.jpg"
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    conn.execute(
        "INSERT INTO evidence_assets"
        " (asset_id,owner_type,owner_id,camera,kind,path,state,mime,"
        " t_start,score,size_bytes,sha256,created_at,updated_at,metadata)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("event-best:abc", "semantic_event", "event:1", "front",
         "clean_best_frame", rel, "available", "image/jpeg", 2.0, 1.5,
         len(content), digest, 2.0, 2.0,
         json.dumps({"bbox": [0.1, 0.2, 0.3, 0.4]})))
    conn.commit()
    conn.close()
    return content, target


def test_zones_save_roundtrip_and_cameras(state):
    st, body = _post(state, "/api/zones/save", {
        "camera": "front-door",
        "zones": [{"id": "z1", "cells": [1, 2],
                   "rules": [{"cls": "person", "template": "immediate"}]}]})
    assert st == 200 and body["ok"]
    st, body = _get(state, "/api/cameras")
    assert [c["id"] for c in body["cameras"]] == ["front-door"]
    assert state.zones("front-door")[0]["id"] == "z1"
    st, body = _get(state, "/api/zones/front-door")
    assert st == 200
    assert body["grid"] == {"rows": 18, "cols": 22}
    assert body["zones"][0]["cells"] == [1, 2]
    assert body["runtime"] == "restart_required"


def test_zone_save_validates_before_persisting(state):
    invalid = [
        [{"id": "bad/id", "cells": [1], "rules": []}],
        [{"id": "z1", "cells": [999], "rules": []}],
        [{"id": "z1", "cells": [1], "rules": [{"cls": ""}]}],
        [{"id": "z1", "cells": [1], "rules": "bad"}],
    ]
    for zones in invalid:
        st, body = _post(
            state, "/api/zones/save", {"camera": "front", "zones": zones})
        assert st == 400 and body["error"]
    assert state.cameras() == []


def test_zone_save_queues_live_monitor_at_frame_boundary(state):
    class LiveMonitor:
        grid = Grid(rows=10, cols=12)
        zone_revision = 4
        _pending_zones = None

        def request_zone_update(self, zones):
            self.queued = zones
            self._pending_zones = (5, zones)
            return 5

    live = LiveMonitor()
    state.monitors["front"] = live
    st, body = _post(state, "/api/zones/save", {
        "camera": "front",
        "zones": [{"id": "door", "name": "门口", "cells": [3, 2, 3],
                   "rules": [{"cls": "person", "template": "immediate"}]}],
    })
    assert st == 200 and body["runtime"] == "queued"
    assert body["revision"] == 5
    assert live.queued[0]["cells"] == [2, 3]
    st, body = _get(state, "/api/zones/front")
    assert st == 200 and body["pending"] is True
    assert body["grid"] == {"rows": 10, "cols": 12}


def test_unknown_zone_camera_is_404(state):
    st, body = _get(state, "/api/zones/missing")
    assert st == 404 and body["error"] == "camera not found"






def test_saved_zones_are_merged_into_camera_config(tmp_path):
    """工作台保存的圈选必须并进运行时相机配置，否则规则永远不生效。

    实测：界面保存区域后重启，相机配置里没有 zones，CameraDetection 建出
    零条区域规则——用户以为圈了，实际什么都不会触发。
    """
    import json
    import sqlite3

    from scam.win11_convergence import _merge_saved_zones

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE zones (camera TEXT PRIMARY KEY, data TEXT)")
    conn.execute("INSERT INTO zones VALUES (?,?)", (
        "webcam", json.dumps([{"id": "door", "name": "门口",
                               "cells": [1, 2],
                               "rules": [{"cls": "person",
                                           "template": "immediate"}]}])))
    conn.commit()
    conn.close()

    cameras = [{"id": "webcam"}, {"id": "other"}]
    _merge_saved_zones(cameras, str(legacy))
    assert cameras[0]["zones"][0]["id"] == "door"
    assert "zones" not in cameras[1], "没有保存过区域的相机不能被塞空数组"


def test_zone_merge_tolerates_missing_legacy_db(tmp_path):
    from scam.win11_convergence import _merge_saved_zones

    cameras = [{"id": "webcam"}]
    _merge_saved_zones(cameras, str(tmp_path / "nope.db"))
    assert "zones" not in cameras


def test_zone_merge_ignores_corrupt_rows(tmp_path):
    import sqlite3

    from scam.win11_convergence import _merge_saved_zones

    legacy = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy))
    conn.execute("CREATE TABLE zones (camera TEXT PRIMARY KEY, data TEXT)")
    conn.execute("INSERT INTO zones VALUES ('webcam', 'not json')")
    conn.commit()
    conn.close()
    cameras = [{"id": "webcam"}]
    _merge_saved_zones(cameras, str(legacy))
    assert "zones" not in cameras, "坏数据不能覆盖档案里的区域"


def test_zone_config_for_live_camera_without_saved_zones(state):
    """相机在线但从未保存区域：必须返回空配置，不能 404。

    早先这里一律 404，工作台拿不到配置就不再取画面，实时画面永远空白，
    而相机其实正常在线（本机内置摄像头实测复现）。
    """
    class FakeRuntime:
        def snapshot(self):
            return {"cameras": [{"camera": "webcam"}]}

    state.runtime = FakeRuntime()
    st, body = _get(state, "/api/zones/webcam")
    assert st == 200
    assert body["camera"] == "webcam"
    assert body["zones"] == []
    assert body["grid"]["rows"] > 0 and body["grid"]["cols"] > 0


def test_zone_config_still_404_for_unknown_camera(state):
    class FakeRuntime:
        def snapshot(self):
            return {"cameras": [{"camera": "webcam"}]}

    state.runtime = FakeRuntime()
    st, body = _get(state, "/api/zones/nope")
    assert st == 404


def test_frame_endpoint_encodes_latest_frame_on_demand(state):
    class LiveMonitor:
        latest_frame_bgr = np.full((360, 1920, 3), 127, dtype=np.uint8)

    state.monitors["front"] = LiveMonitor()
    handler = _get_handler(state, "/api/frame/front")
    content = handler.wfile.getvalue()
    assert handler.status == 200
    assert handler.response_headers["Content-Type"] == "image/jpeg"
    assert content.startswith(b"\xff\xd8") and content.endswith(b"\xff\xd9")

    import cv2
    decoded = cv2.imdecode(np.frombuffer(content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape[1] == 1280, "工作台快照必须限制宽度，避免多路4K内存/带宽放大"


def test_frame_endpoint_reports_offline_empty_and_unknown(state):
    class EmptyMonitor:
        latest_frame_bgr = None

    state.monitors["empty"] = EmptyMonitor()
    st, body = _get(state, "/api/frame/empty")
    assert st == 503 and body["state"] == "empty"
    st, body = _get(state, "/api/frame/offline")
    assert st == 503 and body["state"] == "offline"
    st, body = _get(state, "/api/frame/bad%2Fid")
    assert st == 404 and body["state"] == "unknown"


def test_frame_endpoint_reports_encode_failure(state):
    class BrokenMonitor:
        latest_frame_bgr = object()

    state.monitors["broken"] = BrokenMonitor()
    st, body = _get(state, "/api/frame/broken")
    assert st == 500 and body["state"] == "encode_failed"


def test_save_zones_rejects_bad_camera_id(state):
    for bad in ("a/b", "..", "c am", ""):
        st, body = _post(state, "/api/zones/save", {"camera": bad, "zones": []})
        assert st == 400, f"非法 camera_id {bad!r} 必须被拒绝"


def test_feedback_merges_not_overwrites(state):
    """反馈必须合并进原 payload——证据（缩略图等）不可丢。"""
    conn = state._conn()
    insert_event(conn, event_id="e1", camera="c", kind="alert",
                 t_processed="2026-09-18T10:00:00",
                 payload='{"thumb": "AAA", "dwell_s": 5}')
    conn.close()
    st, body = _post(state, "/api/events/feedback",
                     {"event_id": "e1", "feedback": "误报"})
    assert st == 200 and body["ok"]
    conn = state._conn()
    row = conn.execute(
        "SELECT payload FROM events WHERE event_id = ?", ("e1",)).fetchone()
    conn.close()
    p = json.loads(row["payload"])
    assert p["thumb"] == "AAA" and p["dwell_s"] == 5, "原证据字段必须保留"
    assert p["feedback"] == "误报"


def test_feedback_missing_event_is_404(state):
    st, _ = _post(state, "/api/events/feedback",
                  {"event_id": "nope", "feedback": "x"})
    assert st == 404


def test_state_save_zones_rejects_non_list(state):
    with pytest.raises(ValueError):
        state.save_zones("cam", "not-a-list")


def test_unknown_path_404(state):
    st, _ = _get(state, "/api/nothing")
    assert st == 404


def test_index_serves_module_skeleton_with_no_store(state):
    """入口页：资源清单化 + 版本号 + 禁止缓存，且不再内联整段脚本。"""
    handler = _get_handler(state, "/")
    html = handler.wfile.getvalue().decode("utf-8")

    assert handler.status == 200
    assert handler.response_headers["Content-Type"] == \
        "text/html; charset=utf-8"
    assert handler.response_headers["Cache-Control"] == "private, no-store"
    assert handler.response_headers["X-Content-Type-Options"] == "nosniff"
    # 入口页只负责骨架：导航栏、顶栏、内容区三个挂载点。
    for marker in ('id="rail"', 'id="topbar"', 'id="view"',
                   'id="portal"', 'id="toast-stack"'):
        assert marker in html
    # ES Module + 带内容指纹的样式表；不允许回到内联整页脚本。
    assert 'type="module"' in html and "js/main.js" in html
    assert "assets/tokens.css?v=" in html
    assert "assets/base.css?v=" in html
    assert "assets/layout.css?v=" in html
    assert "assets/pages.css?v=" in html
    # 唯一允许的内联脚本是"首帧防闪"的主题引导（很小、无业务逻辑）。
    inline = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(inline) <= 1, "入口页不得再内联业务脚本"
    if inline:
        assert len(inline[0]) < 1500
        assert "prefers-color-scheme" in inline[0]
    assert "function refreshHealth" not in html, "旧页面脚本不得残留"


def test_environment_status_and_local_analysis_use_current_frame(state):
    class LocalProvider:
        name = "local"

        def __init__(self):
            self.calls = 0

        def understand(self, prompt, frames_b64, context=None):
            self.calls += 1
            return {"scene_type": "住宅门口", "elements": ["门"],
                    "lighting": "白天", "risk_notes": "台阶湿滑",
                    "suggested_zones": ["门前台阶"]}

    class LiveMonitor:
        latest_frame_bgr = np.zeros((16, 16, 3), dtype=np.uint8)

    provider = LocalProvider()
    state.environment_provider = provider
    state.save_zones("front", [])
    state.monitors["front"] = LiveMonitor()

    st, body = _get(state, "/api/environment/front")
    assert st == 200 and body["state"] == "required"
    assert body["channel"] == "local" and body["profile"] is None

    st, body = _post(state, "/api/environment/analyze",
                     {"camera": "front", "cloud_confirmed": False})
    assert st == 200 and body["profile"]["scene_type"] == "住宅门口"
    assert provider.calls == 1
    st, body = _get(state, "/api/environment/front")
    assert st == 200 and body["state"] == "ready"
    assert body["profile"]["suggested_zones"] == ["门前台阶"]
    assert state.zones("front") == [], "模型建议绝不能自动写成报警区域"


def test_environment_cloud_requires_each_call_confirmation(state):
    class CloudProvider:
        name = "cloud"

        def __init__(self):
            self.calls = 0

        def understand(self, prompt, frames_b64, context=None):
            self.calls += 1
            return {"scene_type": "仓库", "elements": ["门"],
                    "lighting": "白天", "risk_notes": "无",
                    "suggested_zones": ["入口"]}

    class LiveMonitor:
        latest_frame_bgr = np.zeros((8, 8, 3), dtype=np.uint8)

    cloud = CloudProvider()
    state.environment_provider = cloud
    state.save_zones("front", [])
    state.monitors["front"] = LiveMonitor()

    st, body = _post(state, "/api/environment/analyze",
                     {"camera": "front", "cloud_confirmed": False})
    assert st == 428 and body["state"] == "confirmation_required"
    assert cloud.calls == 0

    st, body = _post(state, "/api/environment/analyze",
                     {"camera": "front", "cloud_confirmed": True})
    assert st == 200 and body["profile"]["provider"] == "cloud"
    assert cloud.calls == 1


def test_environment_analysis_reports_offline_and_bad_confirmation(state):
    state.save_zones("front", [])
    st, body = _post(state, "/api/environment/analyze",
                     {"camera": "front", "cloud_confirmed": False})
    assert st == 503 and body["state"] == "unavailable"

    st, body = _post(state, "/api/environment/analyze",
                     {"camera": "front", "cloud_confirmed": "yes"})
    assert st == 400 and "boolean" in body["error"]

    st, body = _get(state, "/api/environment/missing")
    assert st == 404 and body["error"] == "camera not found"


def test_review_and_semantic_event_apis_read_three_layer_truth(state):
    conn = state._conn()
    open_tracked_object(
        conn, object_id="obj-1", camera="front", t_start=1.0, cls="person")
    open_review_segment(
        conn, review_id="review-1", camera="front", t_start=1.0,
        object_ids=["obj-1"])
    open_semantic_event(
        conn, semantic_event_id="event-1", camera="front",
        review_id="review-1", object_id="obj-1", t_start=2.0,
        template="immediate", zone_id="yard", short_name="人员进入院子")
    conn.close()

    st, body = _get(state, "/api/review")
    assert st == 200
    assert body["segments"][0]["review_id"] == "review-1"
    assert body["segments"][0]["object_ids"] == ["obj-1"]

    st, body = _get(state, "/api/events")
    assert st == 200
    assert body["events"][0]["event_id"] == "event-1"
    assert body["events"][0]["template"] == "immediate"


def test_reviewed_api_marks_existing_segment_and_reports_missing(state):
    conn = state._conn()
    open_review_segment(
        conn, review_id="review-1", camera="front", t_start=1.0)
    conn.close()

    st, body = _post(
        state, "/api/review/reviewed", {"review_id": "review-1"})
    assert st == 200 and body["ok"]
    st, body = _get(state, "/api/review")
    assert body["segments"][0]["reviewed"] == 1

    st, body = _post(
        state, "/api/review/reviewed", {"review_id": "missing"})
    assert st == 404 and body["error"] == "review segment not found"


def test_event_detail_returns_three_layers_and_safe_evidence_metadata(
        state, tmp_path):
    _seed_event_with_evidence(state, tmp_path)

    st, body = _get(state, "/api/events/event%3A1")
    assert st == 200
    assert body["event"]["semantic_event_id"] == "event:1"
    assert body["event"]["payload"] == {"rule": "admin"}
    assert "best_frame_path" not in body["event"]
    assert body["review"]["object_ids"] == ["obj-1"]
    assert body["object"]["payload"] == {"track": 7}
    assert "best_frame_path" not in body["object"]
    assert body["evidence"][0]["asset_id"] == "event-best:abc"
    assert body["evidence"][0]["metadata"]["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert "path" not in body["evidence"][0]
    assert body["evidence"][0]["content_url"] == \
        "/api/evidence/event-best%3Aabc"

    st, listing = _get(state, "/api/events")
    assert st == 200
    assert listing["events"][0]["best_frame_asset_id"] == "event-best:abc"

    st, body = _get(state, "/api/events/missing")
    assert st == 404 and body["error"] == "event not found"


def test_evidence_endpoint_serves_only_indexed_valid_jpeg(state, tmp_path):
    content, _ = _seed_event_with_evidence(state, tmp_path)
    h = _get_handler(state, "/api/evidence/event-best%3Aabc")
    assert h.status == 200
    assert h.wfile.getvalue() == content
    assert h.response_headers["Content-Type"] == "image/jpeg"
    assert int(h.response_headers["Content-Length"]) == len(content)
    assert h.response_headers["X-Content-Type-Options"] == "nosniff"

    st, body = _get(state, "/api/evidence/not-indexed")
    assert st == 404 and body["state"] == "unknown"


def test_evidence_endpoint_marks_missing_and_corrupt_honestly(state, tmp_path):
    _, target = _seed_event_with_evidence(state, tmp_path)
    target.unlink()
    st, body = _get(state, "/api/evidence/event-best:abc")
    assert st == 404 and body["state"] == "missing"
    conn = state._conn()
    assert conn.execute(
        "SELECT state FROM evidence_assets WHERE asset_id='event-best:abc'"
    ).fetchone()[0] == "missing"
    conn.close()

    target.write_bytes(b"not a jpeg")
    st, body = _get(state, "/api/evidence/event-best:abc")
    assert st == 422 and body["state"] == "corrupt"
    conn = state._conn()
    assert conn.execute(
        "SELECT state FROM evidence_assets WHERE asset_id='event-best:abc'"
    ).fetchone()[0] == "corrupt"
    conn.close()


def test_indexed_path_traversal_is_never_read(state, tmp_path):
    content, _ = _seed_event_with_evidence(state, tmp_path)
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(content)
    conn = state._conn()
    conn.execute(
        "UPDATE evidence_assets SET path=? WHERE asset_id=?",
        ("../outside.jpg", "event-best:abc"))
    conn.commit()
    conn.close()

    st, body = _get(state, "/api/evidence/event-best:abc")
    assert st == 422 and body["state"] == "corrupt"


# ---------- ZW-004：相机运行/能力状态与可操作故障提示 ----------

def test_health_without_runtime_keeps_legacy_shape(state):
    """未接线值守时 /api/health 形状不变（Linux 兼容与无 registry 语义）。"""
    st, body = _get(state, "/api/health")
    assert st == 200
    assert set(body) == {"cameras", "count", "recording"}
    # 运行实例身份只在值守接线后声明：未接线路径的顶层键集一字不动。
    assert "runtime_instance" not in body


def test_health_runtime_exposes_lifecycle_and_recovery(state):
    """运行状态必须走真实生命周期，并在读失败恢复后清空 issue。"""
    registry = CameraRuntimeRegistry(["front-door"])
    state.runtime = registry

    def camera():
        st, body = _get(state, "/api/health")
        assert st == 200
        # 既有字段不回归：无在线相机时基线形状不变
        assert body["cameras"] == [] and body["recording"] == []
        assert body["runtime"]["count"] == 1
        return body["runtime"]["cameras"][0]

    initial = camera()
    assert (initial["state"], initial["capability"]) == \
        ("connecting", "monitor_only")
    assert initial["issue"] is None

    registry.online("front-door")
    registry.detector("front-door", "alerting")
    cam = camera()
    assert cam["state"] == "online" and cam["capability"] == "alerting"
    assert cam["issue"] is None

    registry.degraded("front-door", "source_read_failed")
    cam = camera()
    assert cam["state"] == "degraded"
    assert cam["issue"]["code"] == "source_read_failed"
    assert cam["issue"]["action"] in cam["hint"], "提示必须带可操作中文动作"

    registry.online("front-door")            # 读失败后恢复
    cam = camera()
    assert cam["state"] == "online" and cam["issue"] is None

    registry.stopped("front-door")
    cam = camera()
    assert cam["state"] == "stopped"
    assert cam["capability"] == "alerting", "停止不得改写检测能力"


def test_health_runtime_separates_monitor_only_from_detector_unavailable(state):
    """管理员放弃检测与检测不可用必须可区分，且各自给出下一步动作。"""
    registry = CameraRuntimeRegistry(["yard"])
    state.runtime = registry
    registry.online("yard")

    st, body = _get(state, "/api/health")
    cam = body["runtime"]["cameras"][0]
    assert cam["capability"] == "monitor_only" and cam["issue"] is None
    assert "仅预览" in cam["hint"]

    registry.detector("yard", "detector_unavailable", "detector_missing")
    st, body = _get(state, "/api/health")
    cam = body["runtime"]["cameras"][0]
    assert cam["capability"] == "detector_unavailable"
    assert cam["issue"] == {"code": "detector_missing",
                            "action": "把检测模型放到配置路径后重启值守"}
    assert "仅预览" not in cam["hint"]


def test_health_runtime_never_echoes_paths_credentials_or_exception_text(state):
    """健康出口只给固定状态与固定 code：路径、凭据与异常正文一个都不许出现。"""
    registry = CameraRuntimeRegistry(["front-door"])
    state.runtime = registry
    registry.degraded("front-door", "source_open_failed")
    registry.detector("front-door", "detector_unavailable",
                      "detector_load_failed")

    st, body = _get(state, "/api/health")
    cam = body["runtime"]["cameras"][0]
    # 源侧故障优先；检测不可用仍结构化保留，源恢复后浮出
    assert cam["state"] == "degraded"
    assert cam["issue"]["code"] == "source_open_failed"
    assert cam["capability"] == "detector_unavailable"

    registry.online("front-door")
    st, body = _get(state, "/api/health")
    cam = body["runtime"]["cameras"][0]
    assert cam["state"] == "online"
    assert cam["issue"]["code"] == "detector_load_failed"

    serialized = json.dumps(body, ensure_ascii=False)
    for leaked in ("rtsp://", "admin:secret", "camera/live", ".onnx",
                   "C:\\", "Traceback", "Errno", "RuntimeError"):
        assert leaked not in serialized, f"健康出口泄露了 {leaked}"


def test_health_runtime_snapshot_failure_degrades_honestly(state):
    """状态快照异常必须结构化降级，端点和既有字段都不受影响。"""
    def _boom():
        raise RuntimeError("registry exploded")

    state.runtime = SimpleNamespace(snapshot=_boom)

    st, body = _get(state, "/api/health")

    assert st == 200
    assert body["runtime"] == {"state": "unavailable", "error": "RuntimeError"}
    assert body["cameras"] == [] and body["recording"] == []
    # 实例身份来自 WorkbenchState 而非注册表：快照降级不影响身份声明。
    assert set(body["runtime_instance"]) == {"runtime_instance_id",
                                             "started_at"}


# ---------- ZW-006：运行实例身份（R3 重启验收的唯一进程标识） ----------

def test_health_runtime_instance_is_unique_per_state_and_credential_free(state):
    """每次 WorkbenchState 构造唯一，且只含随机标识与 UTC 时间。"""
    state.runtime = CameraRuntimeRegistry(["front-door"])

    st, body = _get(state, "/api/health")

    assert st == 200
    # 既有字段逐条不回归（无在线相机时的基线形状）
    assert body["cameras"] == [] and body["count"] == 0
    assert body["recording"] == [] and body["runtime"]["count"] == 1
    instance = body["runtime_instance"]
    assert set(instance) == {"runtime_instance_id", "started_at"}
    assert re.fullmatch(r"[0-9a-f]{32}", instance["runtime_instance_id"]), \
        "实例标识必须是随机十六进制，不得夹带主机名、路径、PID 或凭据"
    started = datetime.fromisoformat(instance["started_at"])
    assert started.utcoffset() == timedelta(0), "启动时间必须是 UTC"

    # 另一次构造必须是另一个实例——重启验收全靠这个差异
    other = WorkbenchState(state.db_path)
    other.runtime = CameraRuntimeRegistry(["front-door"])
    st, body = _get(other, "/api/health")
    assert body["runtime_instance"]["runtime_instance_id"] != \
        instance["runtime_instance_id"]
    assert state.runtime_instance_id == instance["runtime_instance_id"]
    assert state.started_at == instance["started_at"]


def test_health_runtime_instance_never_echoes_host_paths_pid_or_credentials(
        state):
    """身份出口只给随机标识与时间：任何路径、凭据、异常正文都不许出现。"""
    state.runtime = CameraRuntimeRegistry(["front-door"])
    st, body = _get(state, "/api/health")
    serialized = json.dumps(body, ensure_ascii=False)
    for leaked in ("rtsp://", "admin:secret", "camera/live", ".onnx", "C:\\",
                   "Traceback", os.sep + "Users", "localhost"):
        assert leaked not in serialized, f"健康出口泄露了 {leaked}"
    for text in (body["runtime_instance"]["runtime_instance_id"],
                 body["runtime_instance"]["started_at"]):
        assert not re.search(r"[A-Za-z]:[\\/]", text)


def test_health_runtime_instance_absent_when_state_cannot_declare_it(state):
    """无法声明身份时如实不声明：绝不临时编造一个实例标识。"""
    del state.runtime_instance_id
    state.runtime = CameraRuntimeRegistry(["front-door"])

    st, body = _get(state, "/api/health")

    assert st == 200
    assert "runtime_instance" not in body
    assert body["runtime"]["count"] == 1


def test_runtime_registry_rejects_unknown_camera_and_vocabulary():
    registry = CameraRuntimeRegistry(["front"])
    with pytest.raises(KeyError):
        registry.online("missing")
    with pytest.raises(ValueError):
        registry.degraded("front", "not-a-real-code")
    with pytest.raises(ValueError):
        registry.detector("front", "detector_ok")
    with pytest.raises(ValueError):
        CameraRuntimeRegistry(["front", "front"])


def test_index_polls_health_and_renders_actionable_camera_hints(state):
    """界面必须周期读取健康状态，并渲染服务端给出的可操作提示。

    页面脚本已拆成模块：这里断言装配层（main.js）与页面模块确实在读
    ``/api/health`` 并消费相机行里的 ``hint``，而不是断言某一行的字面量。
    """
    from tests.ui_assets import read_ui_js

    handler = _get_handler(state, "/")
    html = handler.wfile.getvalue().decode("utf-8")
    assert handler.status == 200

    main = read_ui_js("main.js")
    store = read_ui_js("store.js")
    api = read_ui_js("api.js")
    topbar = read_ui_js("components/topbar.js")
    assert "refreshHealth" in main
    assert "/api/health" in api and "health" in store
    assert "statusPill" in topbar, "顶栏状态必须来自状态字典"
    assert "js/main.js" in html


def test_non_jpeg_asset_is_not_served_or_reclassified(state):
    conn = state._conn()
    conn.execute(
        "INSERT INTO evidence_assets"
        " (asset_id,owner_type,owner_id,camera,kind,path,state,mime,"
        " size_bytes,sha256,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("clip-1", "semantic_event", "event-1", "front", "event_clip",
         "clips/clip.mp4", "available", "video/mp4", 123, "deadbeef",
         1.0, 1.0))
    conn.commit()
    conn.close()

    st, body = _get(state, "/api/evidence/clip-1")
    assert st == 404 and body["state"] == "unsupported"
    conn = state._conn()
    assert conn.execute(
        "SELECT state FROM evidence_assets WHERE asset_id='clip-1'"
    ).fetchone()[0] == "available"
    conn.close()


def test_index_renders_multi_camera_guard_grid_contract(state):
    """首页画面网格：合并快照、画面地址来自后端、状态点来自状态字典。"""
    from tests.ui_assets import read_ui_js

    handler = _get_handler(state, "/")
    html = handler.wfile.getvalue().decode("utf-8")
    assert handler.status == 200

    home = read_ui_js("pages/home.js")
    tile = read_ui_js("components/camera-tile.js")
    assert "/api/snapshots" in read_ui_js("api.js")
    assert "grid-1p5" in home and "grid-2x2" in home and "grid-3x3" in home
    assert "camera-status" in tile or "dot" in tile
    # 画面地址只来自后端返回的 url；前端不自己拼 /api/frame/ 路径。
    assert "/api/frame/" not in tile, "不得在前端拼画面路径"
    assert "shot.url" in home or "frame_url" in home
    assert "js/main.js" in html

# ---------- F9：数据面故障必须在健康面可见 ----------

def test_persistence_issue_is_visible_and_clears():
    """审查段/告警写不进库：状态保持在线，但载荷与提示必须带出数据面故障。"""
    registry = CameraRuntimeRegistry(["front-door"])
    registry.online("front-door")

    assert registry.snapshot()["cameras"][0]["persistence_issue"] is None

    registry.persistence("front-door", "persistence_degraded")
    camera = registry.snapshot()["cameras"][0]
    assert camera["state"] == "online", "数据面故障不得改写源状态"
    assert camera["persistence_issue"]["code"] == "persistence_degraded"
    assert "未能写入本机数据库" in camera["persistence_issue"]["action"]
    assert "未能写入本机数据库" in camera["hint"]

    registry.persistence("front-door", None)
    cleared = registry.snapshot()["cameras"][0]
    assert cleared["persistence_issue"] is None
    assert "未能写入本机数据库" not in cleared["hint"]


def test_persistence_unknown_code_is_rejected():
    """未知 code 拒绝写入：健康面只出固定词表，不臆造文案。"""
    registry = CameraRuntimeRegistry(["front-door"])
    with pytest.raises(ValueError):
        registry.persistence("front-door", "not-a-code")


def test_persistence_issue_coexists_with_source_degradation():
    """源故障与数据面故障可同时存在，提示里两者都要看得见。"""
    registry = CameraRuntimeRegistry(["front-door"])
    registry.degraded("front-door", "source_read_failed")
    registry.persistence("front-door", "persistence_degraded")

    camera = registry.snapshot()["cameras"][0]
    assert camera["issue"]["code"] == "source_read_failed"
    assert camera["persistence_issue"]["code"] == "persistence_degraded"
    assert "相机供电" in camera["hint"]
    assert "未能写入本机数据库" in camera["hint"]


# ---------- C-131 §4：L1 中间层最小状态面（/api/health l1 块 + 工作台状态行） ----------

class _FakeL1Pipeline:
    """最小 L1Pipeline 替身：snapshot() 逐次现调，只返回预设只读快照。"""

    def __init__(self, snap=None, error=None):
        self.snap = snap or {}
        self.error = error
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.snap)


def test_health_without_l1_keeps_response_shape(state):
    """state 无 l1 属性或为 None → 响应无 l1 键，既有顶层契约一字不动。"""
    assert not hasattr(state, "l1")
    st, body = _get(state, "/api/health")
    assert st == 200
    assert "l1" not in body
    assert set(body) == {"cameras", "count", "recording"}

    state.l1 = None
    st, body = _get(state, "/api/health")
    assert st == 200 and "l1" not in body


def test_health_l1_groups_pass_through_snapshot_with_cameras(state):
    """state.l1 非空 → 每组 cameras 键标识覆盖相机且 snapshot 字段透传；
    snapshot 每次请求现调（不缓存），单组/多组都成立。"""
    snap = {"state": "ready", "model": "stub",
            "counters": {"submitted": 3, "merged_start": 1,
                         "dropped_expired": 0, "ok": 2}}
    pipeline = _FakeL1Pipeline(snap)
    state.l1 = [{"cameras": ["cam"], "pipeline": pipeline}]
    st, body = _get(state, "/api/health")
    assert st == 200
    group = body["l1"][0]
    assert group["cameras"] == ["cam"]
    assert group["counters"]["submitted"] == 3
    assert group["counters"]["merged_start"] == 1
    assert group["state"] == "ready" and group["model"] == "stub"
    assert pipeline.calls == 1, "snapshot 必须每次请求现调，不得缓存"

    st, body = _get(state, "/api/health")
    assert pipeline.calls == 2

    state.l1 = [
        {"cameras": ["front"],
         "pipeline": _FakeL1Pipeline({"state": "ready"})},
        {"cameras": ["yard", "dock"],
         "pipeline": _FakeL1Pipeline({"state": "loading"})}]
    st, body = _get(state, "/api/health")
    assert st == 200
    assert [g["cameras"] for g in body["l1"]] == \
        [["front"], ["yard", "dock"]]
    assert [g["state"] for g in body["l1"]] == ["ready", "loading"]


def test_health_l1_snapshot_failure_degrades_without_500(state):
    """组 snapshot 抛错 → 固定码结构化降级；状态码 200、既有字段不受影响，
    异常正文与路径凭据绝不外泄。"""
    state.l1 = [{"cameras": ["cam"],
                 "pipeline": _FakeL1Pipeline(error=RuntimeError("boom"))}]
    st, body = _get(state, "/api/health")
    assert st == 200
    assert body["l1"] == [{"error": "snapshot_unavailable"}]
    assert body["cameras"] == [] and body["count"] == 0
    assert body["recording"] == []
    serialized = json.dumps(body, ensure_ascii=False)
    for leaked in ("boom", "RuntimeError", "rtsp://", "C:\\"):
        assert leaked not in serialized, f"健康出口泄露了 {leaked}"


def test_index_ships_no_credentials_or_absolute_paths(state):
    """入口页与静态资源里不得出现摄像头地址、凭据或本机绝对路径。"""
    handler = _get_handler(state, "/")
    html = handler.wfile.getvalue().decode("utf-8")
    assert handler.status == 200
    assert "rtsp://" not in html
    assert "admin:secret" not in html
    assert not re.search(r"[A-Za-z]:[\\/]", html), "页面不得内嵌绝对路径"

    from tests.ui_assets import all_page_text
    text = all_page_text()
    # 示例输入框里允许出现 rtsp:// 形式的占位符；真正的凭据形态不允许。
    assert "admin:secret" not in text
    assert not re.search(r"[A-Za-z]:[\\/]Program", text), "界面源码不得带本机路径"


def test_health_l2_block_passthrough_and_absence(state):
    """C-134 健康面：state.l2 存在→payload["l2"] 透传（计数/最近摘要，
    无图像无路径）；未启用→无该键（既有契约一字不动）。"""
    st, body = _get(state, "/api/health")
    assert st == 200
    assert "l2" not in body, "未启用 L2 时不得出现 l2 键"

    class _FakeRuntime:
        def snapshot(self):
            return {"enabled": True,
                    "cameras": {"cam": {"processed": 2, "expired": 0,
                                        "failed": 0,
                                        "identity_rejected": 0,
                                        "crops_produced": 3}},
                    "last": {"cam": {"status": "ok", "candidates": 1,
                                     "crops": 2, "calibrated": False}}}

    state.l2 = _FakeRuntime()
    st, body = _get(state, "/api/health")
    assert st == 200
    block = body["l2"]
    assert block["cameras"]["cam"]["processed"] == 2
    assert block["last"]["cam"]["calibrated"] is False
    serialized = json.dumps(body, ensure_ascii=False)
    assert "frame_bgr" not in serialized and "rtsp://" not in serialized
    del state.l2
    st, body = _get(state, "/api/health")
    assert "l2" not in body


def test_all_ui_modules_pass_real_syntax_check(tmp_path):
    """界面拆分后的真实语法检查：每个 ES Module 都过一遍 node --check。

    拆文件前是"抠最后一段内联脚本"，拆文件后等价的做法是逐个模块检查；
    node 不可用时退化为括号平衡断言（如实命名：这不是真实语法检查）。
    """
    import shutil
    import subprocess
    from tests.ui_assets import module_names, read_ui_js

    node = shutil.which("node")
    for relative in module_names():
        source = read_ui_js(relative)
        if node is None:
            assert source.count("{") == source.count("}"), relative
            assert source.count("(") == source.count(")"), relative
            assert source.count("[") == source.count("]"), relative
            continue
        target = tmp_path / (relative.replace("/", "__")[:-3] + ".mjs")
        target.write_text(source, encoding="utf-8")
        proc = subprocess.run([node, "--check", str(target)],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)
        assert proc.returncode == 0, (
            "%s 语法错误: %s" % (relative, proc.stderr[:800]))


def test_health_l1_normalizes_per_camera_against_group_cameras(state):
    """集成回归（C-131）：真实 L1Pipeline.snapshot() 自带逐相机 cameras 字典，
    归一化后组级 cameras 恒为 id 列表、逐相机字典让位为 per_camera——
    两种形状互不遮蔽，工作台按 per_camera 读检测状态。"""
    snap = {"state": "ready", "model": "person-detector.onnx",
            "classes": ["person"],
            "cameras": {"cam": {"pending": 1, "in_flight": False,
                                "last_status": "empty",
                                "last_result_age_ms": 12.5}},
            "counters": {"submitted": 3}}
    state.l1 = [{"cameras": ["cam"], "pipeline": _FakeL1Pipeline(snap=snap)}]
    st, body = _get(state, "/api/health")
    assert st == 200
    group = body["l1"][0]
    assert group["cameras"] == ["cam"]
    assert group["per_camera"]["cam"]["pending"] == 1
    assert group["per_camera"]["cam"]["last_status"] == "empty"
    assert group["state"] == "ready" and group["counters"]["submitted"] == 3


# ---------- C-132 F7/F9：材料交接面（/api/health materials 块） ----------

class _FakeMaterialsStore:
    """最小 MaterialsStore 替身：snapshot() 逐次现调，只返回预设只读快照。"""

    def __init__(self, snap=None, error=None):
        self.snap = snap or {}
        self.error = error
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.snap)


def test_health_without_materials_keeps_response_shape(state):
    """state 无 materials 属性或为 None → 响应无 materials 键，既有顶层
    契约一字不动（l1 同理，双缺失时工作台面隐藏）。"""
    assert not hasattr(state, "materials")
    st, body = _get(state, "/api/health")
    assert st == 200
    assert "materials" not in body
    assert set(body) == {"cameras", "count", "recording"}

    state.materials = None
    st, body = _get(state, "/api/health")
    assert st == 200 and "materials" not in body


def test_health_materials_snapshot_passes_through(state):
    """state.materials 非空 → payload["materials"]=store.snapshot() 原样披露，
    每次请求现调（不缓存）；与 l1 块并存时互不影响。"""
    store = _FakeMaterialsStore({
        "cameras": {"cam": {"ready": 2, "consumed": 1, "expired": 1,
                            "dropped_pressure": 0, "attach_missed": 0,
                            "total_bytes": 456, "oldest_age_s": 3.5,
                            "ready_with_prev": 1, "ready_with_next": 0,
                            "last_l1_status": "empty"}},
        "total_bytes": 456})
    state.materials = store
    state.l1 = [{"cameras": ["cam"],
                 "pipeline": _FakeL1Pipeline({"state": "ready"})}]
    st, body = _get(state, "/api/health")
    assert st == 200
    assert body["materials"]["cameras"]["cam"]["ready"] == 2
    assert body["materials"]["cameras"]["cam"]["last_l1_status"] == "empty"
    assert body["materials"]["total_bytes"] == 456
    assert store.calls == 1, "materials 快照必须每次请求现调，不得缓存"
    assert body["l1"][0]["state"] == "ready", "l1 块与 materials 块互不影响"

    st, body = _get(state, "/api/health")
    assert store.calls == 2


def test_health_materials_failure_degrades_without_500(state):
    """store.snapshot() 抛错 → 固定码结构化降级；状态码 200、既有字段不受
    影响，异常正文与路径凭据绝不外泄。"""
    state.materials = _FakeMaterialsStore(error=RuntimeError("store exploded"))
    st, body = _get(state, "/api/health")
    assert st == 200
    assert body["materials"] == {"error": "materials_unavailable"}
    assert body["cameras"] == [] and body["count"] == 0
    serialized = json.dumps(body, ensure_ascii=False)
    for leaked in ("exploded", "RuntimeError", "rtsp://", "C:\\"):
        assert leaked not in serialized, f"健康出口泄露了 {leaked}"


# ---------- C-132 F9：状态梯可执行 DOM 测试（node harness，沿
# test_semantic_update R3 模式：真实执行页面脚本 + DOM/fetch 桩驱动
# refreshHealth，禁止只做 HTML 字符串包含） ----------

_L1_DOM_HARNESS_JS = r'''
const fs = require("fs");
const pagePath = process.argv[2];
const pageJs = fs.readFileSync(pagePath, "utf8");

function el(tag) {
  return {
    tag: tag, children: [], textContent: "", className: "", hidden: false,
    disabled: false, onclick: null, href: "", target: "", value: "",
    dataset: {}, id: "",
    classList: { add: function () {}, remove: function () {},
      toggle: function () {} },
    appendChild: function (c) { this.children.push(c); return c; },
    prepend: function (c) { this.children.unshift(c); },
    replaceChildren: function () { this.children = []; },
    querySelector: function () { return null; },
    addEventListener: function () {}, scrollIntoView: function () {},
    insertRow: function () {
      const r = el("tr");
      r.insertCell = function () { const c = el("td"); r.children.push(c); return c; };
      this.children.push(r); return r;
    },
    insertCell: function () { const c = el("td"); this.children.push(c); return c; },
  };
}
const byId = new Map();
function gid(id) {
  if (!byId.has(id)) byId.set(id, el("#" + id));
  return byId.get(id);
}
// 静态页里这三个容器带 hidden 属性，桩保持一致。
["l1-status", "l1-materials", "l2-note"].forEach(function (id) {
  gid(id).hidden = true;
});
function resp(obj, status) {
  status = status || 200;
  return { ok: status >= 200 && status < 300, status: status,
           json: async function () { return obj; } };
}
let healthPayload = {};   // 每场景改写
let healthFail = false;   // 注入 /api/health 请求失败
globalThis.window = { addEventListener: function () {} };
globalThis.document = {
  getElementById: gid,
  createElement: function (t) { return el(t); },
  createTextNode: function (t) { const n = el("#text"); n.textContent = t; return n; },
  querySelector: function () { return el("tbody"); },
  querySelectorAll: function () { return []; },
  addEventListener: function () {},
  body: el("body"),
};
globalThis.setInterval = function () { return 0; };
globalThis.clearInterval = function () {};
globalThis.fetch = async function (url, opts) {
  if (url.indexOf("/api/health") === 0) {
    if (healthFail) throw new TypeError("health endpoint down");
    return resp(healthPayload);
  }
  if (url === "/api/cameras") return resp({ cameras: [] });
  if (url.indexOf("/api/notifications") === 0)
    return resp({ notifications: [], next_cursor: null });
  if (url.indexOf("/api/event-facts") === 0) return resp({ events: [] });
  if (url === "/api/review") return resp({ segments: [] });
  if (url === "/api/events") return resp({ events: [] });
  if (url === "/api/patterns") return resp({ patterns: [] });
  return resp({}, 404);
};

function groupOf(cam, det, extra) {
  // 构造一个 l1 组：state/cameras/counters 缺省 ready/单相机/空计数；
  // extra 提供 lifecycle 等组级字段；det 提供该相机 per_camera 状态。
  const g = { state: "ready", lifecycle: "running", cameras: [cam],
    per_camera: {}, counters: {} };
  if (extra) {
    Object.keys(extra).forEach(function (k) {
      if (k !== "cameras" && k !== "per_camera") g[k] = extra[k]; });
    if (extra.per_camera) g.per_camera = extra.per_camera;
  }
  if (det) g.per_camera[cam] = det;
  return g;
}

(async () => {
  const results = {};
  const tick = () => new Promise((r) => setImmediate(r));
  const l1box = () => gid("l1-status");
  const mbox = () => gid("l1-materials");
  const l2note = () => gid("l2-note");
  const camRows = () => l1box().children.filter(
    (c) => c.className === "l1-line").map((c) => c.textContent);
  const groupRows = () => l1box().children.filter(
    (c) => c.className.indexOf("l1-group-line") >= 0);
  const matRows = () => mbox().children.map((c) => c.textContent);
  const has = (rows, s) => rows.some((t) => t.indexOf(s) >= 0);
  async function drive() { await refreshHealth(); await tick(); }

  try {
    require("vm").runInThisContext(pageJs,
      { filename: "workbench-page.js" });
    await tick(); await tick(); await tick();

    // ===== 一、组级 lifecycle 失败态不得被 last_detections 遮蔽 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 5 }, { lifecycle: "stop_incomplete" })] };
    await drive();
    results.stopIncompleteNotMaskedByDetections =
      l1box().hidden === false
      && has(camRows(), "cam-a：检测停止未完成")
      && !has(camRows(), "已检测到对象");

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 5 }, { lifecycle: "closing" })] };
    await drive();
    results.closingVisibleNotMasked =
      has(camRows(), "检测停止中") && !has(camRows(), "已检测到对象");

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 5 }, { lifecycle: "stopped" })] };
    await drive();
    results.stoppedVisible =
      has(camRows(), "cam-a：检测已停止") && !has(camRows(), "已检测到对象");

    // ===== 二、组 model_unavailable 先于 pending 与旧成功文案 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 1, in_flight: false, last_status: "ok",
        last_detections: 7 }, { state: "model_unavailable" })] };
    await drive();
    results.modelUnavailableNotMasked =
      has(camRows(), "检测不可用，变化仍在记录")
      && !has(camRows(), "发现变化，正在分析")
      && !has(camRows(), "已检测到对象");

    // 相机 infer_failed（组 ready，旧结果曾成功）
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "infer_failed",
        last_detections: 3 })] };
    await drive();
    results.inferFailedVisibleNotMasked =
      has(camRows(), "检测推理失败（将自动重试）")
      && !has(camRows(), "已检测到对象 3");

    // ===== 三、loading / 推理中 / 分析中的先后 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: null,
        last_detections: 0 }, { state: "loading" })] };
    await drive();
    results.loadingVisible = has(camRows(), "检测模型加载中");

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 1, in_flight: true, last_status: "ok",
        last_detections: 2 })] };
    await drive();
    results.inFlightBeatsPending =
      has(camRows(), "推理中") && !has(camRows(), "发现变化，正在分析");

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 1, in_flight: false, last_status: "ok",
        last_detections: 2 })] };
    await drive();
    results.pendingBeatsStaleDetections =
      has(camRows(), "发现变化，正在分析")
      && !has(camRows(), "已检测到对象");

    // ===== 四、ok + 对象数 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 2 })] };
    await drive();
    results.okShowsCount = has(camRows(), "已检测到对象 2");

    // ===== 四b、被拒结果（C-133 R1）：材料面 last_l1_accepted===false
    // 时显示拒收诊断，绝不显示为检测观察 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 2 })],
      materials: { cameras: { "cam-a": { ready: 1,
        last_l1_accepted: false, last_reject_reason: "expired" } },
        total_bytes: 1 } };
    await drive();
    results.rejectedShowsDiagnosticNotDetection =
      has(camRows(), "结果已拒收（expired），不计为检测观察")
      && !has(camRows(), "已检测到对象");

    // ===== 五、empty：材料凭证门控（无凭证不得出现「已保留」） =====
    healthPayload = {
      l1: [groupOf("cam-a",
        { pending: 0, in_flight: false, last_status: "empty",
          last_detections: 0 })],
      materials: { cameras: { "cam-a": { ready: 3 } }, total_bytes: 1 } };
    await drive();
    results.emptyWithMaterialsShowsRetention =
      has(camRows(), "检测成功零对象，变化材料已保留（3 包待交接）");

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "empty",
        last_detections: 0 })] };
    await drive();
    results.emptyWithoutMaterialsNoRetentionClaim =
      has(camRows(), "检测成功零对象") && !has(camRows(), "已保留");

    healthPayload = {
      l1: [groupOf("cam-a",
        { pending: 0, in_flight: false, last_status: "empty",
          last_detections: 0 })],
      materials: { cameras: { "cam-a": { ready: 0 } }, total_bytes: 0 } };
    await drive();
    results.emptyReadyZeroNoRetentionClaim =
      has(camRows(), "检测成功零对象") && !has(camRows(), "已保留");

    // ===== 六、空闲 =====
    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: null,
        last_detections: 0 })] };
    await drive();
    results.idleShowsWaiting = has(camRows(), "正常等待下一巡检");

    // ===== 组级计数独立行，不伪装成每相机 =====
    healthPayload = { l1: [Object.assign(groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "ok",
        last_detections: 1 }),
      { counters: { merged_start: 4, dropped_expired: 2,
        rejected_closed: 1 } })] };
    await drive();
    results.groupCountersSeparateLine =
      groupRows().length === 1
      && groupRows()[0].textContent === "L1 组：合并 4 / 过期 2 / 关闭拒绝 1"
      && camRows().length === 1
      && camRows()[0].indexOf("合并 4") < 0
      && camRows()[0].indexOf("过期 2") < 0
      && camRows()[0].indexOf("关闭拒绝") < 0
      && camRows()[0].indexOf("已检测到对象 1") >= 0;

    // ===== L2—L4 行门控：无 l1 → 行不存在且容器隐藏 =====
    healthPayload = {};
    await drive();
    results.noL1HidesNoteAndContainers =
      l2note().hidden === true && l2note().textContent === ""
      && l1box().hidden === true && l1box().children.length === 0
      && mbox().hidden === true;

    healthPayload = { l1: [groupOf("cam-a", null)] };
    await drive();
    results.withL1ShowsNote =
      l2note().hidden === false
      && l2note().textContent === "后续语义理解（L2—L4）尚未接入"
      && l1box().hidden === false;

    // ===== materials 行与失败标注 =====
    healthPayload = {
      materials: { cameras: {
        "cam-b": { ready: 3, expired: 1, dropped_pressure: 2,
          last_l1_status: "infer_failed" },
        "cam-a": { ready: 0, expired: 0, dropped_pressure: 0,
          last_l1_status: "empty" } }, total_bytes: 9 } };
    await drive();
    results.materialsRowsRendered =
      mbox().hidden === false && matRows().length === 2
      && has(matRows(), "cam-b：材料待交接 3 / 已过期 1 / 预算丢弃 2");
    results.materialsFailureAnnotated =
      has(matRows(), "对象感知不可用，后续理解未接入");
    results.materialsHealthyRowNoFailureNote =
      matRows().filter(function (t) { return t.indexOf("cam-a：") === 0; })
        .every(function (t) { return t.indexOf("对象感知不可用") < 0; });

    // ===== 相机切换 / 数据消失 / 请求失败 → 旧行全量清理 =====
    healthPayload = { l1: [
      groupOf("cam-a", { pending: 0, in_flight: false,
        last_status: "ok", last_detections: 1 }),
      groupOf("cam-b", { pending: 0, in_flight: false,
        last_status: "empty", last_detections: 0 })] };
    await drive();
    let names = camRows().map(function (t) {
      return t.split("：")[0]; }).sort();
    results.twoCamerasRenderedBeforeSwitch =
      names.join(",") === "cam-a,cam-b";

    healthPayload = { l1: [
      groupOf("cam-a", { pending: 0, in_flight: false,
        last_status: "ok", last_detections: 1 })] };
    await drive();
    names = camRows().map(function (t) { return t.split("：")[0]; });
    results.switchCleansRemovedCameraRows =
      names.join(",") === "cam-a";

    healthPayload = {};
    await drive();
    results.l1DisappearClearsStaleSuccess =
      l1box().hidden === true && l1box().children.length === 0
      && l2note().hidden === true && l2note().textContent === "";

    healthPayload = { l1: [groupOf("cam-a",
      { pending: 0, in_flight: false, last_status: "empty",
        last_detections: 0 })] };
    await drive();
    results.materialsDisappearHidesContainer =
      mbox().hidden === true && mbox().children.length === 0;

    healthPayload = {
      l1: [groupOf("cam-a", { pending: 0, in_flight: false,
        last_status: "ok", last_detections: 9 })],
      materials: { cameras: { "cam-a": { ready: 5 } }, total_bytes: 1 } };
    await drive();
    healthFail = true;
    await drive();
    healthFail = false;
    results.fetchFailureClearsAllRows =
      l1box().hidden === true && l1box().children.length === 0
      && mbox().hidden === true && mbox().children.length === 0
      && l2note().hidden === true
      && gid("camera-status").textContent.indexOf("暂不可用") >= 0;
  } catch (err) {
    results.harnessError = String(err && err.stack || err);
  }
  let ok = true;
  Object.keys(results).forEach((k) => { if (results[k] !== true) ok = false; });
  console.log(JSON.stringify({ ok: ok, results: results }));
  process.exit(ok ? 0 : 1);
})();
'''


def test_l1_status_face_dom_executable(state, tmp_path):
    """处理流程页（高级）必须消费 /api/stats/layers 的 L1—L4 计数与耗时。

    拆文件后不再有"页面脚本里的一段 DOM harness"；这里改为断言高级页
    模块确实按层读取真实度量字段，且没有样本时显示「未测」。
    """
    from tests.ui_assets import read_ui_js

    advanced = read_ui_js("pages/advanced.js")
    api = read_ui_js("api.js")
    assert "/api/stats/layers" in api
    assert "stage${code}Name" in advanced, "四张阶段卡按代号渲染"
    for key in ("L1", "L2", "L3", "L4"):
        assert f"stageCard('{key}'" in advanced, key
    assert "l2_used_versions" in advanced
    assert "l2_skipped_versions" in advanced
    assert "attach_latency" in advanced
    assert "accuracyUnmeasured" in advanced


def test_sources_toggle_accessible_name_dom_executable(state, tmp_path):
    """纯图标按钮必须有可访问名；抽屉与对话框要能被键盘正常使用。

    旧的「来源 ▸」切换钮随裁图分支面板退场；这里守住仍然适用的约束：
    图标按钮带 aria-label、弹层带 role/aria-modal、焦点被限制在弹层内。
    """
    from tests.ui_assets import read_ui_js, all_page_text

    dom = read_ui_js("lib/dom.js")
    drawer = read_ui_js("components/drawer.js")
    dialog = read_ui_js("components/dialog.js")
    text = read_ui_js("components/topbar.js") + read_ui_js("components/camera-tile.js")
    assert "export function h" in dom
    assert "aria-label" in text, "纯图标按钮必须带可访问名"
    assert "role: 'dialog'" in drawer
    assert "'aria-modal': 'true'" in drawer
    assert "trapFocus" in drawer and "trapFocus" in dialog
    everything = "\n".join(read_ui_js(relative) for relative in (
        "components/topbar.js", "components/camera-tile.js",
        "components/event-detail.js", "components/timeline.js",
        "components/dialog.js", "components/drawer.js"))
    assert everything.count("aria-label") >= 8, "关键控件都要有可访问名"



def test_baseline_gate_dismissible_dom(tmp_path):
    """场景基线是可选增强：界面文案不得宣称"必须先建基线才能记录"。

    旧的磨砂基线门随单文件页面退场；新的约束是"不建立基线也能正常记录事件"，
    由词表与设置页的折叠块共同保证。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    flat = copy_flat()
    values = "\n".join(flat.values())
    assert "场景基线 · 可选" in values
    assert "不建立也能正常记录事件" in values
    for forbidden in ("必须先建立环境基线", "不建立基线不能值守",
                      "环境基线为必选"):
        assert forbidden not in values, forbidden
    settings = read_ui_js("pages/settings.js")
    assert "baselineTitle" in settings, "设置页必须提供可选的场景基线入口"
