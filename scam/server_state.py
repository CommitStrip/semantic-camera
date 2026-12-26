"""server_state.py —— 工作台共享状态与数据库/证据查询层。"""

import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote

from . import image_io
from .environment import EnvironmentStore
from .evidence import EvidenceStore
from .models import build_provider
from .zones import Grid, normalize_zones, resolve_zone_set

CAMERA_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

RUNTIME_STATES = ("connecting", "online", "degraded", "stopped")
CAPABILITY_STATES = ("alerting", "monitor_only", "detector_unavailable")

ISSUE_ACTIONS = {
    "source_open_failed": "检查相机电源、网线与地址后等待自动重连",
    "source_read_failed": "检查网络与相机供电；持续失败请重启相机",
    "file_source_open_failed": "检查视频文件是否存在且可读；修好后等待自动重连",
    "file_source_read_failed": "检查视频文件是否完整可解码；读完会自动从头继续",
    "persistence_degraded": "审查段或告警未能写入本机数据库；检查磁盘空间与数据库可写性",
    "detector_missing": "把检测模型放到配置路径后重启值守",
    "detector_load_failed": "确认模型文件完整且 onnxruntime 可用后重启值守",
    "workbench_port_in_use": "关闭占用该端口的程序，或用 --port 改用其它端口",
}

_STATE_HINTS = {
    "connecting": "连接中：正在建立视频源连接",
    "online": "在线",
    "degraded": "断流：视频源未能打开或读取失败",
    "stopped": "已停止：值守线程已退出",
}
_CAPABILITY_HINTS = {
    "alerting": "检测告警已启用",
    "monitor_only": "仅预览：管理员未启用检测器",
    "detector_unavailable": "检测不可用：模型缺失或加载失败",
}


def issue(code):
    """固定 issue code → 去凭据的结构化 issue；未知 code 返回 None。"""
    action = ISSUE_ACTIONS.get(code)
    return {"code": code, "action": action} if action is not None else None


def _hint(state, capability, problem, persistence=None):
    if state == "stopped":
        return _STATE_HINTS["stopped"]
    if problem is not None:
        base = f"{_STATE_HINTS[state]}；{problem['action']}"
    else:
        base = f"{_STATE_HINTS[state]}；{_CAPABILITY_HINTS[capability]}"
    if persistence is not None:
        base = f"{base}；{persistence['action']}"
    return base


def _public_health_payload(payload):
    """把 health 响应压成可公开的脱敏形态。"""
    from .public_diagnostics import redact_payload
    if not isinstance(payload, dict):
        return {}
    public = {}
    public_runtime = None
    for key, value in payload.items():
        if key == "runtime":
            continue
        if key == "runtime_public":
            public_runtime = value
            continue
        public[key] = value
    if public_runtime is not None:
        public["runtime"] = public_runtime
    elif "runtime" in payload:
        public["runtime"] = redact_payload(payload["runtime"])
    return redact_payload(public)


def _recording_ref_view(row):
    item = {key: row[key] for key in (
        "ref_id", "camera_id", "segment_start", "offset_start_s",
        "offset_end_s", "t_start", "t_end", "align", "state")}
    item["segment"] = os.path.basename(str(row["segment_path"]))
    item["url"] = "/api/convergence/recording/%s#t=%.1f,%.1f" % (
        quote(str(row["ref_id"]), safe=""), float(row["offset_start_s"]),
        float(row["offset_end_s"]))
    return item


def _encode_notify_cursor(row):
    raw = json.dumps([row["created_at"], row["notification_id"]],
                     separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_notify_cursor(token):
    if not isinstance(token, str) or not token or len(token) > 512:
        raise ValueError("invalid cursor")
    try:
        data = json.loads(base64.urlsafe_b64decode(token.encode("ascii")))
    except Exception:
        raise ValueError("invalid cursor")
    if (not isinstance(data, list) or len(data) != 2
            or isinstance(data[0], bool)
            or not isinstance(data[0], (int, float))
            or not isinstance(data[1], str) or not data[1]
            or len(data[1]) > 200
            or "/" in data[1] or "\\" in data[1]
            or not math.isfinite(float(data[0]))):
        raise ValueError("invalid cursor")
    return (float(data[0]), data[1])


class CameraRuntimeRegistry:
    """逐相机运行/能力状态的线程安全真值。"""

    def __init__(self, camera_ids):
        ids = [str(camera_id) for camera_id in camera_ids]
        if len(ids) != len(set(ids)):
            raise ValueError("camera ids must be unique")
        self._lock = threading.Lock()
        self._order = sorted(ids)
        self._cameras = {
            camera_id: {
                "camera": camera_id, "state": "connecting",
                "capability": "monitor_only", "issue": None,
                "detector_issue": None, "persistence_issue": None,
            }
            for camera_id in ids
        }

    def _write(self, camera_id, **fields):
        with self._lock:
            try:
                entry = self._cameras[str(camera_id)]
            except KeyError as exc:
                raise KeyError(f"unknown camera: {camera_id}") from exc
            entry.update(fields)

    def _set_state(self, camera_id, state, problem):
        if state not in RUNTIME_STATES:
            raise ValueError(f"unknown runtime state: {state!r}")
        self._write(camera_id, state=state, issue=problem)

    def starting(self, camera_id):
        self._set_state(camera_id, "connecting", None)

    def online(self, camera_id):
        self._set_state(camera_id, "online", None)

    def degraded(self, camera_id, code):
        problem = issue(code)
        if problem is None:
            raise ValueError(f"unknown issue code: {code!r}")
        self._set_state(camera_id, "degraded", problem)

    def detector(self, camera_id, capability, code=None):
        if capability not in CAPABILITY_STATES:
            raise ValueError(f"unknown capability: {capability!r}")
        self._write(camera_id, capability=capability, detector_issue=issue(code))

    def persistence(self, camera_id, code=None):
        problem = issue(code)
        if code is not None and problem is None:
            raise ValueError(f"unknown issue code: {code!r}")
        self._write(camera_id, persistence_issue=problem)

    def stopped(self, camera_id):
        self._set_state(camera_id, "stopped", None)

    def snapshot(self):
        with self._lock:
            cameras = []
            for camera_id in self._order:
                entry = self._cameras[camera_id]
                problem = entry["issue"] or entry["detector_issue"]
                persistence = entry.get("persistence_issue")
                hint = _hint(entry["state"], entry["capability"], problem, persistence)
                detector_problem = entry["detector_issue"]
                if (entry["state"] != "stopped" and entry["issue"] is not None
                        and detector_problem is not None):
                    hint += (f"；{_CAPABILITY_HINTS[entry['capability']]}"
                             f"；{detector_problem['action']}")
                cameras.append({
                    "camera": entry["camera"],
                    "state": entry["state"],
                    "capability": entry["capability"],
                    "issue": dict(problem) if problem is not None else None,
                    "detector_issue": dict(detector_problem) if detector_problem is not None else None,
                    "persistence_issue": dict(persistence) if persistence is not None else None,
                    "hint": hint,
                })
        return {"cameras": cameras, "count": len(cameras)}


class WorkbenchDbUnavailable(RuntimeError):
    """工作台数据库不可用。"""


class WorkbenchState:
    """工作台共享状态：SQLite 查询、证据读取与收敛事件视图。"""

    def __init__(self, db_path, evidence_root=None, environment_provider=None,
                 config_path=None, legacy_db=None):
        self.db_path = db_path
        self.legacy_db = legacy_db
        self.config_path = config_path
        self.convergence_db = None
        self.baseline_db = None
        self._baseline_schema_ready = set()
        self.access = {}
        self.evidence = EvidenceStore(
            evidence_root or os.path.join(
                os.path.dirname(os.path.abspath(db_path)), "evidence"))
        self.monitors = {}
        self.recorders = None
        self.runtime = None
        self.understanding_enabled = None
        self.runtime_instance_id = uuid.uuid4().hex
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.environment_provider = (
            environment_provider if environment_provider is not None
            else build_provider({"channel": "local"}))
        self._lock = threading.Lock()
        self._frame_jpeg_cache = {}
        self._frame_cache_lock = threading.Lock()
        self._cameras_error = None

    def _conn(self):
        try:
            conn = sqlite3.connect(self.db_path)
        except sqlite3.Error as exc:
            raise WorkbenchDbUnavailable(type(exc).__name__) from None
        conn.row_factory = sqlite3.Row
        return conn

    def _baseline_conn(self):
        target = self.baseline_db or self.legacy_db or self.db_path
        try:
            conn = sqlite3.connect(target)
        except sqlite3.Error as exc:
            raise WorkbenchDbUnavailable(type(exc).__name__) from None
        conn.row_factory = sqlite3.Row
        if target not in self._baseline_schema_ready:
            from .db import init_schema
            init_schema(conn)
            self._baseline_schema_ready.add(target)
        return conn

    # -- 相机与区域 -----------------------------------------------------------

    def cameras(self):
        try:
            conn = self._conn()
        except WorkbenchDbUnavailable as exc:
            self._cameras_error = str(exc)
            return []
        try:
            rows = conn.execute("SELECT DISTINCT camera FROM zones").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
        historical = [r[0] for r in rows]
        current = []
        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            try:
                snap = runtime.snapshot() or {}
                for row in (snap.get("cameras") or []):
                    if isinstance(row, dict) and isinstance(row.get("camera"), str) and row["camera"]:
                        current.append(row["camera"])
            except Exception:
                pass
        configured = []
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            venue = {}
        for item in (venue.get("cameras") or []):
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                configured.append(item["id"])
        return [{"id": cam} for cam in dict.fromkeys(current + historical + configured)]

    def cameras_result(self):
        self._cameras_error = None
        items = self.cameras()
        if self._cameras_error:
            return {"ok": False, "error": "db_unavailable",
                    "detail": self._cameras_error, "cameras": []}
        return {"ok": True, "error": None, "cameras": items}

    def zones(self, camera_id):
        conn = self._conn()
        try:
            row = conn.execute("SELECT data FROM zones WHERE camera = ?", (camera_id,)).fetchone()
            return json.loads(row["data"]) if row else []
        finally:
            conn.close()

    def _camera_grid(self, camera_id):
        monitor = self.monitors.get(camera_id)
        if monitor is not None and getattr(monitor, "grid", None) is not None:
            return monitor.grid
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            venue = {}
        for camera in (venue.get("cameras") or []):
            if isinstance(camera, dict) and camera.get("id") == camera_id:
                spec = camera.get("grid")
                if isinstance(spec, dict):
                    try:
                        base = Grid()
                        return Grid(rows=int(spec.get("rows") or base.rows),
                                    cols=int(spec.get("cols") or base.cols))
                    except (TypeError, ValueError):
                        break
                break
        return Grid()

    def _camera_archive_zones(self, camera_id):
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            return []
        for camera in (venue.get("cameras") or []):
            if isinstance(camera, dict) and camera.get("id") == camera_id:
                zones = camera.get("zones")
                return list(zones) if isinstance(zones, list) else []
        return []

    def _zone_dbs(self):
        dbs = []
        for attr in ("db_path", "convergence_db", "legacy_db"):
            path = getattr(self, attr, None)
            if path and path not in dbs:
                dbs.append(path)
        return dbs

    def zone_config(self, camera_id):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        known = [item.get("id") for item in self.cameras() if isinstance(item, dict)]
        if camera_id not in known:
            return None
        monitor = self.monitors.get(camera_id)
        grid = self._camera_grid(camera_id)
        zones, source = resolve_zone_set(
            camera_id, self._zone_dbs(), self._camera_archive_zones(camera_id))
        return {
            "camera": camera_id,
            "grid": {"rows": grid.rows, "cols": grid.cols},
            "zones": zones,
            "zone_source": source,
            "runtime": "active" if monitor is not None else "restart_required",
            "revision": monitor.zone_revision if monitor is not None else None,
            "pending": monitor._pending_zones is not None if monitor is not None else False,
        }

    def save_zones(self, camera_id, zones, *, expected_revision=None):
        if not CAMERA_ID_RE.match(camera_id or ""):
            raise ValueError(f"非法 camera_id: {camera_id!r}")
        monitor = self.monitors.get(camera_id)
        grid = self._camera_grid(camera_id)
        if expected_revision is not None and monitor is not None:
            if monitor.zone_revision is not None and monitor.zone_revision != expected_revision:
                raise ValueError("区域已被其他会话修改，请重新打开编辑器")
        zones = normalize_zones(zones, grid)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO zones (camera, data) VALUES (?,?)",
                (camera_id, json.dumps(zones, ensure_ascii=False)))
            conn.commit()
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise WorkbenchDbUnavailable(f"save_zones:{type(exc).__name__}") from None
        finally:
            conn.close()
        revision = monitor.request_zone_update(zones) if monitor is not None else None
        return {
            "runtime": "queued" if monitor is not None else "restart_required",
            "revision": revision,
            "zones": zones,
        }

    # -- 环境与基线 -----------------------------------------------------------

    def environment_status(self, camera_id):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        if camera_id not in self.monitors and not any(
                c["id"] == camera_id for c in self.cameras()):
            return None
        conn = self._baseline_conn()
        try:
            profile = EnvironmentStore(conn).load(camera_id)
        finally:
            conn.close()
        channel = getattr(self.environment_provider, "name", None)
        return {
            "camera": camera_id, "profile": profile,
            "state": "ready" if profile else "required",
            "channel": channel if channel in ("local", "cloud") else None,
        }

    def analyze_environment(self, camera_id, *, cloud_confirmed=False):
        if self.environment_status(camera_id) is None:
            return "unknown", None
        monitor = self.monitors.get(camera_id)
        frame = getattr(monitor, "latest_frame_bgr", None)
        if frame is None:
            return "unavailable", None
        try:
            frame = frame.copy()
        except (AttributeError, TypeError, ValueError):
            return "unavailable", None
        conn = self._baseline_conn()
        try:
            return EnvironmentStore(conn).analyze(
                camera_id, provider=self.environment_provider,
                frame_bgr=frame, cloud_confirmed=cloud_confirmed)
        finally:
            conn.close()

    def _record_baseline_failure(self, camera_id, summary):
        from .db import record_environment_baseline_failure
        conn = self._baseline_conn()
        try:
            record_environment_baseline_failure(conn, camera_id, summary=summary)
        finally:
            conn.close()

    def _legacy_environment_profile(self, camera_id):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        conn = self._baseline_conn()
        try:
            return EnvironmentStore(conn).load(camera_id)
        finally:
            conn.close()

    def environment_baseline(self, camera_id):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        from .db import environment_baseline_status
        conn = self._baseline_conn()
        try:
            status = environment_baseline_status(conn, camera_id)
        finally:
            conn.close()
        legacy = self._legacy_environment_profile(camera_id)
        status["legacy_profile"] = bool(legacy)
        status["evidence_available"] = False
        if status.get("state") == "baseline_required" and legacy:
            status["reason"] = "legacy_profile_without_evidence"
        if status.get("state") == "ready":
            try:
                self.evidence.read_scene_frame(
                    status["evidence_path"],
                    sha256=status.get("evidence_sha256"),
                    size_bytes=status.get("evidence_size"))
                status["evidence_available"] = True
            except (ValueError, TypeError):
                status["state"] = "evidence_broken"
                status["evidence_available"] = False
                status["reason"] = "evidence_missing_or_corrupt"
        if status.get("model_id") == "unknown":
            status["comparison_insufficient"] = True
        status.pop("evidence_path", None)
        status.pop("evidence_sha256", None)
        status.pop("evidence_size", None)
        return status

    def environment_baseline_history_v2(self, camera_id, limit=20):
        from .db import environment_baseline_history, get_environment_baseline
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        conn = self._baseline_conn()
        try:
            rows = environment_baseline_history(conn, camera_id, limit=limit)
            for row in rows:
                full = get_environment_baseline(conn, row["baseline_id"])
                available = False
                if full is not None and full.get("evidence_path"):
                    try:
                        self.evidence.read_scene_frame(
                            full["evidence_path"],
                            sha256=full.get("evidence_sha256"),
                            size_bytes=full.get("evidence_size"))
                        available = True
                    except (ValueError, TypeError):
                        available = False
                row["evidence_available"] = available
                row["is_current"] = (row.get("status") == "valid")
                if row.get("model_id") == "unknown":
                    row["comparison_insufficient"] = True
            return rows
        finally:
            conn.close()

    def _discard_attempt_file(self, stored):
        try:
            check = self._baseline_conn()
            try:
                row = check.execute(
                    "SELECT COUNT(*) AS n FROM environment_baselines WHERE evidence_path=?",
                    (stored["path"],)).fetchone()
                referenced = int(row["n"])
            finally:
                check.close()
        except Exception:
            referenced = 1
        if referenced > 0:
            return
        try:
            self.evidence.discard_attempt_file(stored["path"], stored.get("owner_token"))
        except (ValueError, OSError):
            pass

    def read_baseline_frame(self, camera_id, baseline_id=None):
        from .db import environment_baseline_status, get_environment_baseline
        if baseline_id is not None and ("/" in baseline_id or "\\" in baseline_id or not baseline_id):
            return "unknown", None
        conn = self._baseline_conn()
        try:
            if baseline_id is None:
                status = environment_baseline_status(conn, camera_id)
                row = ({
                    "evidence_path": status.get("evidence_path"),
                    "evidence_sha256": status.get("evidence_sha256"),
                    "evidence_size": status.get("evidence_size"),
                    "camera": camera_id,
                } if status.get("state") in ("ready", "evidence_broken") else None)
            else:
                row = get_environment_baseline(conn, baseline_id)
                if row is not None and row.get("camera") != camera_id:
                    row = None
        finally:
            conn.close()
        if row is None or not row.get("evidence_path"):
            return "unavailable", None
        try:
            content = self.evidence.read_scene_frame(
                row["evidence_path"],
                sha256=row.get("evidence_sha256"),
                size_bytes=row.get("evidence_size"))
        except (ValueError, TypeError):
            return "corrupt", None
        return "available", content

    def _baseline_frame(self, camera_id):
        monitor = self.monitors.get(camera_id)
        frame = getattr(monitor, "latest_frame_bgr", None)
        if frame is not None:
            return frame
        runtime = getattr(self, "runtime", None)
        getter = getattr(runtime, "latest_frame", None)
        if callable(getter):
            try:
                return getter(camera_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    def establish_environment_baseline(self, camera_id, *, mode="first-use",
                                       cloud_confirmed=False):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return "unknown", None
        if camera_id not in self.monitors and not any(
                c["id"] == camera_id for c in self.cameras()):
            return "unknown", None
        with self._lock:
            building = getattr(self, "_baseline_building", None)
            if building is None:
                building = set()
                self._baseline_building = building
            if camera_id in building:
                return "busy", None
            building.add(camera_id)
        try:
            frame = self._baseline_frame(camera_id)
            if frame is None:
                self._record_baseline_failure(camera_id, "当前相机尚无可用画面")
                return "frame_unavailable", None
            try:
                frame = frame.copy()
            except (AttributeError, TypeError, ValueError):
                self._record_baseline_failure(camera_id, "当前相机尚无可用画面")
                return "frame_unavailable", None
            conn = self._baseline_conn()
            try:
                env_state, profile = EnvironmentStore(conn).analyze(
                    camera_id, provider=self.environment_provider,
                    frame_bgr=frame, cloud_confirmed=cloud_confirmed)
            finally:
                conn.close()
            if env_state != "ok" or not isinstance(profile, dict):
                reason = {
                    "confirmation_required": "云端识别需要逐次确认",
                    "invalid": "识别结果不完整，请重试",
                    "unavailable": "识别服务暂不可用",
                }.get(env_state, "识别失败")
                self._record_baseline_failure(camera_id, reason)
                return env_state, None
            import cv2
            try:
                ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            except (cv2.error, TypeError, ValueError):
                ok = False
            if not ok:
                self._record_baseline_failure(camera_id, "画面编码失败")
                return "unavailable", None
            jpeg = encoded.tobytes()
            expected = profile.get("frame_sha256")
            if expected and hashlib.sha256(jpeg).hexdigest() != expected:
                self._record_baseline_failure(camera_id, "画面与识别结果不一致")
                return "unavailable", None
            stored = self.evidence.save_scene_frame(
                camera=camera_id, frame_bytes=jpeg, established_at=time.time())
            from .db import establish_environment_baseline
            summary_parts = [str(profile.get(k) or "") for k in ("scene_type", "lighting", "risk_notes")]
            model_id = str(getattr(self.environment_provider, "model", "") or "unknown")
            provider_base = getattr(self.environment_provider, "base", None)
            try:
                from .environment import build_prompt
                fp_src = json.dumps(
                    {"model": model_id,
                     "base": str(provider_base) if provider_base else None,
                     "prompt": build_prompt()},
                    sort_keys=True, ensure_ascii=False)
                fingerprint = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
            except Exception:
                fingerprint = "unknown"
            if model_id == "unknown":
                fingerprint = "unknown"
            db_conn = self._baseline_conn()
            try:
                version = establish_environment_baseline(
                    db_conn, camera=camera_id,
                    baseline_id=f"baseline:{camera_id}:{uuid.uuid4().hex[:12]}",
                    established_at=time.time(),
                    established_via="review" if mode == "review" else "first-use",
                    scene_summary=" · ".join(p for p in summary_parts if p),
                    machine_state=str(profile.get("machine_state") or "unknown"),
                    profile=profile, model_id=model_id,
                    config_fingerprint=fingerprint,
                    evidence_path=stored["path"],
                    evidence_sha256=stored["sha256"],
                    evidence_size=stored["size_bytes"],
                    payload={
                        "frame_sha256": expected,
                        "provider_analyzed_at": profile.get("analyzed_at"),
                        "comparison_insufficient": model_id == "unknown",
                    })
            except Exception:
                db_conn.close()
                self._discard_attempt_file(stored)
                self._record_baseline_failure(camera_id, "基线写入失败")
                return "unavailable", None
            db_conn.close()
            if version is None:
                self._discard_attempt_file(stored)
                return "conflict", None
            return "ok", {
                "camera": camera_id, "version": version, "profile": profile,
                "model_id": model_id, "config_fingerprint": fingerprint,
                "comparison_insufficient": model_id == "unknown",
            }
        finally:
            with self._lock:
                getattr(self, "_baseline_building", set()).discard(camera_id)

    # -- 帧、录像与证据读取 ---------------------------------------------------

    def read_recording(self, asset_id):
        state, content = self.read_convergence_evidence(asset_id)
        if content is None:
            return ("unknown" if state == "ok" else state), None
        return "ok", content

    def read_frame(self, camera_id, max_width=1280, quality=85):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return "unknown", None
        monitor = self.monitors.get(camera_id)
        frame = monitor.latest_frame_bgr if monitor is not None else None
        if frame is None:
            runtime = getattr(self, "runtime", None)
            getter = getattr(runtime, "latest_frame", None)
            if callable(getter):
                try:
                    frame = getter(camera_id)
                except Exception:  # noqa: BLE001
                    frame = None
        if frame is None:
            return ("offline", None) if monitor is None else ("empty", None)
        # 缓存键用**帧身份**，不是 id(frame)。
        # id() 是对象地址：环里每次 push 都是新对象、旧对象回收后地址还会被
        # 复用，缓存几乎从不命中——预览每帧都重新做一次全尺寸 JPEG 编码，
        # 在 2 核机器上与检测抢 CPU，画面就卡。
        # 环条目自带 observed_at，同一帧的值稳定，用它做身份。
        stamp = None
        try:
            runtime = getattr(self, "runtime", None)
            latest = getattr(runtime, "latest_frame_entry", None)
            if callable(latest):
                entry = latest(camera_id)
                if entry:
                    stamp = entry[0]
        except Exception:  # noqa: BLE001
            stamp = None
        if stamp is None:
            stamp = id(frame)
        cache_key = (stamp, int(max_width), int(quality))
        with self._frame_cache_lock:
            cached = self._frame_jpeg_cache.get(camera_id)
            if cached is not None and cached[:3] == cache_key:
                return "available", cached[3]
        try:
            import cv2
            height, width = frame.shape[:2]
            if width > max_width:
                target_h = max(1, round(height * max_width / width))
                frame = cv2.resize(frame, (max_width, target_h), interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
            if not ok:
                return "encode_failed", None
            raw = encoded.tobytes()
            with self._frame_cache_lock:
                self._frame_jpeg_cache[camera_id] = (*cache_key, raw)
            return "available", raw
        except (AttributeError, TypeError, ValueError, OSError):
            return "encode_failed", None

    def read_evidence(self, asset_id):
        conn = self._conn()
        row = conn.execute(
            "SELECT path,kind,mime,size_bytes,sha256 FROM evidence_assets WHERE asset_id=?",
            (asset_id,)).fetchone()
        if row is None:
            conn.close()
            return "unknown", None

        def mark(st):
            conn.execute(
                "UPDATE evidence_assets SET state=?,updated_at=? WHERE asset_id=?",
                (st, time.time(), asset_id))
            conn.commit()

        if row["kind"] != "clean_best_frame" or row["mime"] != "image/jpeg":
            conn.close()
            return "unsupported", None
        try:
            full_path = self.evidence.resolve(row["path"])
        except (TypeError, ValueError, OSError):
            mark("corrupt")
            conn.close()
            return "corrupt", None
        try:
            with open(full_path, "rb") as handle:
                content = handle.read()
        except FileNotFoundError:
            mark("missing")
            conn.close()
            return "missing", None
        except OSError:
            mark("corrupt")
            conn.close()
            return "corrupt", None

        valid = content.startswith(b"\xff\xd8") and content.endswith(b"\xff\xd9")
        if row["size_bytes"] is not None:
            valid = valid and len(content) == int(row["size_bytes"])
        if row["sha256"]:
            valid = valid and hashlib.sha256(content).hexdigest() == row["sha256"]
        if not valid:
            mark("corrupt")
            conn.close()
            return "corrupt", None
        mark("available")
        conn.close()
        return "available", content

    def evidence_available(self, asset_id):
        key = str(asset_id or "")
        if not key or "/" in key:
            return False
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT kind,mime,path FROM evidence_assets WHERE asset_id=?",
                (key,)).fetchone()
            if row is None or row["kind"] != "clean_best_frame" or row["mime"] != "image/jpeg":
                return False
            try:
                full_path = self.evidence.resolve(row["path"])
            except (TypeError, ValueError, OSError):
                return False
            return os.path.isfile(full_path)
        finally:
            conn.close()

    def read_convergence_evidence(self, evidence_id):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return "unknown", None
        store = EventStore(path)
        try:
            row = store.conn.execute(
                "SELECT path, sha256, state FROM evidence WHERE evidence_id=?",
                (evidence_id,)).fetchone()
            if row is None:
                return "unknown", None
            if row["state"] != "available":
                return row["state"], None
            base = os.path.dirname(os.path.abspath(path))
            full = os.path.abspath(os.path.join(base, row["path"]))
            if not full.startswith(base + os.sep):
                return "corrupt", None
            with open(full, "rb") as handle:
                content = handle.read()
            if hashlib.sha256(content).hexdigest() != row["sha256"]:
                return "corrupt", None
            return "ok", content
        except FileNotFoundError:
            return "missing", None
        except (OSError, TypeError, ValueError):
            return "corrupt", None
        finally:
            store.close()

    # -- 用户反馈与旧库事件兼容 ------------------------------------------------

    @staticmethod
    def _decode_json_fields(item, fields):
        for field, fallback in fields:
            try:
                item[field] = json.loads(item.get(field) or "null")
            except (TypeError, ValueError):
                item[field] = fallback
            if item[field] is None:
                item[field] = fallback
        return item

    @staticmethod
    def _user_feedback_rows(conn, event_id, owner_kind="semantic"):
        try:
            from .win11_feedback import get_feedback
            return (get_feedback(conn, event_id, owner_kind="fact")
                    if owner_kind == "fact" else get_feedback(conn, event_id))
        except Exception:
            return None

    @staticmethod
    def _user_feedback_current(conn, event_id, owner_kind="semantic"):
        try:
            from .win11_feedback import get_feedback_summary
            return get_feedback_summary(conn, event_id, owner_kind=owner_kind)
        except Exception:
            return None

    @staticmethod
    def _user_feedback_supported(owner_kind="semantic"):
        try:
            import inspect
            from .win11_feedback import record_feedback
            return callable(record_feedback) and (
                owner_kind != "fact"
                or "owner_kind" in inspect.signature(record_feedback).parameters)
        except Exception:
            return False

    def record_user_feedback(self, event_id, *, display_name=None,
                             misreport=None, request_id=None, owner_kind="semantic"):
        from .win11_feedback import record_feedback
        conn = self._conn()
        outer_tx = conn.in_transaction
        try:
            kwargs = {"display_name": display_name, "misreport": misreport,
                      "request_id": request_id}
            if owner_kind == "fact":
                kwargs["owner_kind"] = "fact"
            result = record_feedback(conn, event_id, **kwargs)
            if result.get("status") in ("recorded", "idempotent") and not outer_tx:
                conn.commit()
            return result
        except Exception:
            if not outer_tx:
                conn.rollback()
            return {"status": "feedback_unavailable"}
        finally:
            if not outer_tx:
                conn.close()

    def event_detail(self, event_id):
        conn = self._conn()
        try:
            event_row = conn.execute(
                "SELECT * FROM semantic_events WHERE semantic_event_id=?",
                (event_id,)).fetchone()
            if event_row is None:
                return None
            event = self._decode_json_fields(dict(event_row), (("payload", {}),))
            event.pop("best_frame_path", None)
            review_row = conn.execute(
                "SELECT * FROM review_segments WHERE review_id=?",
                (event["review_id"],)).fetchone()
            object_row = conn.execute(
                "SELECT * FROM tracked_objects WHERE object_id=?",
                (event["object_id"],)).fetchone()
            assets = conn.execute(
                "SELECT asset_id,owner_type,owner_id,camera,kind,state,mime,"
                " t_start,t_end,score,size_bytes,sha256,created_at,updated_at,metadata"
                " FROM evidence_assets WHERE owner_type='semantic_event' AND owner_id=?"
                " ORDER BY created_at", (event_id,)).fetchall()
            user_feedback = self._user_feedback_rows(conn, event_id)
            user_feedback_current = self._user_feedback_current(conn, event_id)
        finally:
            conn.close()
        review = (self._decode_json_fields(dict(review_row), (("object_ids", []), ("semantic_event_ids", []), ("payload", {})))
                  if review_row is not None else None)
        tracked_object = None
        if object_row is not None:
            tracked_object = self._decode_json_fields(dict(object_row), (("payload", {}),))
            tracked_object.pop("best_frame_path", None)
        evidence = []
        for row in assets:
            item = self._decode_json_fields(dict(row), (("metadata", {}),))
            if item["kind"] == "clean_best_frame" and item["mime"] == "image/jpeg":
                item["content_url"] = "/api/evidence/" + quote(item["asset_id"], safe="")
            evidence.append(item)
        return {
            "event": event, "review": review, "object": tracked_object,
            "evidence": evidence, "user_feedback": user_feedback,
            "user_feedback_current": user_feedback_current,
            "user_feedback_write_supported": self._user_feedback_supported(),
        }

    # -- 配置开关辅助 ---------------------------------------------------------

    def _venue_arg(self, venue):
        if venue is None:
            path = getattr(self, "config_path", None)
            if not path or not os.path.isfile(str(path)):
                return {}
            try:
                with open(str(path), encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                return loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                return {}
        if isinstance(venue, dict):
            return venue
        try:
            with open(str(venue), encoding="utf-8-sig") as fh:
                loaded = json.load(fh)
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def _notify_ack_enabled(self, venue=None):
        venue = self._venue_arg(venue)
        l3_cfg = (venue or {}).get("l3") or {}
        conf = l3_cfg.get("confirmation") if isinstance(l3_cfg, dict) else {}
        explicit = conf.get("notify_ack_enabled") if isinstance(conf, dict) else None
        if isinstance(explicit, bool):
            return explicit
        return (venue or {}).get("policy_defaults") != "generic"

    def _cache_reuse_enabled(self, venue=None):
        venue = self._venue_arg(venue)
        l3_cfg = (venue or {}).get("l3") or {}
        conf = l3_cfg.get("confirmation") if isinstance(l3_cfg, dict) else {}
        explicit = conf.get("cache_reuse_enabled") if isinstance(conf, dict) else None
        if isinstance(explicit, bool):
            return explicit
        return (venue or {}).get("policy_defaults") != "generic"

    # -- 收敛事件库查询 -------------------------------------------------------

    def convergence_events(self, camera=None, state=None, limit=50):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return {"events": [], "source": "convergence", "available": False}
        store = EventStore(path)
        try:
            sql = (
                "SELECT e.event_id, e.camera_id, e.t_start, e.t_last,"
                " e.t_end, e.end_reason, e.state, e.observation_count,"
                " e.kinds_seen, e.object_refs,"
                " (SELECT text FROM notifications n WHERE n.event_id=e.event_id AND n.kind='initial_fact' LIMIT 1) AS initial_text,"
                " (SELECT COUNT(*) FROM description_versions d WHERE d.event_id=e.event_id) AS description_count,"
                " (SELECT a.outcome FROM understanding_attempts a WHERE a.event_id=e.event_id ORDER BY a.t_attempt DESC, a.attempt_id DESC LIMIT 1) AS understanding_outcome,"
                " (SELECT payload FROM description_versions d WHERE d.event_id=e.event_id ORDER BY d.version DESC LIMIT 1) AS latest_payload,"
                " (SELECT r.ref_id FROM recording_refs r WHERE r.event_id=e.event_id AND r.state='available' ORDER BY r.segment_start LIMIT 1) AS recording_ref_id,"
                " (SELECT l.evidence_id FROM event_evidence l WHERE l.event_id=e.event_id AND l.role='clip' ORDER BY l.created_at DESC LIMIT 1) AS clip_asset_id"
                " FROM events e WHERE 1=1"
            )
            params = []
            if camera:
                sql += " AND e.camera_id=?"
                params.append(camera)
            if state in ("open", "closed"):
                sql += " AND e.state=?"
                params.append(state)
            sql += " ORDER BY e.t_start DESC LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = [dict(row) for row in store.conn.execute(sql, params)]
        finally:
            store.close()
        for row in rows:
            payload = row.pop("latest_payload", None)
            structured = None
            if payload:
                try:
                    structured = (json.loads(payload) or {}).get("structured")
                except ValueError:
                    structured = None
            row["structured"] = structured
            row["kinds"] = json.loads(row.pop("kinds_seen") or "[]")
            row["objects"] = json.loads(row.pop("object_refs") or "[]")
            row["initial_notification"] = row.pop("initial_text")
            outcome = row.pop("understanding_outcome", None)
            if row["description_count"]:
                row["understanding"] = "described"
            elif outcome:
                row["understanding"] = "not_described:" + str(outcome)
            else:
                row["understanding"] = "not_requested"
        return {"events": rows, "source": "convergence", "available": True}

    def search_convergence_events(self, query, *, camera=None, limit=50,
                                  since=None, until=None, posture=None, people_min=None):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        payload = {"available": True, "query": query, "events": [], "matched": 0, "reason": None}
        if not path or not os.path.isfile(path):
            payload["available"] = False
            payload["reason"] = "convergence_unavailable"
            return payload
        terms = [term for term in str(query or "").split() if term]
        if not terms:
            payload["reason"] = "empty_query"
            return payload
        if len(terms) > 8:
            payload["reason"] = "too_many_terms"
            return payload
        store = EventStore(path)
        try:
            where = " AND ".join(["d.text LIKE ?"] * len(terms))
            params = ["%" + term + "%" for term in terms]
            sql = ("SELECT e.event_id, e.camera_id, e.t_start, e.t_last,"
                   " e.state, d.description_id, d.version, d.text,"
                   " d.model_ref, d.source, d.t_created, d.payload"
                   " FROM description_versions d JOIN events e ON e.event_id=d.event_id"
                   " WHERE " + where)
            if camera:
                sql += " AND e.camera_id=?"
                params.append(camera)
            if since is not None:
                sql += " AND e.t_start>=?"
                params.append(float(since))
            if until is not None:
                sql += " AND e.t_start<=?"
                params.append(float(until))
            sql += " ORDER BY e.t_start DESC, d.version DESC LIMIT ?"
            params.append(int(limit))
            rows = store.conn.execute(sql, params).fetchall()
        except Exception:  # noqa: BLE001
            payload["available"] = False
            payload["reason"] = "query_failed"
            store.close()
            return payload
        grouped = {}
        for row in rows:
            structured = None
            try:
                structured = (json.loads(row["payload"] or "{}") or {}).get("structured")
            except ValueError:
                structured = None
            if posture and (not structured or posture not in (structured.get("postures") or [])):
                continue
            if people_min is not None:
                count = (structured or {}).get("people_count")
                if count is None or count < int(people_min):
                    continue
            event_id = row["event_id"]
            entry = grouped.get(event_id)
            if entry is None:
                entry = {
                    "event_id": event_id, "camera": row["camera_id"],
                    "t_start": row["t_start"], "t_last": row["t_last"],
                    "state": row["state"], "structured": structured,
                    "descriptions": [],
                }
                grouped[event_id] = entry
            entry["descriptions"].append({
                "description_id": row["description_id"], "version": row["version"],
                "text": row["text"], "model_ref": row["model_ref"],
                "source": row["source"], "t_created": row["t_created"],
                "structured": structured,
            })
        for entry in grouped.values():
            try:
                frame = store.frame_evidence_for_event(entry["event_id"])
            except Exception:  # noqa: BLE001
                frame = None
            entry["frame_evidence_id"] = frame["evidence_id"] if frame else None
        payload["events"] = list(grouped.values())
        payload["matched"] = len(grouped)
        store.close()
        return payload

    def convergence_recording_file(self, ref_id):
        from .event_store import EventStore
        from .recording_refs import resolve_segment_file
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None, "unavailable"
        store = EventStore(path)
        try:
            row = store.get_recording_ref(ref_id)
            if row is None:
                return None, "not_found"
            full, reason = resolve_segment_file(row["segment_path"])
            if full is None and reason == "missing" and row["state"] != "missing":
                store.conn.execute(
                    "UPDATE recording_refs SET state='missing' WHERE ref_id=?", (ref_id,))
                store.conn.commit()
            return full, reason
        finally:
            store.close()

    def convergence_event_detail(self, event_id):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        store = EventStore(path)
        try:
            event = store.get_event(event_id)
            if event is None:
                return None
            detail = dict(event)
            detail["kinds"] = json.loads(detail.pop("kinds_seen") or "[]")
            detail["objects"] = json.loads(detail.pop("object_refs") or "[]")
            detail["observations"] = [dict(row) for row in store.conn.execute(
                "SELECT o.*, eo.role FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=? ORDER BY o.observed_at, o.sub", (event_id,))]
            detail["notifications"] = [dict(row) for row in store.notifications_of(event_id)]
            detail["descriptions"] = [dict(row) for row in store.description_versions(event_id)]
            lag = None
            for row in detail["descriptions"]:
                if row.get("t_created") is not None:
                    cand = float(row["t_created"]) - float(detail["t_start"])
                    lag = cand if lag is None else min(lag, cand)
            detail["description_lag_s"] = round(lag, 2) if lag is not None else None
            try:
                crops = []
                for row in store.evidence_of(event_id, role="crop")[:20]:
                    item = {k: row[k] for k in (
                        "evidence_id", "camera_id", "path", "sha256",
                        "size_bytes", "state", "created_at")}
                    try:
                        item["meta"] = json.loads(row["meta"]) if row["meta"] else None
                    except ValueError:
                        item["meta"] = None
                    meta = item["meta"] if isinstance(item["meta"], dict) else {}
                    item["is_enhanced"] = bool(
                        "-enhanced2x" in (item.get("path") or "")
                        or "-enhanced2x" in str(meta.get("crop_id") or "")
                        or meta.get("derived_from"))
                    crops.append(item)
                detail["crop_evidence"] = crops
            except Exception:  # noqa: BLE001
                detail["crop_evidence"] = []
            try:
                detail["recordings"] = [_recording_ref_view(r) for r in store.recording_refs_of(event_id)]
            except Exception:  # noqa: BLE001
                detail["recordings"] = []
            try:
                detail["clip_evidence"] = [
                    {k: row[k] for k in (
                        "evidence_id", "camera_id", "path", "sha256",
                        "size_bytes", "state", "t_start", "t_end")}
                    for row in store.evidence_of(event_id, role="clip")[:5]]
            except Exception:  # noqa: BLE001
                detail["clip_evidence"] = []
            detail["understanding"] = store.understanding_state(event_id)
            detail["understanding_attempts"] = [dict(r) for r in store.understanding_attempts_of(event_id)]
            detail["rule_decisions"] = [dict(r) for r in store.rule_decisions_of(event_id)]
            try:
                from . import convergence_feedback as feedback
                detail["user_feedback"] = feedback.feedback_rows(store.conn, event_id)
                detail["user_feedback_current"] = feedback.feedback_current(store.conn, event_id)
                detail["user_feedback_write_supported"] = True
                detail["learning"] = feedback.learning_state(store.conn, event_id)
            except Exception:  # noqa: BLE001
                detail["user_feedback"] = None
                detail["user_feedback_write_supported"] = False
                detail["learning"] = None
            return detail
        finally:
            store.close()

    def convergence_record_feedback(self, event_id, *, display_name=None,
                                    misreport=None, request_id=None):
        from .event_store import EventStore
        from . import convergence_feedback as feedback
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        store = EventStore(path)
        try:
            if store.get_event(event_id) is None:
                return None
            return feedback.record_feedback(
                store.conn, event_id, display_name=display_name,
                misreport=misreport, request_id=request_id)
        except Exception:  # noqa: BLE001
            return {"status": "feedback_unavailable"}
        finally:
            store.close()

    def convergence_confirm_description(self, event_id, description_id, *, cache=None):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return {"ok": False, "reason": "convergence_unavailable"}
        if cache is None:
            return {"ok": False, "reason": "cache_unavailable"}
        store = EventStore(path)
        try:
            event = store.get_event(event_id)
            if event is None:
                return {"ok": False, "reason": "event_not_found"}
            rows = [dict(row) for row in store.description_versions(event_id)]
            target = [row for row in rows if row["description_id"] == description_id]
            if not target:
                return {"ok": False, "reason": "description_not_found"}
            text = target[0].get("text")
            payload = target[0].get("payload")
            object_facts = ()
            model_full_text = ""
            model_full_text_truncated = False
            material = None
            if isinstance(payload, str):
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    parsed = {}
                object_facts = tuple(parsed.get("object_facts") or ())
                material = parsed.get("l3_material_fingerprint")
                full = parsed.get("model_full_text")
                if isinstance(full, str) and full.strip():
                    model_full_text = full
                    model_full_text_truncated = bool(parsed.get("model_full_text_truncated"))
            frame_row = store.frame_evidence_for_event(event_id)
            if frame_row is None:
                frame_row = store.conn.execute(
                    "SELECT path FROM evidence WHERE kind='frame' AND camera_id=? AND state='available'"
                    " ORDER BY created_at DESC LIMIT 1", (event["camera_id"],)).fetchone()
            if frame_row is None:
                return {"ok": False, "reason": "baseline_frame_missing"}
            frame_path = os.path.join(os.path.dirname(os.path.abspath(path)), frame_row["path"])
            try:
                frame = image_io.imread(frame_path)
            except Exception:  # noqa: BLE001
                frame = None
            if frame is None:
                return {"ok": False, "reason": "baseline_frame_unreadable"}
            from .p4_habituation import (layer_pattern_key, motion_grid_signature,
                                         pattern_key, scene_baseline_hash)
            key = pattern_key(
                camera_id=event["camera_id"],
                baseline_hash=scene_baseline_hash(frame),
                grid_signature=motion_grid_signature([]),
                classes=tuple(str(item).split("×")[0] for item in object_facts if isinstance(item, str)),
                model_ref=target[0].get("model_ref") or "unknown")
            if key is None:
                return {"ok": False, "reason": "key_incomplete"}
            if material:
                key = layer_pattern_key(key, material)
            from .experience import build_entry
            entry = build_entry(text=text, structured=None,
                                object_facts=object_facts,
                                model_ref=target[0].get("model_ref"))
            entry["source_event_id"] = event["event_id"]
            entry["camera_id"] = event["camera_id"]
            if model_full_text:
                entry["model_full_text"] = model_full_text
                entry["model_full_text_truncated"] = model_full_text_truncated
            stored = cache.put(key, text, confirmed=True, extra=entry)
            return {"ok": bool(stored), "key": key, "reason": None if stored else "not_stored"}
        finally:
            store.close()

    def convergence_notification_action(self, notification_id, action):
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return "unavailable"
        store = EventStore(path)
        try:
            if action == "ack":
                return "ok" if store.acknowledge_notification(notification_id) else "unknown"
            if action == "confirm":
                return "ok" if store.confirm_notification(notification_id) else "unknown"
            return "invalid_action"
        finally:
            store.close()

    # -- 事件事实与通知分页 ---------------------------------------------------

    def list_event_facts_v2(self, camera=None, state=None, limit=50):
        bridged = self._convergence_event_rows(camera=camera, state=state, limit=limit)
        if bridged is not None:
            return {"events": bridged, "source": "convergence"}
        from .db import list_event_facts, mark_notification_available
        conn = self._conn()
        try:
            try:
                rows = list_event_facts(conn, camera=camera, state=state, limit=limit)
            except sqlite3.Error:
                return {"events": []}
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                if (row.get("initial_notification_state") == "generated"
                        and row.get("initial_notification_id")):
                    if ack_enabled and mark_notification_available(
                            conn, row["initial_notification_id"], at=time.time()):
                        row["initial_notification_state"] = "available"
        finally:
            conn.close()
        for row in rows:
            row["best_frame"] = (
                {"asset_id": row["best_frame_asset_id"],
                 "content_url": "/api/evidence/" + quote(row["best_frame_asset_id"])}
                if row.get("best_frame_asset_id") else None)
            row.pop("best_frame_asset_id", None)
            row.pop("initial_notification_id", None)
        return {"events": rows}

    def _convergence_event_detail(self, event_id):
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path) or not event_id:
            return None
        try:
            detail = self.convergence_event_detail(event_id)
        except Exception:  # noqa: BLE001
            return None
        if detail is None:
            return None
        if "camera" not in detail and detail.get("camera_id"):
            detail["camera"] = detail["camera_id"]
        detail.setdefault("source", "convergence")
        return detail

    def _convergence_event_rows(self, *, camera=None, state=None, limit=50):
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        try:
            from .event_store import EventStore
            store = EventStore(path)
        except Exception:  # noqa: BLE001
            return None
        try:
            clauses, params = [], []
            if camera:
                clauses.append("camera_id=?")
                params.append(camera)
            if state:
                clauses.append("state=?")
                params.append(state)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = store.conn.execute(
                "SELECT event_id, camera_id, t_start, t_last, t_end, end_reason,"
                " state, kinds_seen, object_refs FROM events" + where
                + " ORDER BY t_start DESC LIMIT ?",
                (*params, int(limit))).fetchall()
        except Exception:  # noqa: BLE001
            store.close()
            return None

        def learning_of(event_id):
            try:
                from . import convergence_feedback as feedback
                st = feedback.learning_state(store.conn, event_id)
                cur = feedback.feedback_current(store.conn, event_id)
            except Exception:  # noqa: BLE001
                return None
            if st is None and not any(cur.values()):
                return None
            return {**(st or {}), "user_name": cur["display_name"],
                    "user_misreport": cur["misreport"]}

        mapped = []
        for row in rows:
            eid = row["event_id"]
            try:
                understanding = store.understanding_state(eid)
            except Exception:  # noqa: BLE001
                understanding = None
            try:
                desc_count = len(store.description_versions(eid))
            except Exception:  # noqa: BLE001
                desc_count = 0
            mapped.append({
                "event_id": eid, "camera": row["camera_id"],
                "t_start": row["t_start"], "t_last": row["t_last"],
                "t_end": row["t_end"], "end_reason": row["end_reason"],
                "state": row["state"],
                "kinds": json.loads(row["kinds_seen"] or "[]"),
                "objects": json.loads(row["object_refs"] or "[]"),
                "description_count": desc_count,
                "understanding": understanding,
                "learning": learning_of(eid),
                "source": "convergence",
            })
        store.close()
        return mapped

    def event_fact_detail(self, event_id):
        bridged = self._convergence_event_detail(event_id)
        if bridged is not None:
            return bridged
        from .db import get_event_fact
        conn = self._conn()
        try:
            try:
                detail = get_event_fact(conn, event_id)
            except sqlite3.Error:
                detail = None
            if detail is not None:
                detail["user_feedback"] = self._user_feedback_rows(conn, event_id, owner_kind="fact")
                detail["user_feedback_current"] = self._user_feedback_current(conn, event_id, owner_kind="fact")
                detail["user_feedback_write_supported"] = self._user_feedback_supported("fact")
        finally:
            conn.close()
        if detail is None:
            return None
        timestamp_kind = None
        try:
            payload = json.loads(detail.get("payload") or "{}")
            if isinstance(payload, dict):
                timestamp_kind = payload.get("timestamp_kind")
        except (TypeError, ValueError):
            timestamp_kind = None
        detail.pop("payload", None)
        for key in ("bbox_first", "bbox_last"):
            try:
                detail[key] = json.loads(detail[key]) if detail.get(key) else None
            except (TypeError, ValueError):
                detail[key] = None
        asset_id = detail.pop("best_frame_asset_id", None)
        detail["best_frame"] = (
            {"asset_id": asset_id, "content_url": "/api/evidence/" + quote(asset_id)}
            if asset_id else None)
        detail["recording"] = None
        for item in detail["descriptions"]:
            try:
                item["evidence_refs"] = json.loads(item.get("evidence_refs") or "[]")
            except (TypeError, ValueError):
                item["evidence_refs"] = []
            try:
                payload_d = json.loads(item.get("payload") or "{}")
            except (TypeError, ValueError):
                payload_d = {}
            if not isinstance(payload_d, dict):
                payload_d = {}
            item["observed"] = payload_d.get("observed")
            item["inference"] = payload_d.get("inference")
            item["evidence_digest"] = payload_d.get("evidence_digest")
            item["model_id"] = payload_d.get("model_id")
            item.pop("payload", None)
        trusted = timestamp_kind == "source_capture"
        for item in detail["notifications"]:
            created_delay = display_delay = None
            if trusted and item.get("t_event") is not None and item.get("created_at") is not None:
                d = float(item["created_at"]) - float(item["t_event"])
                if d >= 0:
                    created_delay = round(d, 3)
            if item.get("acknowledged_at") is not None and item.get("created_at") is not None:
                d = float(item["acknowledged_at"]) - float(item["created_at"])
                if d >= 0:
                    display_delay = round(d, 3)
            item["created_delay_s"] = created_delay
            item["display_delay_s"] = display_delay
            item["end_to_end_latency_s"] = None
            item["user_confirmed"] = item.get("user_confirmed_at") is not None
        has_v2 = any(d["source"] == "vlm" for d in detail["descriptions"])
        detail["semantic"] = (
            {"state": "published", "code": None, "attempts": None}
            if has_v2 else {"state": "none", "reason": None})
        if not has_v2:
            detail["semantic_note"] = "暂未生成进一步理解"
        return detail

    def list_initial_notifications_v2(self, limit=20, cursor=None, kind="initial_fact"):
        bridged = self._convergence_notifications(limit=limit, cursor=cursor, kind=kind)
        if bridged is not None:
            return bridged
        from .db import list_initial_notifications, mark_notification_available
        decoded = _decode_notify_cursor(cursor) if cursor else None
        conn = self._conn()
        try:
            try:
                rows = list_initial_notifications(conn, limit=limit, cursor=decoded, kind=kind)
            except sqlite3.Error:
                return {"notifications": [], "next_cursor": None}
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                row["user_confirmed"] = row.get("user_confirmed_at") is not None
                if ack_enabled and row.get("state") == "generated":
                    if mark_notification_available(conn, row["notification_id"], at=time.time()):
                        row["state"] = "available"
        finally:
            conn.close()
        next_cursor = _encode_notify_cursor(rows[-1]) if len(rows) == limit and rows else None
        return {"notifications": rows, "next_cursor": next_cursor}

    def _convergence_notifications(self, *, limit=20, cursor=None, kind="initial_fact"):
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        decoded = _decode_notify_cursor(cursor) if cursor else None
        try:
            from .event_store import EventStore
            store = EventStore(path)
        except Exception:  # noqa: BLE001
            return None
        try:
            sql = ("SELECT notification_id, event_id, kind, channel, t_event,"
                   " created_at, acknowledged_at, user_confirmed_at, state,"
                   " text FROM notifications WHERE kind=?")
            params = [kind]
            if decoded is not None:
                sql += " AND (created_at < ? OR (created_at = ? AND notification_id < ?))"
                params.extend([decoded[0], decoded[0], decoded[1]])
            sql += " ORDER BY created_at DESC, notification_id DESC LIMIT ?"
            params.append(int(limit))
            rows = [dict(row) for row in store.conn.execute(sql, params)]
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                row["user_confirmed"] = row.get("user_confirmed_at") is not None
                if ack_enabled and row.get("state") == "generated":
                    store.conn.execute(
                        "UPDATE notifications SET state='available'"
                        " WHERE notification_id=? AND state='generated'",
                        (row["notification_id"],))
                    row["state"] = "available"
            store.conn.commit()
        except Exception:  # noqa: BLE001
            store.close()
            return None
        store.close()
        next_cursor = _encode_notify_cursor(rows[-1]) if len(rows) == int(limit) and rows else None
        return {"notifications": rows, "next_cursor": next_cursor, "source": "convergence"}

    def acknowledge_notification(self, notification_id):
        from .db import acknowledge_notification
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT notification_id FROM event_notifications WHERE notification_id=?",
                (notification_id,)).fetchone()
            if row is not None:
                return acknowledge_notification(conn, notification_id, at=time.time())
        finally:
            conn.close()
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(str(path)):
            return None
        try:
            from .event_store import EventStore
            store = EventStore(str(path))
        except Exception:  # noqa: BLE001
            return None
        try:
            found = store.conn.execute(
                "SELECT notification_id FROM notifications WHERE notification_id=?",
                (notification_id,)).fetchone()
            if found is None:
                return None
            return store.acknowledge_notification(notification_id)
        except Exception:  # noqa: BLE001
            return None
        finally:
            store.close()
