"""win11_convergence.py —— Win11 收敛主链运行时与统一重导出入口。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import sys
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from .convergence_cli import (
    _parse_start_time,
    analyze_cameras,
    analyze_configured,
    analyze_file,
    analyze_run_identity,
    main,
    resolve_media_anchor,
    run_from_config,
)
from .convergence_factory import (
    DEFAULT_EVENT_RETENTION_DAYS,
    L2_SUPPORTED_BACKENDS,
    LEGACY_GUARD_NOTICE,
    POLICY_DEFAULTS_KEY,
    L2ConfigError,
    _auto_establish_baselines,
    _build_crop_hook,
    _build_enhancement,
    _build_l2_runner,
    _build_legacy_l2_runner,
    _build_local_backend,
    _build_policy_config,
    _build_recorders,
    _build_recording_hook,
    _build_relsgg_runner,
    _cache_reuse_switch,
    _crop_budget,
    _enhancement_should_assemble,
    _event_retention,
    _gate_problems_for_venue,
    _l2_assembly_decision,
    _l2_local_snapshot_exists,
    _L3_PERF_KEYS,
    _l3_perf_kwargs,
    _local_environment_provider,
    _merge_saved_zones,
    _observations_time_kind,
    _recording_params,
    _recording_root,
    _warn_if_low_accuracy_detector,
    build_runtime,
)
from .event_projector import EventProjector
from .event_store import EventStore
from .vus_adapter import VusContractError, VusObservationAdapter


class ConvergenceStartupError(RuntimeError):
    """VUS 合同不符、新库不可用或配置不合法：拒绝启动，不静默降级。"""


def default_event_db(db_path):
    """新事件库与旧库同目录但不同文件，绝不共用同一 SQLite 文件。"""
    root = os.path.dirname(os.path.abspath(db_path))
    return os.path.join(root, "events-v3.db")


def _build_source(camera, stop_event):
    from .source import CameraSource
    return CameraSource(
        camera["id"], camera.get("detect_source") or camera["source"],
        source_kind=camera.get("source_kind", "rtsp"),
        stop_event=stop_event)


def _endpoint_ref_of(provider):
    """从 provider 取端点身份（仅云端有，不含查询串与凭据）。"""
    base = getattr(provider, "base", None)
    if not isinstance(base, str) or not base.strip():
        return None
    try:
        parts = urlsplit(base.strip())
    except Exception:  # noqa: BLE001
        return None
    if not parts.scheme or not parts.hostname:
        return None
    path = (parts.path or "").rstrip("/")
    return "%s://%s%s" % (parts.scheme, parts.hostname, path)


def _parse_payload_dict(raw):
    """把 dict 或 JSON 字符串统一解析成 dict，坏数据返回 None。"""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw or "{}")
            return parsed if isinstance(parsed, dict) else None
        except (TypeError, ValueError):
            return None
    return None


def _quality_at(observations, camera_id, run_id, stamp):
    """取某采样时刻观察载荷里的成像条件，缺失返回 None。"""
    if stamp is None:
        return None
    keys = ("luma", "brightness", "quality", "low_light", "ir_mode", "night")
    try:
        target_ms = int(round(float(stamp) * 1000.0))
    except (TypeError, ValueError):
        return None
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        if camera_id is not None and observation.get("camera_id") not in (
                None, camera_id):
            continue
        if run_id is not None and observation.get("run_id") not in (
                None, run_id):
            continue
        try:
            if int(round(float(observation.get("observed_at")) * 1000.0)) != target_ms:
                continue
        except (TypeError, ValueError):
            continue
        payload = _parse_payload_dict(observation.get("payload"))
        if payload is None:
            continue
        found = {key: payload[key] for key in keys if key in payload}
        if found:
            return found
    return None


class ConvergenceRuntime:
    """单进程 Win11 收敛运行时：每相机一个采集线程，唯一投影器写事件。"""

    FRAME_SEQ_BOOK_LIMIT = 4096
    ERROR_HISTORY_LIMIT = 256

    def __init__(self, cameras, *, event_db, stop_event=None, merge_gap_s=10.0,
                 quiesce_s=30.0, adapter_factory=None, clock=time.time,
                 detection_factory=None, understanding_provider=None,
                 understanding_model_ref=None, notify_cfg=None,
                 onset_frame_limit=3, narrative_enabled=False,
                 structured_prompt=False, policy=None, enhancement=None,
                 recording_hook=None, habituation=None, bus=None,
                 recorders=None, maintenance_interval_s=60.0,
                 media_runs=None, event_retention=None,
                 incremental_cfg=None, retention_cfg=None,
                 merge_mode="auto"):
        if not cameras:
            raise ConvergenceStartupError("没有可启动的相机")
        self.cameras = list(cameras)
        _periodic_cfg = {}
        for _cam in self.cameras:
            try:
                _v = float(_cam.get("periodic_observe_s") or 0)
            except (TypeError, ValueError):
                _v = 0.0
            if _v > 0:
                _periodic_cfg[str(_cam.get("id"))] = _v

        self._media_runs = dict(media_runs or {})
        self.media_done = threading.Event()
        self._media_pending = set(self._media_runs)
        self.media_results = {}
        self.stop_event = stop_event or threading.Event()

        cfg_incremental = dict(incremental_cfg or {})
        self.incremental_enabled = bool(cfg_incremental.get("enabled", False))
        self.incremental_min_interval_s = float(
            cfg_incremental.get("min_interval_s") or 0.0)
        self.incremental_max_wait_s = float(
            cfg_incremental.get("max_wait_s") or 0.0)
        self.incremental_turn_motion = float(
            cfg_incremental.get("turn_motion") or 0.0)
        self._incremental_state = {}
        self._change_grids = {}
        self._anchor_event_ids = {}

        self._retention_stats = None
        self.material_retention = None
        _retention_cfg = dict(retention_cfg or {})
        self._retention_degraded = None
        if _retention_cfg and not (
                _retention_cfg.get("max_bytes") or _retention_cfg.get("max_files")):
            self._retention_degraded = "no_limit_configured"
        if _retention_cfg and (
                _retention_cfg.get("max_bytes") or _retention_cfg.get("max_files")):
            try:
                from .material_retention import MaterialRetention
                self.material_retention = MaterialRetention(
                    os.path.dirname(os.path.abspath(event_db)),
                    max_bytes=_retention_cfg.get("max_bytes"),
                    max_files=_retention_cfg.get("max_files"),
                    high_watermark=float(_retention_cfg.get("high_watermark") or 0.9))
            except Exception:  # noqa: BLE001
                self.material_retention = None

        self.store = EventStore(event_db)
        own_cameras = [camera["id"] for camera in self.cameras]
        self.recovered_open_events = (
            self.store.close_all_open(
                "crash_recovery",
                camera_ids=self._recoverable_cameras(own_cameras))
            if self._has_open_events() else 0)
        self.store.interrupt_stale_runs(own_cameras)
        self.projector = EventProjector(
            self.store, merge_gap_s=merge_gap_s, quiesce_s=quiesce_s)
        self._adapter_factory = adapter_factory or self._default_adapter
        self._clock = clock
        self._threads = []
        self._aux_threads = []
        self.aux_stop_timeout_s = 30.0
        self._errors = []
        self._error_count_total = 0
        self._error_history_dropped = 0
        self._lock = threading.Lock()
        self._project_lock = threading.RLock()
        self._quiet_pending = {}
        self._learning_counters = {
            "quiet": 0, "unquiet": 0, "labelled": 0, "object_pushed": 0}
        self.feedback_ttl_s = 14 * 24 * 3600
        self.push_policy = str((notify_cfg or {}).get("push") or "auto")
        self._camera_detects = {}
        self._awaiting_object = set()
        self.bus = None
        self._closed = False
        self._last_tick = 0.0
        self.DETECTION_QUEUE_SIZE = 2
        self._detection_queues = {}
        self._detection_dropped = 0
        self._detection_drops = {}
        self._gated_skips = {}
        self._last_detect_at = {}
        self._gated_detections = 0
        self._periodic_observe_s = dict(_periodic_cfg)
        self._frame_seq = {}
        self._read_seq = {}
        self._periodic_observe_count = {}
        self._legacy_time_fallbacks = {}
        self._source_frame_records_total = 0

        from .frame_ring import RingBook
        self.frames = RingBook(capacity=6)
        self._peak = {}
        self._peak_lock = threading.Lock()
        self._last_boxed = {}
        self._last_boxed_lock = threading.Lock()
        self._detection_factory = detection_factory
        self._detector_states = {}
        # 每路最新帧的本机接收时间：给工作台判断“断流仍停在最后一帧”。
        self._frame_received_at = {}
        self._attention_cache = {}
        self._attention_last = {"level": "unknown", "priority": 0}
        self._unassociated = 0

        from .understanding_worker import UnderstandingWorker
        self.understanding = UnderstandingWorker(
            self.store.path, understanding_provider,
            model_ref=understanding_model_ref, stop_event=self.stop_event,
            onset_frame_limit=onset_frame_limit,
            narrative_enabled=narrative_enabled,
            structured_prompt=structured_prompt, policy=policy)
        mode = str(merge_mode or "auto").strip().lower()
        if mode not in ("auto", "rule", "off"):
            mode = "auto"
        self.understanding.merge_mode = mode
        self.understanding.continuity_enabled = (mode != "off")
        self.understanding.store = self.store
        if self._retention_degraded:
            self.understanding.retention_degraded = self._retention_degraded
            self.understanding.retention_degraded_gap = self._retention_degraded
        self.understanding.endpoint_ref = _endpoint_ref_of(understanding_provider)
        self.understanding.enhancement = enhancement
        self.understanding.block_when_full = bool(self._media_runs)
        self.understanding.attention_quiet = (
            lambda camera_id: camera_id is not None
            and self._effective_push_policy(camera_id) == "rules")

        self.recording_hook = recording_hook
        self.recorders = list(recorders or [])
        self._recorders_by_camera = {
            getattr(r, "camera_id", None): r for r in self.recorders
        }
        recorded = {getattr(r, "camera_id", None) for r in self.recorders}
        self.event_retention = {
            cid: float(days) for cid, days in (event_retention or {}).items()
            if days and float(days) > 0 and cid not in recorded}
        self._effective_retention = {
            cid: float(days) for cid, days in (event_retention or {}).items()}
        self._effective_retention.update({
            r.camera_id: float(r.retention_days) for r in self.recorders})
        self.maintenance_interval_s = float(maintenance_interval_s)

        from .platform import collect_path_length_warnings
        data_dir = os.path.dirname(os.path.abspath(str(self.store.path)))
        rec_roots = [
            os.path.dirname(os.path.abspath(str(r.storage_root)))
            for r in self.recorders if getattr(r, "storage_root", None)
        ]
        self.path_warnings = collect_path_length_warnings(
            data_dir=data_dir,
            recording_root=rec_roots[0] if rec_roots else None)
        for warning in self.path_warnings:
            print("[convergence] 路径长度提示：" + warning)
        self._maintenance = {
            "runs": 0, "segments_removed": 0,
            "events_removed": 0, "files_removed": 0,
            "last_error": None, "path_warnings": list(self.path_warnings),
        }
        self._maintenance_serial = threading.RLock()
        self._cleanup_clock = (self._clock(), time.monotonic())
        self._cleanup_approved = None
        self._cleanup_pending = None
        from .storage_safety import StorageUsageCache
        self._storage_usage = StorageUsageCache(data_dir)
        self.habituation = habituation
        if habituation is not None:
            self.understanding.habituation = habituation
        self.bus = bus
        if bus is not None:
            self.understanding.bus = bus
        self.notifier = None
        if notify_cfg:
            from .convergence_notify import ConvergenceNotifier
            self.notifier = ConvergenceNotifier(
                self.store.path, notify_cfg, stop_event=self.stop_event)

    @contextmanager
    def _store_write(self):
        with self._project_lock:
            conn = self.store.conn
            owns_boundary = not conn.in_transaction
            try:
                yield
            finally:
                # 独立写入若在 commit 前失败，不能把隐式事务留给下一个相机。
                if owns_boundary and conn.in_transaction:
                    conn.rollback()

    def _append_error_locked(self, camera_id, stage, exc):
        if len(self._errors) >= self.ERROR_HISTORY_LIMIT:
            del self._errors[0]
            self._error_history_dropped += 1
        self._errors.append({
            "camera": camera_id,
            "stage": stage,
            "error": exc if isinstance(exc, str) else type(exc).__name__,
        })
        self._error_count_total += 1

    def _record_error(self, camera_id, stage, exc):
        with self._lock:
            self._append_error_locked(camera_id, stage, exc)

    def _recoverable_cameras(self, own_cameras):
        busy = {row[0] for row in self.store.conn.execute(
            "SELECT DISTINCT camera_id FROM runs WHERE state='running'"
            " AND mode IN ('watch', 'analyze')")}
        open_cameras = {row[0] for row in self.store.conn.execute(
            "SELECT DISTINCT camera_id FROM events WHERE state='open'")}
        return set(own_cameras) | (open_cameras - busy)

    def _has_open_events(self):
        row = self.store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE state='open'").fetchone()
        return bool(row[0])

    def _default_adapter(self, camera):
        media = self._media_runs.get(camera["id"])
        if media is not None:
            from .source import MediaFileSource
            source = MediaFileSource(media["path"])
            if not source.open():
                source.close()
                raise ConvergenceStartupError(
                    "文件 %s 打开失败" % (os.path.basename(media["path"]),))
            return VusObservationAdapter(
                camera_id=camera["id"], run_id=media["run_id"],
                source=source, clock=self._clock,
                pipeline_config=camera.get("vus"),
                media_anchor=media["anchor"],
                media_time_kind=media["time_kind"])
        source = _build_source(camera, self.stop_event)
        if not source.open():
            close = getattr(source, "close", None)
            if callable(close):
                close()
            raise ConvergenceStartupError(
                "相机 %s 视频源打开失败（未进入值守）" % (camera["id"],))
        return VusObservationAdapter(
            camera_id=camera["id"],
            run_id="run:%s:%d" % (camera["id"], int(self._clock() * 1000)),
            source=source, clock=self._clock,
            pipeline_config=camera.get("vus"))

    def start(self):
        adapters = []
        for camera in self.cameras:
            try:
                adapters.append((camera, self._adapter_factory(camera)))
            except VusContractError as exc:
                self.store.close()
                raise ConvergenceStartupError(
                    "VUS 观察源合同不符，拒绝启动收敛主链：%s" % (exc,)) from exc
        for recorder in self.recorders:
            try:
                recorder.start()
            except Exception as exc:  # noqa: BLE001
                # 带上异常原文：只打类型名（RuntimeError）对现场毫无帮助，
                # 用户与维护者都看不出到底是缺 ffmpeg、磁盘满，还是设备被占用。
                detail = str(exc).strip() or type(exc).__name__
                print("[convergence] 分段录像未启动（%s）：%s"
                      % (getattr(recorder, "camera_id", "?"), detail))
        self.understanding.start()
        storage_thread = threading.Thread(
            target=self._storage_usage.run, args=(self.stop_event,),
            name="storage-usage", daemon=True)
        storage_thread.start()
        self._threads.append(storage_thread)
        if self.notifier is not None:
            self.notifier.start()
        if self.recorders or self.event_retention:
            maint_thread = threading.Thread(
                target=self._maintenance_loop,
                name="convergence-maintenance", daemon=True)
            maint_thread.start()
            self._threads.append(maint_thread)
        for camera, adapter in adapters:
            detection = (self._detection_factory(camera)
                         if self._detection_factory is not None else None)
            self._camera_detects[camera["id"]] = (
                detection is not None
                and getattr(detection, "detector", None) is not None)
            plan = getattr(detection, "detector_plan", None)
            if plan is not None:
                self._detector_states[camera["id"]] = plan.as_dict()
            elif detection is None or getattr(detection, "detector", None) is None:
                self._detector_states[camera["id"]] = {
                    "ok": False, "capability": "monitor_only",
                    "issue": None, "detail": "未启用检测器"}
            thread = threading.Thread(
                target=self._run_camera, args=(camera, adapter, detection),
                name="convergence-%s" % (camera["id"],), daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def _tick_if_due(self, camera_id):
        now = self._clock()
        if now - self._last_tick < 1.0:
            return
        self._last_tick = now
        try:
            for live_id in self._live_camera_ids():
                with self._store_write():
                    decisions = self.projector.tick(now, camera_id=live_id)
                for decision in decisions or ():
                    if decision.action == "closed":
                        self._submit_understanding_on_close(
                            live_id, decision.event_id, now)
                self._presence_tick(live_id, now)
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "tick", exc)

    def _live_camera_ids(self):
        return [camera["id"] for camera in self.cameras
                if camera["id"] not in self._media_runs]

    def _media_tick(self, camera_id, media_now):
        self._drain_detection(camera_id)
        with self._project_lock:
            decisions = self.projector.tick(media_now, camera_id=camera_id)
        for decision in decisions or ():
            if decision.action == "closed":
                self._submit_understanding_on_close(
                    camera_id, decision.event_id, media_now)
        self._presence_tick(camera_id, media_now)

    def _run_camera(self, camera, adapter, detection=None):
        camera_id = camera["id"]
        media = self._media_runs.get(camera_id)
        frames = 0
        last_media_tick = None
        last_media_ts = None
        completed = False
        try:
            while not self.stop_event.is_set():
                if media is None:
                    self._tick_if_due(camera_id)
                try:
                    if hasattr(adapter, "read_frame"):
                        ok, frame, observations, mapped_ts = adapter.read_frame()
                    else:
                        ok, observations = adapter.read()
                        frame, mapped_ts = None, None
                except Exception as exc:  # noqa: BLE001
                    self._record_error(camera_id, "observe", exc)
                    self.stop_event.wait(0.5)
                    continue
                if not ok:
                    if media is not None and getattr(adapter, "exhausted", False):
                        completed = True
                        break
                    self.stop_event.wait(0.5)
                    continue

                previous_frame = None
                if mapped_ts is not None:
                    prior = self.frames.ring(camera_id).before(mapped_ts)
                    if prior is not None and prior[1] is not None:
                        previous_frame = prior[1]
                capture_seq = getattr(adapter, "last_frame_seq", None)
                if capture_seq is None:
                    with self._lock:
                        key = (str(camera_id), str(getattr(adapter, "run_id", None)))
                        capture_seq = self._read_seq.get(key, 0)
                        self._read_seq[key] = capture_seq + 1
                if frame is not None and mapped_ts is not None:
                    self._remember_frame_seq(
                        camera_id, getattr(adapter, "run_id", None),
                        mapped_ts, capture_seq)
                    self.frames.ring(camera_id).push(
                        frame, mapped_ts, frame_seq=capture_seq)
                    self._frame_received_at[camera_id] = time.time()
                    rec = self._recorders_by_camera.get(camera_id)
                    if rec is not None and hasattr(rec, "push_frame"):
                        try:
                            rec.push_frame(frame, observed_at=mapped_ts)
                        except Exception:  # noqa: BLE001
                            pass
                if observations:
                    decisions = self._project_batch(
                        observations, frame, previous_frame=previous_frame,
                        capture_seq=capture_seq)
                    opened_now = bool(decisions and any(
                        getattr(d, "action", None) == "opened" for d in decisions))
                    if not opened_now:
                        self._track_peak(camera_id, frame, mapped_ts,
                                         observations, capture_seq=capture_seq)
                if detection is not None and frame is not None:
                    if self._should_detect(observations, mapped_ts, camera_id):
                        self._submit_detection(
                            camera_id, adapter, detection, frame, mapped_ts,
                            observations or [None],
                            block=media is not None, capture_seq=capture_seq)
                if media is not None:
                    frames += 1
                    if mapped_ts is not None:
                        last_media_ts = mapped_ts
                    if mapped_ts is not None and (
                            last_media_tick is None
                            or mapped_ts - last_media_tick >= 1.0):
                        last_media_tick = mapped_ts
                        self._media_tick(camera_id, mapped_ts)
                        self._media_progress(media, mapped_ts, frames)
                    continue
                if not observations:
                    self.stop_event.wait(0.01)
        finally:
            if media is not None:
                try:
                    self._finish_media(
                        camera_id, media, frames, last_media_ts, completed)
                except Exception as exc:  # noqa: BLE001
                    self._record_error(camera_id, "analyze-finish", exc)
                    self._mark_media_done(camera_id, {"state": "error"})
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    def _media_progress(self, media, media_now, frames):
        try:
            with self._project_lock:
                self.store.update_run_progress(
                    media["run_id"],
                    watermark_offset_s=max(0.0, media_now - media["anchor"]),
                    frames=frames)
        except Exception as exc:  # noqa: BLE001
            self._record_error(None, "run-progress", exc)

    def _finish_media(self, camera_id, media, frames, last_media_now, completed):
        self._drain_detection(camera_id)
        with self._project_lock:
            decisions = self.projector.end_run(camera_id, media["run_id"])
        close_at = last_media_now if last_media_now is not None else media["anchor"]
        for decision in decisions or ():
            if decision.action == "closed":
                self._submit_understanding_on_close(
                    camera_id, decision.event_id, close_at, stream_end=True)
        idle = self.understanding.wait_idle() if completed else False
        state = "completed" if completed and idle else "interrupted"
        with self._project_lock:
            if last_media_now is not None:
                self.store.update_run_progress(
                    media["run_id"],
                    watermark_offset_s=max(0.0, last_media_now - media["anchor"]),
                    frames=frames)
            self.store.finish_run(media["run_id"], state)
        self._mark_media_done(camera_id, {"state": state, "frames": frames})

    def _mark_media_done(self, camera_id, result):
        with self._lock:
            self.media_results[camera_id] = result
            self._media_pending.discard(camera_id)
            done = not self._media_pending
        if done:
            self.media_done.set()

    def _should_detect(self, observations, mapped_ts, camera_id):
        """门控：首帧、有变化观察、或按相机周期性复检时触发检测。"""
        with self._lock:
            last = self._last_detect_at.get(camera_id)
            period_s = float(self._periodic_observe_s.get(camera_id) or 0)
        if last is None or observations:
            with self._lock:
                self._last_detect_at[camera_id] = mapped_ts
            return True
        if period_s > 0 and last is not None and mapped_ts is not None:
            try:
                elapsed = float(mapped_ts) - float(last)
            except (TypeError, ValueError):
                elapsed = 0.0
            if elapsed >= period_s:
                with self._lock:
                    self._last_detect_at[camera_id] = mapped_ts
                    self._periodic_observe_count[camera_id] = (
                        self._periodic_observe_count.get(camera_id) or 0) + 1
                return True
        with self._lock:
            self._gated_detections = getattr(self, "_gated_detections", 0) + 1
            self._gated_skips[camera_id] = (
                self._gated_skips.get(camera_id) or 0) + 1
        return False

    def _submit_detection(self, camera_id, adapter, detection, frame,
                          mapped_ts, observations, *, block=False,
                          capture_seq=None):
        if mapped_ts is None:
            return
        state = self._detection_queues.get(camera_id)
        if state is None:
            state = {"queue": queue.Queue(maxsize=self.DETECTION_QUEUE_SIZE),
                     "worker": None, "detection": detection,
                     "adapter": adapter}
            self._detection_queues[camera_id] = state
            worker = threading.Thread(
                target=self._detection_worker, args=(camera_id, state),
                name="detection-%s" % (camera_id,), daemon=True)
            state["worker"] = worker
            worker.start()
        item = (frame, mapped_ts, observations, capture_seq)
        if block:
            while not self.stop_event.is_set():
                try:
                    state["queue"].put(item, timeout=0.2)
                    return
                except queue.Full:
                    continue
            return
        try:
            state["queue"].put_nowait(item)
        except queue.Full:
            try:
                state["queue"].get_nowait()
            except queue.Empty:
                pass
            try:
                state["queue"].put_nowait(item)
            except queue.Full:
                pass
            with self._lock:
                self._detection_dropped += 1
                self._detection_drops[camera_id] = (
                    self._detection_drops.get(camera_id) or 0) + 1

    def _detection_worker(self, camera_id, state):
        while not self.stop_event.is_set():
            try:
                frame, mapped_ts, observations, capture_seq = state["queue"].get(
                    timeout=0.5)
            except queue.Empty:
                continue
            try:
                if frame is None:
                    continue
                self._detect(camera_id, state["adapter"], state["detection"],
                             frame, mapped_ts, observations,
                             capture_seq=capture_seq)
            finally:
                state["queue"].task_done()

    def _drain_detection(self, camera_id, timeout_s=600.0):
        state = self._detection_queues.get(camera_id)
        if state is None:
            return True
        deadline = time.monotonic() + timeout_s
        detection_queue = state["queue"]
        while time.monotonic() < deadline and not self.stop_event.is_set():
            with detection_queue.all_tasks_done:
                if detection_queue.unfinished_tasks == 0:
                    return True
            time.sleep(0.05)
        return False

    def _detect(self, camera_id, adapter, detection, frame, mapped_ts,
                observations, capture_seq=None):
        if mapped_ts is None:
            return
        run_id = getattr(adapter, "run_id", None)
        if not run_id:
            return
        media = self._media_runs.get(camera_id)
        time_kwargs = {}
        if media is not None:
            time_kwargs = {
                "time_kind": media["time_kind"],
                "media_offset_s": max(0.0, float(mapped_ts) - float(media["anchor"])),
            }
        try:
            regions = []
            for observation in observations or ():
                payload = _parse_payload_dict(getattr(observation, "payload", None)) or {}
                size = payload.get("fast_size")
                boxes = payload.get("boxes")
                if not size or not boxes:
                    regions = None
                    break
                for box in boxes:
                    x, y, w, h = box.get("bbox") if isinstance(box, dict) else box
                    regions.append((x / size[1], y / size[0], w / size[1], h / size[0]))
            if observations:
                time_kwargs["change_regions"] = regions
            object_observations, decisions = detection.step(
                frame, mapped_ts * 1000.0, run_id,
                capture_seq=capture_seq, **time_kwargs)
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "detect", exc)
            return
        self._handle_detection_outputs(
            camera_id, adapter, object_observations, decisions, frame=frame)
        self._sync_candidate_hints(
            camera_id, detection, run_id, mapped_ts, time_kwargs)

    def _sync_candidate_hints(self, camera_id, detection, run_id, now, time_kwargs):
        if not hasattr(detection, "due_hints"):
            return
        try:
            transitions = detection.candidate_transitions()
            hints = detection.due_hints(
                float(now) * 1000.0, run_id,
                time_kind=time_kwargs.get("time_kind", "host_receive"),
                media_offset_s=time_kwargs.get("media_offset_s"))
            with self._store_write():
                event = self.store.get_open_event(camera_id)
                for change in transitions:
                    if (change["status"] == "confirmed_followup" and event
                            and event["run_id"] == run_id):
                        change["confirmed_event_id"] = event["event_id"]
                    self.store.transition_candidate_hints(**change)
                for hint in hints:
                    self.store.add_candidate_hint(hint)
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "candidate_hint", exc)

    def _presence_tick(self, camera_id, now):
        state = self._detection_queues.get(camera_id)
        if state is None:
            return
        with state["queue"].all_tasks_done:
            if state["queue"].unfinished_tasks:
                return
        detection = state.get("detection")
        adapter = state.get("adapter")
        if detection is None or adapter is None:
            return
        run_id = getattr(adapter, "run_id", None)
        if not run_id:
            return
        media = self._media_runs.get(camera_id)
        time_kwargs = {}
        if media is not None:
            time_kwargs = {
                "time_kind": media["time_kind"],
                "media_offset_s": max(0.0, float(now) - float(media["anchor"])),
            }
        _latest = self.frames.ring(camera_id).latest_entry()
        _presence_seq = _latest[2] if _latest is not None else None
        try:
            object_observations, decisions = detection.presence_tick(
                float(now) * 1000.0, run_id, capture_seq=_presence_seq,
                **time_kwargs)
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "presence", exc)
            return
        self._handle_detection_outputs(
            camera_id, adapter, object_observations, decisions, frame=None)
        self._sync_candidate_hints(
            camera_id, detection, run_id, now, time_kwargs)

    def _handle_detection_outputs(self, camera_id, adapter,
                                  object_observations, decisions, *, frame=None):
        for observation in object_observations:
            try:
                with self._project_lock:
                    decision = self.projector.attach_observation(observation)
                    if decision.action == "unassociated":
                        with self._lock:
                            self._unassociated += 1
            except Exception as exc:  # noqa: BLE001
                self._record_error(camera_id, "attach", exc)

        if object_observations:
            _boxed_frames = [o for o in object_observations
                             if self._observation_has_boxes(o)]
            if _boxed_frames:
                _at = getattr(_boxed_frames[0], "observed_at", None)
                _seq = None
                for _obs in _boxed_frames:
                    _payload = _parse_payload_dict(getattr(_obs, "payload", None)) or {}
                    if _payload.get("frame_seq") is not None:
                        _seq = _payload.get("frame_seq")
                        break
                _bx, _lb, _cf = self._pixel_boxes_for_frame(frame, _boxed_frames)
                self._remember_boxed_frame(
                    camera_id, frame, _at, _seq, len(_boxed_frames),
                    boxes_px=_bx, labels=_lb, confidences=_cf)

            lifted = self._recheck_quiet(camera_id, object_observations, frame)
            try:
                if lifted is None and not self._misreport_quiet(camera_id):
                    self._push_object_arrival(camera_id, object_observations)
                elif lifted:
                    with self._project_lock:
                        event = self.store.get_open_event(camera_id)
                    if event is not None:
                        with self._lock:
                            self._awaiting_object.discard(event["event_id"])
            except Exception as exc:  # noqa: BLE001
                self._record_error(camera_id, "object-push", exc)

        for decision in decisions:
            try:
                with self._store_write():
                    event = self.store.get_open_event(camera_id)
                    inserted = self.store.add_rule_decision(
                        decision["decision_id"], camera_id,
                        decision["rule_ref"], decision["severity"],
                        decision["state"], decision["t_start"],
                        decision["t_last"],
                        event_id=(event["event_id"] if event else None),
                        zone_id=decision["zone_id"],
                        evidence_state=decision["evidence_state"],
                        payload=decision["payload"])
                    if inserted and event is not None:
                        self.store.add_notification(
                            "rule:%s" % (decision["decision_id"],),
                            event["event_id"], "escalation",
                            "规则触发：%s（%s）" % (
                                decision["rule_ref"], decision["severity"]),
                            dedupe_key=decision["decision_id"],
                            t_event=decision["t_start"],
                            created_at=self._clock(),
                            payload={"rule_ref": decision["rule_ref"],
                                     "severity": decision["severity"],
                                     "zone_id": decision["zone_id"]})
            except Exception as exc:  # noqa: BLE001
                self._record_error(camera_id, "rule", exc)

    def _track_peak(self, camera_id, frame, observed_at, observations,
                    *, capture_seq=None):
        if frame is None or observed_at is None:
            return
        strength = 0.0
        for observation in observations or ():
            payload = _parse_payload_dict(getattr(observation, "payload", None))
            if payload is not None:
                try:
                    strength = max(strength, float(payload.get("motion_ratio") or 0.0))
                except (TypeError, ValueError):
                    continue
        with self._peak_lock:
            current = self._peak.get(camera_id)
            if current is None or strength > current[0]:
                self._peak[camera_id] = (strength, frame, observed_at, capture_seq)

    @staticmethod
    def _observation_has_boxes(observation):
        payload = _parse_payload_dict(getattr(observation, "payload", None))
        if payload is None:
            return False
        boxes = payload.get("boxes")
        if isinstance(boxes, (list, tuple)) and boxes:
            return True
        return bool(payload.get("bbox"))

    @staticmethod
    def _pixel_boxes_for_frame(frame, object_observations):
        empty = ((), (), ())
        if frame is None:
            return empty
        try:
            height, width = frame.shape[:2]
        except (AttributeError, TypeError, ValueError):
            return empty
        best = {}
        anonymous = []
        for observation in object_observations or ():
            payload = _parse_payload_dict(getattr(observation, "payload", None))
            if payload is None:
                continue
            raw_box = payload.get("bbox")
            if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
                continue
            try:
                x, y, w, h = (float(v) for v in raw_box)
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(v) for v in (x, y, w, h)):
                continue
            box = (x * width, y * height, (x + w) * width, (y + h) * height)
            label = str(payload.get("cls") or "object")
            try:
                conf = float(payload.get("conf") or 0.0)
            except (TypeError, ValueError):
                conf = 0.0
            ref = getattr(observation, "object_ref", None)
            if ref:
                previous = best.get(ref)
                if previous is None or conf > previous[2]:
                    best[ref] = (box, label, conf)
            else:
                anonymous.append((box, label, conf))
        entries = list(best.values()) + anonymous
        if not entries:
            return empty
        return (tuple(e[0] for e in entries),
                tuple(e[1] for e in entries),
                tuple(e[2] for e in entries))

    def _remember_boxed_frame(self, camera_id, frame, observed_at,
                              capture_seq, n_boxes, boxes_px=(),
                              labels=(), confidences=()):
        try:
            count = int(n_boxes or 0)
        except (TypeError, ValueError):
            return
        if frame is None or observed_at is None or count <= 0:
            return
        _boxes = tuple(boxes_px or ())
        _labels = tuple(labels or ())
        _confs = tuple(confidences or ())
        if _boxes and len(_labels) != len(_boxes):
            _boxes, _labels, _confs = (), (), ()
        with self._last_boxed_lock:
            self._last_boxed[camera_id] = (
                count, frame, observed_at, capture_seq, _boxes, _labels, _confs)

    def _take_last_boxed(self, camera_id):
        with self._last_boxed_lock:
            entry = self._last_boxed.pop(camera_id, None)
        if entry is None:
            return None
        return entry if len(entry) >= 4 else (entry[0], entry[1], entry[2], None)

    def _peek_last_boxed_entry(self, camera_id):
        with self._last_boxed_lock:
            entry = self._last_boxed.get(camera_id)
        if entry is None:
            return None
        return entry if len(entry) >= 4 else (entry[0], entry[1], entry[2], None)

    def _peek_last_boxed(self, camera_id):
        with self._last_boxed_lock:
            entry = self._last_boxed.get(camera_id)
        if entry is None:
            return None
        return (entry[0], entry[2], entry[3] if len(entry) > 3 else None)

    def _take_peak(self, camera_id):
        with self._peak_lock:
            entry = self._peak.pop(camera_id, None)
        if entry is None:
            return None
        return entry if len(entry) >= 4 else (entry[0], entry[1], entry[2], None)

    def _project_batch(self, observations, frame=None, previous_frame=None,
                       *, capture_seq=None):
        opened, opened_info, closed, advanced, all_decisions = [], {}, [], [], []
        _opened_seqs = [capture_seq] if capture_seq is not None else []
        try:
            with self._project_lock:
                with self.store.transaction():
                    for observation in observations:
                        for decision in self.projector.observe_in_transaction(observation):
                            all_decisions.append(decision)
                            if decision.action == "opened":
                                opened.append(decision.event_id)
                                opened_info[decision.event_id] = (
                                    self._learn_and_notify(
                                        observation.camera_id,
                                        decision.event_id, frame,
                                        observation.observed_at,
                                        observations, commit=False))
                            elif decision.action == "closed":
                                closed.append(decision.event_id)
                            elif decision.action == "advanced":
                                advanced.append(decision.event_id)
                            self._publish_decision(decision)
        except Exception as exc:  # noqa: BLE001
            self._record_error(observations[0].camera_id, "project-batch", exc)
            for observation in observations:
                self._project(observation, frame, previous_frame=previous_frame,
                              capture_seq=capture_seq)
            return all_decisions

        _closed_set = set(closed)
        for event_id in dict.fromkeys(advanced):
            if event_id not in _closed_set:
                self._submit_incremental_understanding(
                    observations[0].camera_id, event_id, frame,
                    observations[0].observed_at, observations,
                    capture_seq=capture_seq)
        for event_id in closed:
            self._submit_understanding_on_close(
                observations[0].camera_id, event_id, observations[0].observed_at)
        for event_id in opened:
            self._after_open(
                observations[0].camera_id, event_id, frame,
                observations[0].observed_at, opened_info.get(event_id) or {},
                previous_frame=previous_frame, capture_seqs=_opened_seqs)
        return all_decisions

    def _project(self, observation, frame=None, previous_frame=None,
                 *, capture_seq=None):
        self._tick_if_due(observation.camera_id)
        opened_event_id = advanced_event_id = closed_event_id = None
        opened_learning = {}
        try:
            with self._store_write():
                for decision in self.projector.observe(observation):
                    if decision.action == "opened":
                        opened_event_id = decision.event_id
                        opened_learning = self._learn_and_notify(
                            observation.camera_id, decision.event_id, frame,
                            observation.observed_at, [observation])
                    elif decision.action == "advanced":
                        advanced_event_id = decision.event_id
                    elif decision.action == "closed":
                        closed_event_id = decision.event_id
                    self._publish_decision(decision)
        except Exception as exc:  # noqa: BLE001
            self._record_error(observation.camera_id, "project", exc)
            return
        if advanced_event_id is not None and advanced_event_id != closed_event_id:
            self._submit_incremental_understanding(
                observation.camera_id, advanced_event_id, frame,
                observation.observed_at, [observation], capture_seq=capture_seq)
        if closed_event_id is not None:
            self._submit_understanding_on_close(
                observation.camera_id, closed_event_id, observation.observed_at)
        if opened_event_id is not None:
            self._after_open(
                observation.camera_id, opened_event_id, frame,
                observation.observed_at, opened_learning,
                previous_frame=previous_frame,
                capture_seqs=([capture_seq] if capture_seq is not None else []))

    def _on_event_opened(self, camera_id, event_id, frame, observed_at,
                         observations, previous_frame=None, capture_seqs=None):
        with self._store_write():
            learning = self._learn_and_notify(
                camera_id, event_id, frame, observed_at, observations)
        self._after_open(
            camera_id, event_id, frame, observed_at, learning,
            previous_frame=previous_frame, capture_seqs=capture_seqs)

    def _learn_and_notify(self, camera_id, event_id, frame, observed_at,
                          observations, *, commit=True):
        learning = self._learn_on_open(
            camera_id, event_id, frame, observed_at, observations, commit=commit)
        quiet_by = learning.get("quiet_by")
        policy_quiet = None
        if not quiet_by:
            policy_quiet = self._policy_quiet_reason(camera_id, observed_at)
            if policy_quiet == "no_object_yet":
                with self._lock:
                    self._awaiting_object.add(event_id)
        self._notify_initial(
            event_id, quiet_by=quiet_by, label=learning.get("label"),
            policy_quiet=policy_quiet, commit=commit)
        return learning

    def _change_grid_for(self, camera_id):
        det = self._change_grids.get(camera_id)
        if det is None:
            from .l1_change_grid import ChangeGridDetector
            det = ChangeGridDetector()
            self._change_grids[camera_id] = det
        return det

    def _after_open(self, camera_id, event_id, frame, observed_at, learning,
                    previous_frame=None, capture_seqs=None):
        if frame is None:
            return
        evidence_id = self._save_evidence(camera_id, event_id, frame, observed_at)
        try:
            det = self._change_grid_for(camera_id)
            if previous_frame is not None:
                det.update(previous_frame)
            det.update(frame)
            det.set_event_anchor(frame)
            with self._lock:
                self._anchor_event_ids[camera_id] = event_id
        except Exception:  # noqa: BLE001
            pass
        if (learning or {}).get("quiet_by"):
            with self._lock:
                self._quiet_pending[event_id] = (
                    frame, observed_at, evidence_id, previous_frame,
                    tuple(capture_seqs or ()))
                self._learning_counters["quiet"] += 1
            return
        _seqs = list(capture_seqs or ())
        _frame_list = ([previous_frame] if previous_frame is not None else []) + [frame]
        if _frame_list and len(_seqs) < len(_frame_list):
            _seqs = [self._ring_seq_for(camera_id, i, _frame_list)
                     for i in range(len(_frame_list) - len(_seqs))] + _seqs
        self._submit_understanding(
            camera_id, event_id, frame, observed_at, evidence_id,
            stage="onset", previous_frame=previous_frame, capture_seqs=_seqs)

    def _learn_on_open(self, camera_id, event_id, frame, observed_at,
                       observations, *, commit=True):
        from . import convergence_feedback as feedback
        boxes, size = [], None
        for observation in observations or ():
            payload = getattr(observation, "payload", None) or {}
            if isinstance(payload, dict) and payload.get("boxes"):
                boxes.extend(payload.get("boxes") or ())
                size = size or payload.get("fast_size")
        try:
            with self._project_lock:
                conn = self.store.conn
                classes = feedback.recent_classes(conn, camera_id, observed_at)
                signature = feedback.record_signature(
                    conn, event_id, camera_id, frame=frame, boxes=boxes,
                    size=size, classes=classes, now=observed_at, commit=commit)
                result = feedback.apply_learning(
                    conn, signature, now=self._clock(),
                    ttl_s=self.feedback_ttl_s, commit=commit)
            if result.get("label"):
                with self._lock:
                    self._learning_counters["labelled"] += 1
            return result
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "learning", exc)
            return {}

    def _effective_push_policy(self, camera_id):
        policy = self.push_policy
        if policy == "auto":
            return "objects" if self._camera_detects.get(camera_id) else "all"
        if policy == "objects" and not self._camera_detects.get(camera_id):
            return "all"
        return policy

    def _policy_quiet_reason(self, camera_id, observed_at):
        policy = self._effective_push_policy(camera_id)
        if policy == "all":
            return None
        if policy == "rules":
            return "rules_only"
        from . import convergence_feedback as feedback
        try:
            with self._project_lock:
                classes = feedback.recent_classes(
                    self.store.conn, camera_id, observed_at)
        except Exception:  # noqa: BLE001
            classes = set()
        return None if classes else "no_object_yet"

    def _misreport_quiet(self, camera_id):
        from . import convergence_feedback as feedback
        with self._project_lock:
            event = self.store.get_open_event(camera_id)
            if event is None:
                return False
            state = feedback.learning_state(self.store.conn, event["event_id"])
        return bool(state and state.get("quiet"))

    def _push_object_arrival(self, camera_id, object_observations):
        classes = sorted({(getattr(o, "payload", None) or {}).get("cls")
                          for o in object_observations or ()} - {None, ""})
        if not classes:
            return None
        with self._store_write():
            event = self.store.get_open_event(camera_id)
            if event is None:
                return None
            event_id = event["event_id"]
            with self._lock:
                if event_id not in self._awaiting_object:
                    return None
                self._awaiting_object.discard(event_id)
            self.store.add_notification(
                "object:%s" % (event_id,), event_id, "initial_fact",
                "画面中检测到：%s" % ("、".join(classes),),
                dedupe_key="object", t_event=event["t_start"],
                created_at=self._clock(),
                payload={"source": "convergence", "classes": classes})
        with self._lock:
            self._learning_counters["object_pushed"] += 1
        return classes

    def _recheck_quiet(self, camera_id, object_observations, frame=None):
        classes = set()
        for observation in object_observations or ():
            payload = getattr(observation, "payload", None) or {}
            cls = payload.get("cls") or payload.get("class")
            if isinstance(cls, str) and cls:
                classes.add(cls)
        if not classes:
            return None
        from . import convergence_feedback as feedback
        try:
            with self._store_write():
                event = self.store.get_open_event(camera_id)
                if event is None:
                    return None
                event_id = event["event_id"]
                fresh = feedback.check_unquiet(
                    self.store.conn, event_id, classes, now=self._clock())
                if not fresh:
                    return None
                self.store.add_notification(
                    "unquiet:%s" % (event_id,), event_id, "initial_fact",
                    "出现与已标记误报情形不同的对象：%s（恢复提醒）"
                    % ("、".join(fresh),),
                    dedupe_key="unquiet", t_event=event["t_start"],
                    created_at=self._clock(),
                    payload={"source": "convergence", "new_classes": fresh})
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "unquiet", exc)
            return None
        with self._lock:
            pending = self._quiet_pending.pop(event_id, None)
            self._learning_counters["unquiet"] += 1
        if pending is not None:
            onset_frame, observed_at, evidence_id, previous_frame = pending[:4]
            _pending_seqs = list(pending[4]) if len(pending) > 4 else []
            self._submit_understanding(
                camera_id, event_id,
                frame if frame is not None else onset_frame,
                observed_at, evidence_id, stage="onset",
                previous_frame=previous_frame, capture_seqs=_pending_seqs)
        return fresh

    def _publish_decision(self, decision):
        bus = getattr(self, "bus", None)
        if bus is None:
            return
        mapping = {"opened": "event_opened", "closed": "event_closed",
                   "updated": "event_updated", "advanced": "event_advanced"}
        event_type = mapping.get(getattr(decision, "action", None))
        if event_type is None:
            return
        try:
            bus.publish(event_type, event_id=decision.event_id)
        except Exception:  # noqa: BLE001
            pass

    def _motion_verdict(self, frame):
        """问理解模型这次变化值不值得记录；不可用或判不了返回 None。

        只在帧差判据"含糊"时才调用：判定本身也要花钱，不能用它替代
        便宜的几何筛。模型不可用时返回 None，调用方按放行处理——
        宁可多记一条，也不静默丢掉真实活动。
        """
        client = getattr(self, "verdict_client", None)
        if client is None:
            return None
        try:
            from .motion_verdict import ask
            return ask(client, frame)
        except Exception:  # noqa: BLE001
            return None

    def _submit_incremental_understanding(self, camera_id, event_id, frame,
                                          observed_at, observations,
                                          *, capture_seq=None):
        if not self.incremental_enabled:
            return False
        now = self._clock()
        state = self._incremental_state.get(event_id) or {}
        last_at = state.get("last_at")
        last_motion = state.get("last_motion")
        motion = None
        for observation in observations or ():
            payload = getattr(observation, "payload", None)
            if isinstance(payload, dict) and payload.get("motion") is not None:
                try:
                    motion = float(payload.get("motion"))
                except (TypeError, ValueError):
                    motion = None
                break
        if (last_at is not None and self.incremental_min_interval_s > 0
                and now - last_at < self.incremental_min_interval_s):
            self._incremental_suppressed = (
                getattr(self, "_incremental_suppressed", 0) + 1)
            return False
        overdue = (last_at is not None and self.incremental_max_wait_s > 0
                   and now - last_at >= self.incremental_max_wait_s)
        turned = True
        if (self.incremental_turn_motion > 0
                and motion is not None and last_motion is not None):
            turned = abs(motion - last_motion) >= self.incremental_turn_motion
        novel_region_hit = False
        det = None
        if self._anchor_event_ids.get(camera_id) == event_id and frame is not None:
            det = self._change_grids.get(camera_id)
            if det is not None:
                try:
                    change_map = det.update(frame)
                    novel_region_hit = bool(change_map.novel_regions)
                except Exception:  # noqa: BLE001
                    novel_region_hit = False
        if not (turned or overdue or novel_region_hit):
            self._incremental_suppressed = (
                getattr(self, "_incremental_suppressed", 0) + 1)
            return False
        evidence_id = self._save_evidence(camera_id, event_id, frame, observed_at)
        previous = self.frames.ring(camera_id).before(observed_at)
        _boxed_tail = self._peek_last_boxed_entry(camera_id)
        self._submit_understanding(
            camera_id, event_id, frame, observed_at, evidence_id,
            stage="onset",
            previous_frame=(previous[1] if previous is not None else None),
            capture_seqs=([capture_seq] if capture_seq is not None else []),
            boxed_tail=_boxed_tail, incremental_boxed=True)
        if novel_region_hit and det is not None:
            try:
                det.set_event_anchor(frame)
            except Exception:  # noqa: BLE001
                pass
        self._incremental_state[event_id] = {
            "last_at": now,
            "last_motion": motion,
            "count": int(state.get("count") or 0) + 1,
        }
        with self._lock:
            self._learning_counters["incremental"] = (
                self._learning_counters.get("incremental", 0) + 1)
        return True

    def _submit_understanding(self, camera_id, event_id, frame,
                              observed_at, evidence_id=None, stage="onset",
                              previous_frame=None, capture_seqs=None,
                              boxed_tail=None, incremental_boxed=False):
        ring = self.frames.ring(camera_id)
        frames, stamps, missing = [], [], []
        if stage == "onset":
            if previous_frame is not None:
                frames.append(previous_frame)
                found = ring.before(observed_at)
                stamps.append(found[0] if found is not None else None)
            else:
                previous = ring.before(observed_at)
                if previous is not None and previous[1] is not None:
                    frames.append(previous[1])
                    stamps.append(previous[0])
                else:
                    missing.append("pre_frame")
        frames.append(frame)
        stamps.append(observed_at)
        seqs = list(capture_seqs or ())
        if len(seqs) < len(frames):
            seqs = ([None] * (len(frames) - len(seqs))) + seqs

        _boxed_idx = None
        _bt_boxes, _bt_labels, _bt_confs = (), (), ()
        if boxed_tail is not None and boxed_tail[1] is not None:
            _bt_count, _bt_frame, _bt_at, _bt_seq = boxed_tail[:4]
            if len(boxed_tail) >= 7:
                _bt_boxes = tuple(boxed_tail[4] or ())
                _bt_labels = tuple(boxed_tail[5] or ())
                _bt_confs = tuple(boxed_tail[6] or ())
            if any(_bt_frame is existing for existing in frames):
                with self._lock:
                    self._learning_counters["boxed_tail_deduped"] = (
                        self._learning_counters.get("boxed_tail_deduped", 0) + 1)
            else:
                frames.append(_bt_frame)
                stamps.append(float(_bt_at) if _bt_at is not None else None)
                seqs.append(_bt_seq)
                _boxed_idx = len(frames) - 1
                with self._lock:
                    self._learning_counters["boxed_tail_attached"] = (
                        self._learning_counters.get("boxed_tail_attached", 0) + 1)
                    self._learning_counters["boxed_tail_pixel_boxes"] = (
                        self._learning_counters.get("boxed_tail_pixel_boxes", 0)
                        + len(_bt_boxes))

        source_frames = self._source_frame_records(
            event_id=event_id, camera_id=camera_id,
            frames=frames, stamps=stamps, seqs=seqs)
        if _boxed_idx is not None and _boxed_idx < len(source_frames):
            target = source_frames[_boxed_idx]
            if stage == "close":
                target["close_source"] = "last_boxed_frame"
            else:
                target.pop("close_source", None)
            target["boxed_frame_objects"] = int(boxed_tail[0])
            if incremental_boxed:
                target["boxed_source"] = "incremental"
            if _bt_boxes:
                target["boxes"] = list(_bt_boxes)
                target["labels"] = list(_bt_labels)
                target["confidences"] = list(_bt_confs)
                target["box_source"] = "boxed_tail_pixels"

        facts = source_frames[-1]["facts"] if source_frames else ()
        with self._lock:
            _drops = int(self._detection_drops.pop(camera_id, 0) or 0)
            _gated = int(self._gated_skips.pop(camera_id, 0) or 0)
        self.understanding.submit(
            event_id, frame,
            evidence_refs=((evidence_id,) if evidence_id else ()),
            observed_at=observed_at, frames=frames, object_facts=facts,
            stage=stage, missing_frames=tuple(missing),
            source_frames=source_frames, detection_drops=_drops,
            gated_skips=_gated,
            priority=self._attention_priority(camera_id, observed_at))

    def _remember_frame_seq(self, camera_id, run_id, observed_at, capture_seq):
        if observed_at is None or capture_seq is None:
            return
        try:
            stamp = round(float(observed_at), 3)
        except (TypeError, ValueError):
            return
        book = self._frame_seq.setdefault((str(camera_id), str(run_id)), {})
        book[int(capture_seq)] = stamp
        limit = int(getattr(self, "FRAME_SEQ_BOOK_LIMIT", 4096) or 0)
        if limit and len(book) > limit:
            for stale in list(book)[:len(book) - limit]:
                book.pop(stale, None)

    def _frame_time_at(self, camera_id, run_id, capture_seq):
        if capture_seq is None:
            return None
        book = self._frame_seq.get((str(camera_id), str(run_id)))
        if book is not None and int(capture_seq) in book:
            return book[int(capture_seq)]
        for (cam, _run), candidate in self._frame_seq.items():
            if cam == str(camera_id) and int(capture_seq) in candidate:
                return candidate[int(capture_seq)]
        return None

    def _ring_seq_for(self, camera_id, index, frames):
        if index < 0 or index >= len(frames or ()):
            return None
        target = frames[index]
        if target is None:
            return None
        try:
            ring = self.frames.ring(camera_id)
            with ring._lock:
                for item in ring._frames:
                    if len(item) >= 3 and item[1] is target:
                        return item[2]
        except Exception:  # noqa: BLE001
            return None
        return None

    def _source_observations(self, event_id):
        try:
            run_id = self.store.run_of_event(event_id)
        except Exception:  # noqa: BLE001
            run_id = None
        if run_id is None:
            try:
                row = self.store.conn.execute(
                    "SELECT run_id FROM events WHERE event_id=?",
                    (event_id,)).fetchone()
                run_id = row["run_id"] if row is not None else None
            except Exception:  # noqa: BLE001
                run_id = None

        try:
            _obs_rows = [dict(row) for row in self.store.conn.execute(
                "SELECT o.payload, o.observed_at, o.camera_id, o.run_id"
                " FROM event_observations eo JOIN observations o"
                "   ON o.observation_id = eo.observation_id"
                " WHERE eo.event_id=?", (event_id,))]
        except Exception:  # noqa: BLE001
            _obs_rows = []
        return run_id, _obs_rows

    def _source_frame_records(self, *, event_id, camera_id, frames, stamps,
                              seqs=None):
        from .l1_material import frame_key, frame_key_label_v2, frame_key_v2

        with self._project_lock:
            run_id, _obs_rows = self._source_observations(event_id)
        records = []
        _seq_list = list(seqs or ())
        run_seq, seq_source = {}, {}
        for _index in range(len(frames)):
            _explicit = _seq_list[_index] if _index < len(_seq_list) else None
            if _explicit is not None:
                run_seq[_index], seq_source[_index] = _explicit, "capture_explicit"
                continue
            _from_ring = self._ring_seq_for(camera_id, _index, frames)
            if _from_ring is not None:
                run_seq[_index], seq_source[_index] = _from_ring, "ring_lookup"
                continue
            run_seq[_index], seq_source[_index] = None, "none"

        for index, _frame in enumerate(frames):
            stamp = stamps[index] if index < len(stamps) else None
            key = frame_key(camera_id, run_id, stamp) if stamp is not None else None
            facts, status, _frame_match_meta = (), "unknown", {}
            if stamp is not None:
                facts, status, _match = self._event_object_facts(
                    event_id, camera_id, run_id, stamp,
                    capture_batch=run_id, frame_seq=run_seq.get(index))
                _frame_match_meta = dict(_match or {})
            if stamp is None:
                match_status = "unknown"
            elif status == "frame_matched":
                match_status = "confirmed" if facts else "unknown"
            elif status == "no_frame_match":
                match_status = "unmatched"
            else:
                match_status = "unknown"
            _match_meta = dict(_frame_match_meta or {})
            _run_seq = run_seq.get(index)
            v2_label = (frame_key_label_v2(frame_key_v2(camera_id, run_id, _run_seq))
                        if _run_seq is not None else None)
            records.append({
                "capture_batch": run_id,
                "frame_seq": _run_seq,
                "frame_seq_source": seq_source.get(index),
                "frame_key_v2": v2_label,
                "source_id": (v2_label if _run_seq is not None
                              else ("frame:%s:%s:%.3f" % (key[0], key[1], key[2])
                                    if key is not None else None)),
                "source_id_kind": ("frame_seq_v2" if _run_seq is not None
                                   else ("legacy_time_v1" if key is not None else None)),
                "observed_at": stamp,
                "camera_id": camera_id,
                "run_id": run_id,
                "event_id": event_id,
                "facts": facts,
                "facts_status": status,
                "match_status": match_status,
                "match_rule": _match_meta.get("rule"),
                "match_delta_ms": _match_meta.get("delta_ms"),
                "match_n_seen": _match_meta.get("n_seen"),
                "boxes": (),
                "labels": (),
                "confidences": (),
                "quality": _quality_at(_obs_rows, camera_id, run_id, stamp),
            })
        self._note_source_frame_records(records, camera_id)
        return records

    def _attention_priority(self, camera_id, at):
        try:
            from .attention_baseline import attention_for
            score, detail = attention_for(
                self.store.path, camera=camera_id, now=at,
                cache=self._attention_cache)
            self._attention_last = {
                "level": detail.get("level"),
                "priority": score,
                "ratio": detail.get("ratio"),
            }
            return score
        except Exception:  # noqa: BLE001
            return 0

    def _submit_understanding_on_close(self, camera_id, event_id,
                                       closed_at, *, stream_end=False):
        with self._lock:
            self._awaiting_object.discard(event_id)
            still_quiet = self._quiet_pending.pop(event_id, None) is not None
            is_anchor_owner = (self._anchor_event_ids.get(camera_id) == event_id)
            if is_anchor_owner:
                self._anchor_event_ids.pop(camera_id, None)
        if is_anchor_owner:
            det = self._change_grids.get(camera_id)
            if det is not None:
                try:
                    det.clear_event_anchor()
                except Exception:  # noqa: BLE001
                    pass
        latest_entry = self.frames.ring(camera_id).latest_entry()
        if latest_entry is None:
            return False
        timestamp, frame = latest_entry[0], latest_entry[1]
        if frame is None:
            return False
        with self._project_lock:
            event = self.store.get_event(event_id)
        if event is None:
            return False
        _t_last = float(event["t_last"])
        if timestamp < _t_last or (timestamp == _t_last and not stream_end):
            return False

        close_frames, close_stamps, close_seqs = [], [], []
        boxed = self._take_last_boxed(camera_id)
        peak = self._take_peak(camera_id)
        if peak is not None and peak[1] is not None:
            close_frames.append(peak[1])
            peak_at = peak[2] if len(peak) > 2 else None
            peak_seq = peak[3] if len(peak) > 3 else None
            close_stamps.append(None if peak_at is None else float(peak_at))
            close_seqs.append(peak_seq)

        def _append_close(item_frame, item_stamp, item_seq):
            if item_frame is None or any(e is item_frame for e in close_frames):
                return
            close_frames.append(item_frame)
            close_stamps.append(item_stamp)
            close_seqs.append(item_seq)

        if frame is not None:
            _append_close(frame, float(timestamp),
                          latest_entry[2] if len(latest_entry) > 2 else None)
        if boxed is not None and boxed[1] is not None:
            _append_close(
                boxed[1],
                float(boxed[2]) if boxed[2] is not None else None,
                boxed[3])
        if still_quiet:
            self._record_recording_refs(camera_id, event_id)
            return False

        close_sources = self._source_frame_records(
            event_id=event_id, camera_id=camera_id, frames=close_frames,
            stamps=close_stamps, seqs=close_seqs)
        if stream_end and close_sources:
            for _src in close_sources:
                _src["close_at_stream_end"] = True
        if close_sources and boxed is not None and boxed[1] is not None:
            _bt = boxed[4:7] if len(boxed) >= 7 else ((), (), ())
            for _idx, _src_frame in enumerate(close_frames):
                if _src_frame is boxed[1] and _idx < len(close_sources):
                    close_sources[_idx]["close_source"] = "last_boxed_frame"
                    close_sources[_idx]["boxed_frame_objects"] = int(boxed[0])
                    if _bt[0]:
                        close_sources[_idx]["boxes"] = list(_bt[0])
                        close_sources[_idx]["labels"] = list(_bt[1] or ())
                        close_sources[_idx]["confidences"] = list(_bt[2] or ())
                        close_sources[_idx]["box_source"] = "boxed_tail_pixels"
                    break
        close_facts = close_sources[-1]["facts"] if close_sources else ()
        submitted = self.understanding.submit(
            event_id, frame, observed_at=timestamp, frames=close_frames,
            object_facts=close_facts, stage="close",
            source_frames=close_sources,
            priority=self._attention_priority(camera_id, timestamp))
        self._record_recording_refs(camera_id, event_id)
        return submitted

    def _record_recording_refs(self, camera_id, event_id):
        hook = getattr(self, "recording_hook", None)
        if hook is None:
            return None
        try:
            with self._store_write():
                event = self.store.get_event(event_id)
                if event is None:
                    return None
                return hook({"event_id": event_id, "camera_id": camera_id,
                             "event": dict(event), "store": self.store})
        except Exception as exc:  # noqa: BLE001
            self._record_error(camera_id, "recording-ref", exc)
            return None

    def _maintenance_loop(self):
        while not self.stop_event.wait(self.maintenance_interval_s):
            try:
                self.run_maintenance()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._maintenance["last_error"] = (
                        "maintenance:" + type(exc).__name__)

    def storage_usage_snapshot(self):
        return self._storage_usage.snapshot()

    def retention_snapshot(self):
        return dict(self._effective_retention)

    def confirm_cleanup(self, token):
        with self._maintenance_serial:
            if not token or token != self._cleanup_pending:
                return False
            self._cleanup_approved = token
            return True

    def _guard_recording_space(self, recorder, now):
        from .recorder import RetentionPolicy
        from .storage_safety import disk_usage, low_space
        usage = disk_usage(recorder.storage_root)
        if not low_space(usage):
            recorder._low_space_stopped = False
            return 0
        policy = RetentionPolicy(recorder.storage_root, retention_days=0)
        total = sum(os.path.getsize(p) for p in policy._segments())
        deficit = max(5 * 1024**3, usage.total * .05) - usage.free
        policy.cap_gb = max(1e-12, (total - deficit) / 1024**3)
        try:
            policy.enforce(
                protected=[recorder.current_segment] if recorder.current_segment else [],
                now=now)
        finally:
            try:
                self.store.detach_recording_segments(policy.capacity_paths)
            finally:
                recorder.stop()
            if not getattr(recorder, "_low_space_stopped", False) and self.bus is not None:
                self.bus.publish("recording_status", camera_id=recorder.camera_id,
                                 state="stopped", reason="low_disk_space")
            recorder._low_space_stopped = True
            self._maintenance["last_error"] = "low_disk_space"
        return len(policy.capacity_paths)

    def run_maintenance(self, now=None):
        from .recorder import RetentionPolicy
        now = self._clock() if now is None else float(now)
        with self._maintenance_serial:
            mono = time.monotonic()
            previous = self._cleanup_clock
            self._cleanup_clock = (now, mono)
            if previous and abs((now - previous[0]) - (mono - previous[1])) > 3600:
                self._maintenance["last_error"] = "clock_jump"
                return dict(segments_removed=0, events_removed=0, files_removed=0,
                            errors=["clock_jump"], paused="clock_jump")
            doomed, expired = set(), []
            reclaimed = 0
            with self._store_write():
                for recorder in self.recorders:
                    try:
                        reclaimed += self._guard_recording_space(recorder, now)
                    except (OSError, RuntimeError) as exc:
                        recorder.stop()
                        recorder._low_space_stopped = True
                        self._maintenance["last_error"] = (
                            "storage:" + type(exc).__name__)
                    if getattr(recorder, "_low_space_stopped", False):
                        continue
                    protected = ([recorder.current_segment]
                                 if recorder.current_segment else [])
                    policy = RetentionPolicy(
                        recorder.storage_root,
                        retention_days=recorder.retention_days,
                        cap_gb=recorder.cap_gb)
                    try:
                        policy.enforce(protected=protected, now=now, dry_run=True)
                    except (OSError, RuntimeError) as exc:
                        self._maintenance["last_error"] = (
                            "cleanup_plan:" + type(exc).__name__)
                        return dict(
                            segments_removed=reclaimed, events_removed=0,
                            files_removed=0,
                            errors=[self._maintenance["last_error"]],
                            paused="plan_unavailable")
                    expired.extend(policy.expired_paths)
                    doomed.update(self.store.events_referencing_segments(
                        policy.expired_paths))
                    if recorder.retention_days:
                        doomed.update(self.store.closed_events_before(
                            now - float(recorder.retention_days) * 86400,
                            camera_ids=[recorder.camera_id]))
                for cid, days in self.event_retention.items():
                    if days:
                        doomed.update(self.store.closed_events_before(
                            now - days * 86400, camera_ids=[cid]))
                total = self.store.conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0]
                token = hashlib.sha256(
                    repr((sorted(doomed), sorted(expired))).encode()).hexdigest()
                if total and len(doomed) > total * .2 and self._cleanup_approved != token:
                    self._cleanup_pending = token
                    self._maintenance.update(
                        last_error="confirmation_required",
                        confirmation_token=token, pending_events=len(doomed))
                    return dict(
                        segments_removed=reclaimed, events_removed=0,
                        files_removed=0, errors=[],
                        paused="confirmation_required")
                self._cleanup_approved = self._cleanup_pending = None
                self._maintenance.update(confirmation_token=None, pending_events=0)
                summary = self._run_maintenance_unchecked(now)
                summary["segments_removed"] += reclaimed
                self._maintenance["segments_removed"] += reclaimed
                try:
                    retention_plan = self._enforce_material_retention()
                    if retention_plan is not None:
                        summary["materials_evicted"] = len(
                            retention_plan.get("evict") or ())
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append(
                        "material_retention:%s" % type(exc).__name__)
                return summary

    def _run_maintenance_unchecked(self, now=None):
        from .evidence_gc import remove_unreferenced
        from .recorder import RetentionPolicy
        now = self._clock() if now is None else float(now)
        summary = {"segments_removed": 0, "events_removed": 0,
                   "files_removed": 0, "errors": []}
        orphan_paths = []
        for recorder in self.recorders:
            camera_id = getattr(recorder, "camera_id", None)
            if getattr(recorder, "_low_space_stopped", False):
                summary["errors"].append("%s:low_disk_space" % camera_id)
                continue
            try:
                recorder.maintain(now=now)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append("%s:maintain:%s"
                                         % (camera_id, type(exc).__name__))
            retention_days = getattr(recorder, "retention_days", None)
            policy = RetentionPolicy(
                recorder.storage_root, retention_days=retention_days,
                cap_gb=getattr(recorder, "cap_gb", None))
            protected = [p for p in (recorder.current_segment,) if p]
            try:
                summary["segments_removed"] += policy.enforce(
                    protected=protected, now=now)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append("%s:retention:%s"
                                         % (camera_id, type(exc).__name__))
            try:
                with self._store_write():
                    doomed = self.store.events_referencing_segments(
                        policy.expired_paths)
                    self.store.detach_recording_segments(policy.capacity_paths)
                    self.store.detach_recording_segments(
                        policy.expired_paths, reason="retention_expired")
                    if retention_days:
                        doomed.extend(self.store.closed_events_before(
                            now - float(retention_days) * 86400.0,
                            camera_ids=[camera_id]))
                    outcome = self.store.delete_events(doomed)
                    summary["events_removed"] += outcome["events"]
                    orphan_paths.extend(outcome["orphan_evidence"])
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append("%s:events:%s"
                                         % (camera_id, type(exc).__name__))
        for camera_id, days in self.event_retention.items():
            if not days:
                continue
            try:
                with self._store_write():
                    doomed = self.store.closed_events_before(
                        now - days * 86400.0, camera_ids=[camera_id])
                    outcome = self.store.delete_events(doomed)
                    summary["events_removed"] += outcome["events"]
                    orphan_paths.extend(outcome["orphan_evidence"])
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append("%s:events:%s"
                                         % (camera_id, type(exc).__name__))
        if self.recorders or self.event_retention:
            try:
                longest = max(
                    [float(getattr(r, "retention_days", 0) or 0)
                     for r in self.recorders]
                    + list(self.event_retention.values()))
                with self._project_lock:
                    if longest > 0:
                        self.store.prune_unattached_observations(
                            now - longest * 86400.0)
                    files = remove_unreferenced(self.store, orphan_paths)
                summary["files_removed"] = len(files["deleted"])
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._maintenance["last_gc_sqlite_error"] = getattr(
                        exc, "sqlite_errorname", None)
                summary["errors"].append("gc:%s" % (type(exc).__name__,))
        with self._lock:
            self._maintenance["runs"] += 1
            for key in ("segments_removed", "events_removed", "files_removed"):
                self._maintenance[key] += summary[key]
            if summary["errors"]:
                self._maintenance["last_error"] = summary["errors"][-1]
            for error in summary["errors"]:
                self._append_error_locked(None, "maintenance", error)
        return summary

    def _event_object_facts(self, event_id, camera_id, run_id,
                            observed_at, *, capture_batch=None,
                            frame_seq=None):
        try:
            with self._project_lock:
                rows = self.store.conn.execute(
                    "SELECT o.payload, o.observed_at, o.camera_id, o.run_id"
                    " FROM event_observations eo"
                    " JOIN observations o ON o.observation_id=eo.observation_id"
                    " WHERE eo.event_id=? AND o.kind='object'",
                    (event_id,)).fetchall()
        except Exception:  # noqa: BLE001
            return (), "query_failed", {}
        if not rows:
            has_v2 = capture_batch is not None and frame_seq is not None
            return (), "no_observations", {
                "status": "no_observations",
                "rule": "exact_frame_seq" if has_v2 else "exact_ms",
                "target_key": ([str(capture_batch), int(frame_seq)]
                               if has_v2 else None),
                "n_seen": 0,
            }
        from .l1_material import match_source_frame
        records = []
        for row in rows:
            try:
                record = {"payload": row["payload"],
                          "observed_at": row["observed_at"],
                          "camera_id": row["camera_id"],
                          "run_id": row["run_id"]}
            except (KeyError, IndexError):
                continue
            payload = _parse_payload_dict(record["payload"])
            if payload is not None:
                for _key in ("capture_batch", "frame_seq"):
                    if _key in payload:
                        record[_key] = payload[_key]
            records.append(record)
        match = match_source_frame(
            records, camera_id=camera_id, run_id=run_id,
            observed_at=observed_at, capture_batch=capture_batch,
            frame_seq=frame_seq)
        self._last_frame_match = match
        if match["status"] != "matched":
            return (), ("no_frame_match" if match["status"] == "unmatched"
                        else "no_observations"), match
        counts = {}
        matched = 0
        for observation in match["observations"]:
            payload = _parse_payload_dict(observation.get("payload"))
            if payload is None:
                continue
            cls = payload.get("cls") or payload.get("class")
            if isinstance(cls, str) and cls:
                counts[cls] = counts.get(cls, 0) + 1
                matched += 1
        if not matched:
            return (), "frame_matched_empty", match
        return (tuple("%s×%d" % (name, count)
                      for name, count in sorted(counts.items())),
                "frame_matched", match)

    def _evidence_root(self):
        return os.path.dirname(os.path.abspath(self.store.path))

    def _material_entries(self):
        entries = []
        try:
            rows = self.store.conn.execute(
                "SELECT ee.event_id AS event_id, e.path AS path,"
                " e.created_at AS created_at, e.state AS state"
                " FROM event_evidence ee JOIN evidence e"
                "   ON e.evidence_id = ee.evidence_id"
                " ORDER BY e.created_at").fetchall()
        except Exception:  # noqa: BLE001
            return entries
        for row in rows:
            try:
                entries.append({"event_id": row["event_id"],
                                "path": row["path"],
                                "created_at": row["created_at"],
                                "state": row["state"]})
            except (KeyError, IndexError):
                continue
        return entries

    def _enforce_material_retention(self):
        retention = getattr(self, "material_retention", None)
        if retention is None:
            return None
        try:
            entries = self._material_entries()
            plan = retention.plan(entries)
            if not plan.get("evict"):
                self._retention_stats = retention.stats()
                return plan
            from .material_retention import (
                eviction_records, failure_gaps, gap_records,
                merge_eviction_payload)
            _pending = {}

            def _persist(event_id, info):
                if not event_id:
                    return False
                _pending.setdefault(event_id, []).append(info)
                try:
                    event = self.store.get_event(event_id)
                    raw = None
                    if event is not None:
                        try:
                            raw = event["payload"]
                        except (KeyError, IndexError, TypeError):
                            raw = None
                    current = _parse_payload_dict(raw) or {}
                    records = eviction_records([info])
                    self.store.merge_event_payload(
                        event_id, merge_eviction_payload(current, records))
                    ledger = self.understanding._ledger_for_event(event_id)
                    if ledger is not None:
                        for gap in gap_records(records):
                            if gap not in ledger.gaps:
                                ledger.gaps.append(dict(gap))
                        ledger.evicted_materials += 1
                        self.understanding.record_gap(
                            event_id, ledger, kind="material_evicted",
                            detail={"path": info.get("path"),
                                    "size_bytes": info.get("size_bytes")})
                    return True
                except Exception:  # noqa: BLE001
                    return False

            result = retention.apply(plan, persist_cb=_persist)
            self._retention_stats = retention.stats()
            _failed = (list(result.get("retained_before_evict_failed_items") or ())
                       or list(result.get("retained") or ()))
            if result.get("persist_failures") or result.get("delete_failures"):
                for item in _failed:
                    _eid = item.get("event_id") if isinstance(item, dict) else None
                    if not _eid:
                        continue
                    _ledger = self.understanding._ledger_for_event(_eid)
                    if _ledger is None:
                        continue
                    for gap in failure_gaps([item]):
                        if gap not in _ledger.gaps:
                            _ledger.gaps.append(dict(gap))
            return result
        except Exception as exc:  # noqa: BLE001
            self._record_error("*", "retention", exc)
            return None

    def _save_evidence(self, camera_id, event_id, frame, observed_at):
        from .convergence_evidence import save_event_frame
        try:
            with self._store_write():
                evidence_id, error = save_event_frame(
                    self.store.path, camera_id, event_id, frame,
                    observed_at=observed_at, store=self.store)
                if error is None:
                    self.store.merge_event_payload(
                        event_id, {"best_frame_evidence_id": evidence_id})
        except Exception as exc:  # noqa: BLE001
            evidence_id, error = None, type(exc).__name__
        if error is not None:
            self._record_error(camera_id, "evidence", str(error))
            return None
        return evidence_id

    def _notify_initial(self, event_id, *, quiet_by=None, label=None,
                        policy_quiet=None, commit=True):
        if event_id is None:
            return
        event = self.store.get_event(event_id)
        if event is None:
            return
        payload = {"source": "convergence"}
        if label:
            text = "检测到画面变化：可能是「%s」（沿用你的命名，未核实）" % (label,)
            payload["label"] = label
        else:
            text = "检测到画面变化（事件已记录，理解尚未开始）"
        if quiet_by:
            payload.update({"quiet": True, "quiet_by_event": quiet_by})
            text += "；与你标记过的误报情形相同，已静默"
        elif policy_quiet:
            payload.update({"quiet": True, "quiet_reason": policy_quiet})
        try:
            self.store.add_notification(
                "initial:%s" % (event_id,), event_id, "initial_fact",
                text, dedupe_key="initial", t_event=event["t_start"],
                created_at=self._clock(), payload=payload, commit=commit)
        except Exception as exc:  # noqa: BLE001
            self._record_error(event["camera_id"], "notify", exc)

    def register_aux_thread(self, thread, *, timeout_s=None):
        if thread is None:
            return None
        if timeout_s is not None:
            self.aux_stop_timeout_s = float(timeout_s)
        if thread not in self._aux_threads:
            self._aux_threads.append(thread)
        return thread

    def stop(self):
        """正常停止：先停采集，再闭合全部开放事件，最后关库。"""
        if self._closed:
            return []
        self.stop_event.set()
        for thread in self._threads:
            thread.join(timeout=5.0)
        detection_threads = [state["worker"]
                             for state in self._detection_queues.values()
                             if state.get("worker") is not None]
        for thread in detection_threads:
            thread.join(timeout=5.0)
        for worker in list(self._aux_threads):
            worker.join(timeout=float(self.aux_stop_timeout_s))
        alive = [t.name for t in self._threads if t.is_alive()]
        alive.extend(t.name for t in detection_threads if t.is_alive())
        alive.extend(t.name for t in self._aux_threads if t.is_alive())
        for recorder in self.recorders:
            try:
                recorder.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.notifier is not None:
            self.notifier.stop()
        try:
            decisions = self.projector.shutdown(
                camera_ids=[camera["id"] for camera in self.cameras]) or ()
        except Exception as exc:  # noqa: BLE001
            self._record_error(None, "shutdown-close", exc)
            decisions = ()
        for decision in decisions:
            if getattr(decision, "action", None) != "closed":
                continue
            try:
                event = self.store.get_event(decision.event_id)
                if event is not None:
                    self._submit_understanding_on_close(
                        event["camera_id"], decision.event_id, time.time())
            except Exception as exc:  # noqa: BLE001
                self._record_error(None, "shutdown-submit", exc)
        abandoned = []
        try:
            abandoned = self.understanding.close(drain_timeout_s=45.0) or []
        except TypeError:
            self.understanding.close()
        for item in abandoned or ():
            event_id = item.get("event_id") if isinstance(item, dict) else None
            if not event_id:
                continue
            try:
                self.store.record_understanding_attempt(
                    "att:%s:abandoned" % (event_id,), event_id, "dropped",
                    detail="停机时仍未处理（算力不足或排队过长），本事件没有产出描述",
                    model_ref=self.understanding.model_ref)
            except Exception as exc:  # noqa: BLE001
                self._record_error(None, "abandoned-record", exc)
        with self._project_lock:
            self.store.close()
            self._closed = True
        return alive

    def latest_frame(self, camera_id):
        try:
            latest = self.frames.ring(camera_id).latest()
        except Exception:  # noqa: BLE001
            return None
        return None if latest is None else latest[1]

    def latest_frame_entry(self, camera_id):
        """最新一帧的 (observed_at, frame, frame_seq)；没有则 None。

        给预览编码缓存用：调用方要一个**稳定的帧身份**来避免重复编码，
        而 id(frame) 是对象地址（新对象每帧不同、旧地址还会被复用）。
        observed_at 对同一帧稳定，正好当身份。
        """
        try:
            return self.frames.ring(camera_id).latest_entry()
        except Exception:  # noqa: BLE001
            return None

    def snapshot(self):
        rows = []
        for camera in self.cameras:
            camera_id = camera.get("id") if isinstance(camera, dict) else None
            if not camera_id:
                continue
            has_frame = self.latest_frame(camera_id) is not None
            detector = self._detector_states.get(camera_id) or {}
            cap = detector.get("capability")
            base_hint = "在线（有画面）" if has_frame else "已连接但暂无画面"
            if cap == "detector_unavailable":
                base_hint += "；检测不可用：%s" % (
                    detector.get("detail") or "模型未就绪")
            elif cap == "monitor_only":
                base_hint += "；仅预览：未启用检测器"
            state_text = ("connecting" if not has_frame
                          else ("detector_unavailable"
                                if cap == "detector_unavailable" else "online"))
            rows.append({
                "camera": camera_id,
                "online": has_frame,
                "has_frame": has_frame,
                "frame_at": (self._frame_received_at.get(camera_id)
                             if has_frame else None),
                "hint": base_hint,
                "state": state_text,
                "capability": cap,
                "detector_issue": detector.get("issue"),
                "detector_detail": detector.get("detail"),
            })
        return {"cameras": rows}

    def material_retention_snapshot(self):
        retention = getattr(self, "material_retention", None)
        degraded = getattr(self, "_retention_degraded", None)
        stats = getattr(self, "_retention_stats", None)
        if retention is None:
            return {"enabled": False, "degraded": degraded,
                    "reason": degraded or "not_configured",
                    "stats": dict(stats) if isinstance(stats, dict) else None}
        try:
            live = retention.stats()
        except Exception:  # noqa: BLE001
            live = dict(stats) if isinstance(stats, dict) else None
        reasons = list((live or {}).get("degrade_reasons") or ())
        if degraded and degraded not in reasons:
            reasons.insert(0, degraded)
        return {"enabled": True, "degraded": degraded,
                "reason": reasons[0] if reasons else None,
                "degrade_reasons": reasons, "stats": live}

    def _detection_queue_depths(self):
        out = {c.get("id"): None for c in self.cameras if c.get("id")}
        for camera_id, state in list(self._detection_queues.items()):
            try:
                out[camera_id] = int(state["queue"].qsize())
            except Exception:  # noqa: BLE001
                out[camera_id] = None
        return out

    def _note_source_frame_records(self, records, camera_id):
        try:
            total = len(records or ())
        except TypeError:
            return
        legacy_n = sum(1 for rec in (records or ())
                       if rec.get("source_id_kind") == "legacy_time_v1")
        with self._lock:
            self._source_frame_records_total = int(
                getattr(self, "_source_frame_records_total", 0) or 0) + total
            if legacy_n:
                key = str(camera_id)
                self._legacy_time_fallbacks[key] = int(
                    self._legacy_time_fallbacks.get(key) or 0) + legacy_n

    def _legacy_time_ratio(self):
        total = int(getattr(self, "_source_frame_records_total", 0) or 0)
        if total <= 0:
            return None
        legacy = sum(int(v or 0) for v in self._legacy_time_fallbacks.values())
        return round(float(legacy) / float(total), 6)

    def status(self):
        with self._lock:
            errors = list(self._errors)
            error_count_total = self._error_count_total
            error_history_dropped = self._error_history_dropped
            maintenance = dict(self._maintenance)
        with self._project_lock:
            open_events = len(self.store.list_open_events()) if not self._closed else 0
            if not self._closed:
                maintenance["total_events"] = self.store.conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0]
        return {
            "cameras": len(self.cameras),
            "threads_alive": sum(1 for t in self._threads if t.is_alive()),
            "errors": errors,
            "error_count_total": error_count_total,
            "error_history_dropped": error_history_dropped,
            "unassociated_observations": self._unassociated,
            "recovered_open_events": self.recovered_open_events,
            "detection_dropped": self._detection_dropped,
            "detection_drops_unclaimed": dict(self._detection_drops),
            "periodic_observe_s": dict(self._periodic_observe_s),
            "periodic_observe_count": dict(self._periodic_observe_count),
            "frame_seq_book": {"|".join(k): len(v)
                               for k, v in self._frame_seq.items()},
            "read_seq_count": {"|".join(k): v
                               for k, v in self._read_seq.items()},
            "detection_queue_depth": self._detection_queue_depths(),
            "legacy_time_fallbacks": dict(self._legacy_time_fallbacks),
            "legacy_time_fallback_total": sum(
                int(v or 0) for v in self._legacy_time_fallbacks.values()),
            "source_frame_records_total": int(
                getattr(self, "_source_frame_records_total", 0) or 0),
            "legacy_time_fallback_ratio": self._legacy_time_ratio(),
            "learning": dict(self._learning_counters),
            "understanding": self.understanding.status(),
            "notify": (self.notifier.status()
                       if self.notifier is not None else None),
            "maintenance": maintenance,
            "retention_days": self.retention_snapshot(),
            "storage_usage": self.storage_usage_snapshot(),
            "material_retention": self.material_retention_snapshot(),
            "path_warnings": list(getattr(self, "path_warnings", ())),
            "closed": self._closed,
            "open_events": open_events,
        }

    def apply_runtime_settings(self, *, push_policy=None,
                               onset_frame_limit=None, policy=None,
                               desktop_notify=None, merge_gap_s=None,
                               quiesce_s=None, merge_mode=None,
                               understanding_enabled=None,
                               compaction_enabled=None,
                               incremental_enabled=None,
                               narrative_enabled=None):
        """热更新无需重启的运行参数：提醒策略、推理帧数档位、关注策略、桌面通知、事件归并窗、关闭理解、覆盖压缩与增量理解。"""
        applied = []
        with self._lock:
            if understanding_enabled is False \
                    and getattr(self, "understanding", None) is not None:
                worker = self.understanding
                worker.provider = None
                q = getattr(worker, "_queue", None)
                if q is not None:
                    lock = getattr(q, "_lock", None)
                    if lock is not None and hasattr(q, "_items"):
                        with lock:
                            q._items.clear()
                pending_lock = getattr(worker, "_pending_lock", None)
                pending = getattr(worker, "_pending", None)
                if pending_lock is not None and isinstance(pending, dict):
                    with pending_lock:
                        pending.clear()
                self.understanding_provider = None
                applied.append("understanding_enabled")
            if push_policy is not None:
                value = str(push_policy)
                if value in ("auto", "all", "objects", "rules"):
                    self.push_policy = value
                    applied.append("push_policy")
            if onset_frame_limit is not None:
                try:
                    limit = max(1, min(3, int(onset_frame_limit)))
                except (TypeError, ValueError):
                    limit = None
                if limit is not None and getattr(self, "understanding", None) is not None:
                    self.understanding.onset_frame_limit = limit
                    enh = getattr(self.understanding, "enhancement", None)
                    if enh is not None and getattr(enh, "budget", None) is not None:
                        enh.budget.max_frames = limit
                    applied.append("onset_frame_limit")
            if policy is not None and getattr(self, "understanding", None) is not None:
                db_path = getattr(getattr(self, "store", None), "path", None)
                built = _build_policy_config(
                    {"policy": dict(policy) if isinstance(policy, dict) else {}},
                    venue={"policy_defaults": "generic"},
                    event_db=db_path)
                self.understanding.policy = built
                applied.append("policy")
            if isinstance(desktop_notify, bool):
                if self.notifier is None and desktop_notify:
                    from .convergence_notify import ConvergenceNotifier
                    self.notifier = ConvergenceNotifier(
                        self.store.path,
                        {"push": self.push_policy, "desktop": True},
                        stop_event=self.stop_event)
                    if any(t.is_alive() for t in self._threads):
                        self.notifier.start()
                elif self.notifier is not None:
                    self.notifier.desktop_enabled = desktop_notify
                applied.append("desktop_notify")
            if (merge_gap_s is not None or quiesce_s is not None) \
                    and getattr(self, "projector", None) is not None:
                try:
                    mg = (float(merge_gap_s) if merge_gap_s is not None
                          else float(self.projector.merge_gap_s))
                    qs = (float(quiesce_s) if quiesce_s is not None
                          else max(float(self.projector.quiesce_s), mg + 30.0))
                except (TypeError, ValueError):
                    mg, qs = 0.0, 0.0
                if mg > 0 and qs >= mg:
                    self.projector.merge_gap_s = mg
                    self.projector.quiesce_s = qs
                    if merge_gap_s is not None:
                        applied.append("merge_gap_s")
                    if quiesce_s is not None:
                        applied.append("quiesce_s")
            if merge_mode is not None \
                    and getattr(self, "understanding", None) is not None:
                mode_val = str(merge_mode).strip().lower()
                if mode_val in ("auto", "rule", "off"):
                    self.understanding.merge_mode = mode_val
                    self.understanding.continuity_enabled = (mode_val != "off")
                    applied.append("merge_mode")
            if isinstance(compaction_enabled, bool) \
                    and getattr(self, "understanding", None) is not None:
                budget = getattr(self.understanding, "l1_budget", None)
                if compaction_enabled:
                    if budget is None:
                        from .slow_path import L1Budget
                        budget = L1Budget(
                            max_frames=int(getattr(
                                self.understanding, "onset_frame_limit", 3) or 3),
                            coverage_compaction=True)
                    else:
                        budget.coverage_compaction = True
                    self.understanding.l1_budget = budget
                elif budget is not None:
                    budget.coverage_compaction = False
                applied.append("compaction_enabled")
            if isinstance(incremental_enabled, bool):
                self.incremental_enabled = incremental_enabled
                if incremental_enabled:
                    if float(getattr(self, "incremental_min_interval_s", 0.0) or 0.0) <= 0:
                        self.incremental_min_interval_s = 10.0
                    if float(getattr(self, "incremental_max_wait_s", 0.0) or 0.0) <= 0:
                        self.incremental_max_wait_s = 60.0
                applied.append("incremental_enabled")
            if isinstance(narrative_enabled, bool) \
                    and getattr(self, "understanding", None) is not None:
                self.understanding.narrative_enabled = narrative_enabled
                applied.append("narrative_enabled")
        return applied

    def health_snapshot(self):
        return self.status()


if __name__ == "__main__":
    sys.exit(main())
