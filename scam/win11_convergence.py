"""win11_convergence.py —— Win11 收敛主链装配（设计 §4 / 砖 5）。

这条链只做一件事：把 VUS 变化观察变成统一事件，并把事件、证据和提醒落进
新事件库。它不启动旧 Monitor/event_facts，不启动 SemanticUpdater，也不启动
L2/L3/L4——旧理解链在本入口不可达。

约束：
- VUS 缺失或源码提交不符 → 拒绝启动新链（不回退 cv2 冒充 VUS 观察）；
- 新事件库独立文件，绝不与旧库双写；
- 关闭时只记 shutdown；异常遗留由下次启动 crash_recovery 收口；
- 事件、观察、提醒同一事务。
"""

from __future__ import annotations

import json
import math
import os
import queue
import threading
import time

from .detector_base import DEFAULT_PERSON_CLASSES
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
    """从 provider 取端点身份（仅云端有）；取不到返回 None。

    用途：L3 材料指纹里区分"同一模型名的不同端点"。换供应商/换域名时
    缓存条目必须失效，否则会把 A 家的结果当成 B 家的。
    只取 scheme+host+path（不含查询串与凭据）。
    """
    base = getattr(provider, "base", None)
    if not isinstance(base, str) or not base.strip():
        return None
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(base.strip())
    except Exception:  # noqa: BLE001
        return None
    if not parts.scheme or not parts.hostname:
        return None
    path = (parts.path or "").rstrip("/")
    return "%s://%s%s" % (parts.scheme, parts.hostname, path)


def _quality_at(observations, camera_id, run_id, stamp):
    """取某采样时刻观察载荷里的成像条件（第 64 轮）。

    只透传已知键；同一时刻多条观察取第一条带质量的（同帧成像条件，
    不做平均、不做合成）。没有就返回 None，让下游如实留空，
    不编造 day/normal。
    """
    if stamp is None:
        return None
    keys = ("luma", "brightness", "quality", "low_light",
            "ir_mode", "night")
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
            if int(round(float(observation.get("observed_at")) * 1000.0)) \
                    != target_ms:
                continue
        except (TypeError, ValueError):
            continue
        payload = observation.get("payload")
        if isinstance(payload, str):
            try:
                payload = __import__("json").loads(payload)
            except (TypeError, ValueError):
                continue
        if not isinstance(payload, dict):
            continue
        found = {key: payload[key] for key in keys if key in payload}
        if found:
            return found
    return None


class ConvergenceRuntime:
    """单进程 Win11 收敛运行时：每相机一个采集线程，唯一投影器写事件。"""

    def __init__(self, cameras, *, event_db, stop_event=None, merge_gap_s=10.0,
                 quiesce_s=30.0, adapter_factory=None, clock=time.time,
                 detection_factory=None, understanding_provider=None,
                 understanding_model_ref=None, notify_cfg=None,
                 onset_frame_limit=3,
                 narrative_enabled=False,
                 structured_prompt=False, policy=None,
                 enhancement=None,
                 recording_hook=None, habituation=None, bus=None,
                 recorders=None, maintenance_interval_s=60.0,
                 media_runs=None, event_retention=None,
                 incremental_cfg=None, retention_cfg=None):
        if not cameras:
            raise ConvergenceStartupError("没有可启动的相机")
        self.cameras = list(cameras)
        # 第 69 轮：周期性全画面观察的**每相机**周期（秒）；0/缺失=关闭。
        # 从场所档案相机配置读取，缺省不改既有行为。
        _periodic_cfg = {}
        for _cam in self.cameras:
            try:
                _v = float(_cam.get("periodic_observe_s") or 0)
            except (TypeError, ValueError):
                _v = 0.0
            if _v > 0:
                _periodic_cfg[str(_cam.get("id"))] = _v
        # 文件分析运行：camera_id -> {run_id, anchor, time_kind, path}。
        # 这些相机按媒体时钟推进、读完即收尾，不按墙钟闭合事件。
        self._media_runs = dict(media_runs or {})
        self.media_done = threading.Event()
        self._media_pending = set(self._media_runs)
        self.media_results = {}
        self.stop_event = stop_event or threading.Event()
        # 第 61 轮（C1）：长事件增量提交参数。**生产在这里真正读取**，
        # 由场所配置 l3.incremental 传入；不是写死在代码里的常量。
        #   enabled        是否开启（默认关，行为与既有版本一致）
        #   min_interval_s 两次增量之间的最小间隔（防抖）
        #   max_wait_s     最长更新等待：即使没有新转折也要更新一次
        #   turn_motion    运动转折判定阈值（标准化后的变化量）
        # 三个数值都由对照测试确定，这里只保证"能配置、能读到、有默认"。
        cfg_incremental = dict(incremental_cfg or {})
        self.incremental_enabled = bool(cfg_incremental.get("enabled", False))
        self.incremental_min_interval_s = float(
            cfg_incremental.get("min_interval_s") or 0.0)
        self.incremental_max_wait_s = float(
            cfg_incremental.get("max_wait_s") or 0.0)
        self.incremental_turn_motion = float(
            cfg_incremental.get("turn_motion") or 0.0)
        # 每事件：上次增量提交时刻、上次增量时的运动量、已提交次数
        self._incremental_state = {}
        # 第 61 轮（C2）：磁盘侧有界材料保留。上限由场所配置给（不写死），
        # 未配置时不启用（与既有行为一致），并由 stats 如实报 degraded。
        self._retention_stats = None
        self.material_retention = None
        _retention_cfg = dict(retention_cfg or {})
        # 第 63 轮：只给了 high_watermark、没给任何上限时，有界保留**不会生效**。
        # 校验层允许这种写法（水位本身合法），但运行时必须**如实降级**，
        # 不能既不生效又不报——那是用户在界面上完全看不出的静默降级。
        self._retention_degraded = None
        if _retention_cfg and not (_retention_cfg.get("max_bytes")
                                   or _retention_cfg.get("max_files")):
            self._retention_degraded = "no_limit_configured"
        if _retention_cfg and (_retention_cfg.get("max_bytes")
                               or _retention_cfg.get("max_files")):
            try:
                from .material_retention import MaterialRetention
                import os as _os
                self.material_retention = MaterialRetention(
                    _os.path.dirname(_os.path.abspath(event_db)),
                    max_bytes=_retention_cfg.get("max_bytes"),
                    max_files=_retention_cfg.get("max_files"),
                    high_watermark=float(
                        _retention_cfg.get("high_watermark") or 0.9))
            except Exception:  # noqa: BLE001
                self.material_retention = None
        self.store = EventStore(event_db)
        # 设计 §7：异常遗留的开放事件由下一次启动以 crash_recovery 收口。
        # 必须显式执行——崩溃后事件不会自行闭合，遗留 open 会污染状态。
        # 收口本运行时自己相机的遗留事件，以及没有在跑的文件分析/监视
        # 运行的其它相机；正在并行分析的文件事件不能被误关。
        own_cameras = [camera["id"] for camera in self.cameras]
        self.recovered_open_events = self.store.close_all_open(
            "crash_recovery", camera_ids=self._recoverable_cameras(
                own_cameras)) if self._has_open_events() else 0
        self.store.interrupt_stale_runs(own_cameras)
        self.projector = EventProjector(
            self.store, merge_gap_s=merge_gap_s, quiesce_s=quiesce_s)
        self._adapter_factory = adapter_factory or self._default_adapter
        self._clock = clock
        self._threads = []
        # 第 36 轮：主运行时之外、但属于本次值守的辅助线程（文件分析）。
        # 停机时必须一并有界等待，并在超时时如实列进 threads_alive。
        self._aux_threads = []
        self.aux_stop_timeout_s = 30.0
        self._errors = []
        self._lock = threading.Lock()
        # EventProjector 是唯一写入者，但多相机线程会并发调用；投影与提醒
        # 必须串行，不能让同一 SQLite 连接上的事务互相覆盖。
        # 批量投影失败时会在锁内回退到逐条路径，必须可重入，否则自锁。
        self._project_lock = threading.RLock()
        # 用户反馈学习：静默中的事件暂存起始帧，解除静默时补投理解。
        self._quiet_pending = {}
        self._learning_counters = {"quiet": 0, "unquiet": 0, "labelled": 0,
                                   "object_pushed": 0}
        self.feedback_ttl_s = 14 * 24 * 3600
        # 推送分级（只影响外部出口，工作台永远看得到全部事件）：
        #   all     —— 每次画面变化都推送（旧行为）；
        #   objects —— 纯画面变化只记录，检出对象才推送；
        #   rules   —— 只推送管理员规则升级；
        #   auto    —— 该相机有检测器时按 objects，否则按 all。
        self.push_policy = str((notify_cfg or {}).get("push") or "auto")
        self._camera_detects = {}
        self._awaiting_object = set()
        # SSE 通知总线（可选）：事件变化时推送，不承载真值。
        self.bus = None
        self._closed = False
        self._last_tick = 0.0
        # 检测异步队列：每相机一个有界队列 + 专用线程（快系统绝不等模型）。
        self.DETECTION_QUEUE_SIZE = 2
        self._detection_queues = {}
        self._detection_dropped = 0
        # 每相机待认领的检测丢弃数（第 63 轮）。提交理解时认领并写进
        # 该事件的账目 gaps，避免只留一个进程级数字。
        self._detection_drops = {}
        # 每相机因门控跳过的检测次数（第 63 轮，慢变化/小目标的覆盖证据）。
        self._gated_skips = {}
        # 门控检测：记录每相机上次检测时刻，用于无变化时跳过检测。
        self._last_detect_at = {}
        self._gated_detections = 0
        # 第 69 轮（条线 D）：不依赖运动的**周期性全画面观察**机会。
        # 设计 §L1 明确要求"保留不依赖运动的全画面观察机会"；
        # 此前 _should_detect 只在"从未检测"或"本帧有变化/运动"时运行，
        # 那是调度策略、不是该能力。这里补上按秒计的强制复检。
        # 默认 0 = 关闭（不改变既有行为）；由场所档案 periodic_observe_s 配置。
        self._periodic_observe_s = dict(_periodic_cfg)
        # 第 72 轮（条线 D）：采集序号台账改成 **序号 -> 采样时刻** 的方向。
        # 第 69/70 轮是"采样时刻 -> 序号"——那让时间继续当键：同毫秒两帧
        # 会互相覆盖，且读库的人无法区分"按序号查"与"按时间查"。
        # 现在键是采集序号本身（采集侧给出、与时间无关），时间只作为该
        # 序号的**附属属性**存着，供审计与异常排查，不参与任何匹配。
        self._frame_seq = {}
        # 第 70 轮（条线 D）：**读帧顺序**计数器（相机 -> 已读帧数）。
        # 适配器自带采集序号（VusObservationAdapter.last_frame_seq）时以它为准；
        # 适配器不提供时（合成/测试适配器）按读帧顺序在此分配——顺序来自
        # "第几次读帧"，**不是**从采样时刻算出来的。两者都不改变"时间不承担
        # 唯一性"这一条：序号在采集侧产生，落库侧只搬运。
        self._read_seq = {}
        self._periodic_observe_count = {}
        # 第 73 轮（条线 D）：**v1 时间回退计数**。
        # 没有序号的帧仍要保留一条可见身份（source_id_kind 标
        # legacy_time_v1），但"还剩多少帧在靠时间"必须可读。
        # 按相机累计，并记录已交付给理解队列的源帧记录总数，便于算比率。
        # 计数只在运行时内存里，不落事件库（它描述现场，不描述证据）。
        self._legacy_time_fallbacks = {}
        self._source_frame_records_total = 0
        # 前后帧缓存：事件开启取变化前一帧，闭合取结束帧（缺帧不伪造）。
        from .frame_ring import RingBook
        self.frames = RingBook(capacity=6)
        # 峰值代表帧：事件期间变化强度最大的那一帧。方案要求中帧（peak），
        # 只用前帧+当前帧会漏掉动作最剧烈的瞬间。
        self._peak = {}
        self._peak_lock = threading.Lock()
        # 第 74 轮（条线 C）：**最近一次真的检到对象框的帧**（按相机）。
        #
        # 为什么需要它：p73 只修了关闭提交流程（stream_end 放行），但关闭时
        # 拿的两张图是「峰值帧 + 结束帧」——峰值帧按变化强度选、结束帧是环里
        # 最新帧，两者都可能**没有已确认对象观察**（p73 实测 seq=36 就没有）。
        # 于是事件过程中 100 多条有框观察仍然进不了理解，L2 只在关闭那一次侥幸
        # 拿到 6 个框。这里在读帧线程把「这一帧确实检出了框」记下来，关闭时
        # 优先用它，让**过程中有框的帧**真正进入 L2/L3 源帧。
        #
        # 只记录事实（该帧当时检到了 N 个对象框），不做任何语义推断；
        # 条目与峰值帧同形：(strength, frame, observed_at, capture_seq)，
        # 其中 strength 改记该帧的框数，便于读库/状态核对。
        self._last_boxed = {}
        self._last_boxed_lock = threading.Lock()
        self._detection_factory = detection_factory
        # 第 47 轮：逐相机检测装配结果（能力 + 固定 issue code）。
        # 装配失败不再静默成"正常启动但始终空检测"——这里留真值，
        # 由 snapshot() 输出给工作台。
        self._detector_states = {}
        # 基线注意力：只用于排序，缓存避免每次提交都重算历史统计。
        self._attention_cache = {}
        self._attention_last = {"level": "unknown", "priority": 0}
        self._unassociated = 0
        # 唯一理解调度器：provider 缺失时仍存在但不启动，submit 直接计数降级。
        from .understanding_worker import UnderstandingWorker
        self.understanding = UnderstandingWorker(
            self.store.path, understanding_provider,
            model_ref=understanding_model_ref, stop_event=self.stop_event,
            onset_frame_limit=onset_frame_limit,
            narrative_enabled=narrative_enabled,
            structured_prompt=structured_prompt, policy=policy)
        # 共享同一事件库连接：停机阶段另开连接容易与主库冲突，
        # 导致"停机丢弃"这类记录写不进去。
        self.understanding.store = self.store
        # 第 64 轮：把材料保留的降级状态交给 worker，让它写进描述
        # （layers.material_retention_degraded）。只停在运行时对象上，
        # 界面上完全看不见上限从未生效。
        if self._retention_degraded:
            self.understanding.retention_degraded = self._retention_degraded
            # 第 65 轮：降级原因也要能被**事件账目**认领（不只在描述 layers 里）。
            # worker 每次处理事件时把它记成该事件的 gap，任务书要求的
            # "写入事件账目 或 真正出现在 status()/snapshot()"两条都做到。
            self.understanding.retention_degraded_gap = (
                self._retention_degraded)
        # L3 缓存键的端点身份：云端换供应商时不能让旧条目沿用。
        # 本地后端没有端点，保持 None（键稳定）。
        self.understanding.endpoint_ref = _endpoint_ref_of(
            understanding_provider)
        # 增强流水线默认 None：赎回必须经证据门禁，不默认开启。
        self.understanding.enhancement = enhancement
        # 文件分析要完整：理解队列满时等待而不丢弃、不节流。
        self.understanding.block_when_full = bool(self._media_runs)
        # 推送分级为 rules 时，模型的“建议关注”只进工作台。
        self.understanding.attention_quiet = (
            lambda camera_id: camera_id is not None
            and self._effective_push_policy(camera_id) == "rules")
        # 录像引用钩子：事件闭合时登记它在分段录像里的位置（不另切片）。
        self.recording_hook = recording_hook
        # 分段录像进程（可选）：由运行时统一启停、跨日轮换与保留清理。
        self.recorders = list(recorders or [])
        # 没开录像的相机按天数清理事件：camera_id -> 保留天数（0=不清理）。
        # 开了录像的相机由录像保留口径统一清理，不在这里重复。
        recorded = {getattr(r, "camera_id", None) for r in self.recorders}
        self.event_retention = {
            cid: float(days) for cid, days in (event_retention or {}).items()
            if days and float(days) > 0 and cid not in recorded}
        self._effective_retention = {cid: float(days)
                                     for cid, days in (event_retention or {}).items()}
        self._effective_retention.update({r.camera_id: float(r.retention_days)
                                          for r in self.recorders})
        self.maintenance_interval_s = float(maintenance_interval_s)
        from .platform import collect_path_length_warnings
        data_dir = os.path.dirname(os.path.abspath(str(self.store.path)))
        rec_roots = [
            os.path.dirname(os.path.abspath(str(r.storage_root)))
            for r in self.recorders if getattr(r, "storage_root", None)
        ]
        self.path_warnings = collect_path_length_warnings(
            data_dir=data_dir,
            recording_root=rec_roots[0] if rec_roots else None,
        )
        for warning in self.path_warnings:
            print("[convergence] 路径长度提示：" + warning)
        self._maintenance = {"runs": 0, "segments_removed": 0,
                             "events_removed": 0, "files_removed": 0,
                             "last_error": None,
                             "path_warnings": list(self.path_warnings)}
        self._maintenance_serial = threading.RLock()
        self._cleanup_clock = (self._clock(), time.monotonic())
        self._cleanup_approved = None
        self._cleanup_pending = None
        from .storage_safety import StorageUsageCache
        self._storage_usage = StorageUsageCache(data_dir)
        # 习惯化缓存：与工作台共享同一实例，确认后即可命中。
        self.habituation = habituation
        if habituation is not None:
            self.understanding.habituation = habituation
        # 同一总线同时喂给事件投影与理解链：前端一次订阅看到两类变化。
        self.bus = bus
        if bus is not None:
            self.understanding.bus = bus
        self.notifier = None
        if notify_cfg:
            from .convergence_notify import ConvergenceNotifier
            self.notifier = ConvergenceNotifier(
                self.store.path, notify_cfg, stop_event=self.stop_event)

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
        # 旧运行时在相机线程里显式 open 后才 read；收敛链同样必须先 open，
        # 否则 CameraSource._src 为 None，read 会 AttributeError。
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
        # 先同步构造全部适配器：VUS 合同不符必须在任何线程/相机启动前失败。
        adapters = []
        for camera in self.cameras:
            try:
                adapters.append((camera, self._adapter_factory(camera)))
            except VusContractError as exc:
                # 只关闭，不删除。事件库是用户数据：启动失败不该销毁历史
                # 记录——合同不符是配置/版本问题，删库既救不回本次启动，
                # 又让用户永久失去已录事件，且无法事后取证。
                # 需要重来时由用户显式清理（设置里的存储清理）。
                self.store.close()
                raise ConvergenceStartupError(
                    "VUS 观察源合同不符，拒绝启动收敛主链：%s" % (exc,)) from exc
        # 分段录像先于采集启动：切片需要事件窗口内的分段文件，晚起就缺料。
        # 失败只降级——录像不可用不影响事件与理解。
        for recorder in self.recorders:
            try:
                recorder.start()
            except Exception as exc:  # noqa: BLE001
                print("[convergence] 分段录像未启动（%s）：%s"
                      % (getattr(recorder, "camera_id", "?"),
                         type(exc).__name__))
        self.understanding.start()
        storage_thread = threading.Thread(target=self._storage_usage.run,
            args=(self.stop_event,), name='storage-usage', daemon=True)
        storage_thread.start()
        self._threads.append(storage_thread)
        if self.notifier is not None:
            self.notifier.start()
        if self.recorders or self.event_retention:
            thread = threading.Thread(target=self._maintenance_loop,
                                      name="convergence-maintenance",
                                      daemon=True)
            thread.start()
            self._threads.append(thread)
        for camera, adapter in adapters:
            detection = (self._detection_factory(camera)
                         if self._detection_factory is not None else None)
            self._camera_detects[camera["id"]] = (
                detection is not None
                and getattr(detection, "detector", None) is not None)
            # 第 47 轮：把装配结果记进逐相机状态，snapshot() 会输出给
            # 工作台。单相机失败只影响它自己，其他相机照常。
            plan = getattr(detection, "detector_plan", None)
            if plan is not None:
                self._detector_states[camera["id"]] = plan.as_dict()
            elif detection is None or getattr(detection, "detector",
                                               None) is None:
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
        """静默闭合：VUS 静止画面不持续产出观察，只靠 observe 会永远 open。"""
        now = self._clock()
        if now - self._last_tick < 1.0:
            return
        self._last_tick = now
        try:
            # 只按墙钟闭合本运行时的实时相机；文件分析相机按媒体时钟各自闭合，
            # 别的进程（如并行的文件分析）的事件也不归这里管。闭合时补投的
            # 结束帧必须来自事件所属相机。
            for live_id in self._live_camera_ids():
                with self._project_lock:
                    decisions = self.projector.tick(now, camera_id=live_id)
                # tick 也会闭合事件；闭合时同样要补投结束后帧，否则“后帧
                # 理解”只在有新观察时发生，静默闭合的事件永远拿不到后帧。
                for decision in decisions or ():
                    if decision.action == "closed":
                        self._submit_understanding_on_close(
                            live_id, decision.event_id, now)
                # 停留/心跳按已流逝时间推进（不重跑检测）：静止对象没有
                # 变化帧，规则与心跳只能在这里到点结算。
                self._presence_tick(live_id, now)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": camera_id, "stage": "tick",
                    "error": type(exc).__name__})

    def _live_camera_ids(self):
        return [camera["id"] for camera in self.cameras
                if camera["id"] not in self._media_runs]

    def _media_tick(self, camera_id, media_now):
        """文件分析：用媒体时间推进静默闭合与停留/心跳（只看本相机）。"""
        # Earlier change frames must settle presence before time advances.
        self._drain_detection(camera_id)
        with self._project_lock:
            decisions = self.projector.tick(media_now, camera_id=camera_id)
        for decision in decisions or ():
            if decision.action == "closed":
                self._submit_understanding_on_close(
                    camera_id, decision.event_id, media_now)
        # 与实时同构：静止对象的停留规则与心跳观察按媒体时间推进。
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
                except Exception as exc:  # 适配器异常不得杀死唯一主链
                    with self._lock:
                        self._errors.append({
                            "camera": camera_id,
                            "stage": "observe",
                            "error": type(exc).__name__})
                    self.stop_event.wait(0.5)
                    continue
                if not ok:
                    if media is not None and getattr(adapter, "exhausted",
                                                     False):
                        completed = True
                        break           # 文件读完：分析结束，不回绕
                    self.stop_event.wait(0.5)
                    continue
                # 同一帧的多条观察合并为一个事务提交：减少 84 次串行 commit
                # 造成的落库排队；异常仍逐条隔离，不整批回滚事件语义。
                # 前帧必须在 push 当前帧**之前**取出：事件建立时当前帧
                # 已在环里，before() 只能拿到更早的帧；若先 push 再取，
                # 环里只有当前帧 → 前帧永远缺失（已实测 frames=1）。
                previous_frame = None
                if mapped_ts is not None:
                    prior = self.frames.ring(camera_id).before(mapped_ts)
                    if prior is not None and prior[1] is not None:
                        previous_frame = prior[1]
                # 第 70 轮：采集序号随帧入环。它由适配器在**读帧时**分配
                # （VusObservationAdapter.last_frame_seq），这里只搬运，
                # 绝不在落库侧按采样时刻补算——那等于时间仍承担唯一性。
                capture_seq = getattr(adapter, "last_frame_seq", None)
                if capture_seq is None:
                    with self._lock:
                        key = (str(camera_id), str(getattr(
                            adapter, "run_id", None)))
                        capture_seq = self._read_seq.get(key, 0)
                        self._read_seq[key] = capture_seq + 1
                if frame is not None and mapped_ts is not None:
                    # 第 70 轮：在**读帧当下**把 (相机, 运行批次, 采样时刻) →
                    # 采集序号登记进有界台账。理解是异步的，等它提交时帧环
                    # 早已滚过这些帧；如果那时才去环里查，序号就查不到了
                    # （实测 5 个源帧只剩 0 个带 v2）。台账只做"搬运"，
                    # 序号仍然是采集时分配的。
                    self._remember_frame_seq(
                        camera_id, getattr(adapter, "run_id", None),
                        mapped_ts, capture_seq)
                    self.frames.ring(camera_id).push(
                        frame, mapped_ts, frame_seq=capture_seq)
                if observations:
                    # 用投影结果判断"这一帧之前事件是否已存在"，避免每帧
                    # 额外查库（逐帧查库会拖慢读帧线程）。
                    decisions = self._project_batch(
                        observations, frame, previous_frame=previous_frame,
                        capture_seq=capture_seq)
                    # 只在事件已存在时记录峰值：触发帧本身不是动作最
                    # 剧烈的瞬间，把它也记成峰值会让开场阶段重复带帧。
                    opened_now = bool(decisions and any(
                        getattr(d, "action", None) == "opened"
                        for d in decisions))
                    if not opened_now:
                        # 第 71 轮：峰值帧连同它的**采集序号**一起存，
                        # 关闭阶段取峰值帧时不必再按采样时间回查台账。
                        self._track_peak(camera_id, frame, mapped_ts,
                                         observations,
                                         capture_seq=capture_seq)
                if detection is not None and frame is not None:
                    # 快系统绝不等模型：检测通过有界队列异步执行，读帧线程
                    # 只做非阻塞投递；队列满时丢旧保新并计数（不阻塞采集）。
                    # 门控触发：没有变化观察时**不跑检测**。实测逐帧检测
                    # 只有 18.5fps，而灰度门控 5584fps；无变化帧上的检测
                    # 是纯浪费（对象位置不会变）。
                    if self._should_detect(observations, mapped_ts,
                                           camera_id):
                        self._submit_detection(camera_id, adapter,
                                               detection, frame,
                                               mapped_ts,
                                               observations or [None],
                                               block=media is not None,
                                               capture_seq=capture_seq)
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
                    continue            # 分析模式尽快读，不额外等待
                # 测试/合成适配器一次性给出批次后应能回到“无新帧”状态；
                # 真实适配器由 source.read 自身阻塞节流，这里不额外 sleep。
                if not observations:
                    self.stop_event.wait(0.01)
        finally:
            if media is not None:
                try:
                    self._finish_media(camera_id, media, frames,
                                       last_media_ts, completed)
                except Exception as exc:  # noqa: BLE001
                    with self._lock:
                        self._errors.append({
                            "camera": camera_id, "stage": "analyze-finish",
                            "error": type(exc).__name__})
                    self._mark_media_done(camera_id, {"state": "error"})
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _media_progress(self, media, media_now, frames):
        try:
            with self._project_lock:
                self.store.update_run_progress(
                    media["run_id"],
                    watermark_offset_s=max(0.0, media_now - media["anchor"]),
                    frames=frames)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._errors.append({"camera": None, "stage": "run-progress",
                                     "error": type(exc).__name__})

    def _finish_media(self, camera_id, media, frames, last_media_now,
                      completed):
        """文件读完：等检测做完 → 闭合本次运行的事件 → 等理解做完 → 记完成。

        中途停止（未读完）记为 interrupted：重跑同一文件时沿用同一时间锚点，
        已落库的观察按身份去重。
        """
        self._drain_detection(camera_id)
        with self._project_lock:
            decisions = self.projector.end_run(camera_id, media["run_id"])
        close_at = (last_media_now if last_media_now is not None
                    else media["anchor"])
        for decision in decisions or ():
            if decision.action == "closed":
                # 第 73 轮：流已读完 —— 允许「最新帧 == t_last」被当成结束后帧。
                self._submit_understanding_on_close(
                    camera_id, decision.event_id, close_at,
                    stream_end=True)
        idle = self.understanding.wait_idle() if completed else False
        state = "completed" if completed and idle else "interrupted"
        with self._project_lock:
            if last_media_now is not None:
                self.store.update_run_progress(
                    media["run_id"],
                    watermark_offset_s=max(0.0,
                                           last_media_now - media["anchor"]),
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
        """门控：只有画面确实发生变化时才跑检测（首帧除外）。

        依据：实测逐帧神经网络检测只有 18.5fps，而灰度帧差门控可达
        5584fps。无变化的帧上重复检测是纯浪费——对象不会凭空移动。

        快系统只按变化过滤（用户定的设计，2026-11-14）：
        - 从未检测过 → 检测一次（建立对象基线）；
        - 本帧有任何变化/运动观察 → 检测；
        - 其余一律不检测。没有变化就没有检测，也不向慢系统送任何东西。

        周期性全画面观察（第 69 轮补、第 70 轮改口径）：对象静止时"还在原处"
        由跟踪状态按已流逝时间推定（CameraDetection.presence_tick，不重跑
        检测）；对象离开必然产生像素变化 → 观察变化帧时检测自然跟上。
        **但慢变化/小目标/远处烟雾可能长时间不产生变化观察**，纯变化门控
        会让"独立的全画面观察"永远没有机会。因此另有按相机配置的
        `periodic_observe_s`：>0 时每满一个周期给检测一次机会（默认 0=关闭，
        不改变既有行为）。它只是**机会**，不伪造任何观察；时钟倒退不触发。
        环境基线状态不参与检测门控（基线按自身节奏另行建立）。
        """
        with self._lock:
            last = self._last_detect_at.get(camera_id)
            period_s = float(self._periodic_observe_s.get(camera_id) or 0)
        if last is None or observations:
            with self._lock:
                self._last_detect_at[camera_id] = mapped_ts
            return True
        # 第 69 轮：周期性全画面观察（不依赖运动）。
        # 为什么需要它：慢变化、小目标、远处烟雾这类场景可能长时间不产生
        # 变化观察，纯变化门控会让"独立的全画面观察"永远没有机会。
        # 这是**机会**不是结论：只是给检测一次运行机会，不伪造任何观察。
        if period_s > 0 and last is not None and mapped_ts is not None:
            try:
                elapsed = float(mapped_ts) - float(last)
            except (TypeError, ValueError):
                elapsed = 0.0
            # 时钟倒退时不触发（否则会把回绕误当"很久没检测"）。
            if elapsed >= period_s:
                with self._lock:
                    self._last_detect_at[camera_id] = mapped_ts
                    self._periodic_observe_count[camera_id] = (
                        self._periodic_observe_count.get(camera_id) or 0) + 1
                return True
        with self._lock:
            self._gated_detections = getattr(
                self, "_gated_detections", 0) + 1
            # 第 63 轮：门控跳过也要按相机记数，供事件账目认领。
            # 看不见风险在于：静物长时间不检测时，事件历史看不出
            # "这段时间没有新检测证据"，正是慢变化/小目标最易漏的情形。
            self._gated_skips[camera_id] = (
                self._gated_skips.get(camera_id) or 0) + 1
        return False

    def _submit_detection(self, camera_id, adapter, detection, frame,
                          mapped_ts, observations, *, block=False,
                          capture_seq=None):
        """投递检测任务。实时：非阻塞，满则丢旧保新，绝不阻塞相机线程；
        文件分析（block=True）：等出空位，不丢帧。

        capture_seq（第 70 轮）：该帧的采集序号，随检测任务一起送下去，
        对象观察才能带上真正的 v2 源帧身份。
        """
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
                state["queue"].get_nowait()      # 丢最旧
            except queue.Empty:
                pass
            try:
                state["queue"].put_nowait(item)
            except queue.Full:
                pass
            with self._lock:
                self._detection_dropped += 1
                # 第 63 轮：丢弃必须能在**事件作用域**可见。
                # 只进程级计数（snapshot 里一个数字）是"静默覆盖受损"：
                # 事件历史看起来完好，事后无从知道那段时间漏了检测。
                # 这里按相机记下待认领的丢弃，提交理解时记进该事件账目。
                self._detection_drops[camera_id] = (
                    self._detection_drops.get(camera_id) or 0) + 1

    def _detection_worker(self, camera_id, state):
        while not self.stop_event.is_set():
            try:
                frame, mapped_ts, observations, capture_seq =                     state["queue"].get(timeout=0.5)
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
        """等该相机已投递的检测全部做完（文件分析收尾用）。"""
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
        """检测附加观察 + 区域规则裁决；对象与规则都不创建事件。

        capture_seq 透传采集序号（第 70 轮），对象观察据此获得 v2 源帧身份。
        """
        if mapped_ts is None:
            return
        run_id = getattr(adapter, "run_id", None)
        if not run_id:
            return
        media = self._media_runs.get(camera_id)
        time_kwargs = {}
        if media is not None:
            time_kwargs = {"time_kind": media["time_kind"],
                           "media_offset_s": max(
                               0.0, float(mapped_ts) - float(media["anchor"]))}
        try:
            regions = []
            for observation in observations or ():
                payload = getattr(observation, "payload", {})
                if isinstance(payload, str):
                    payload = json.loads(payload)
                size = payload.get("fast_size")
                boxes = payload.get("boxes")
                if not size or not boxes:
                    regions = None
                    break
                for box in boxes:
                    x, y, w, h = box.get("bbox") if isinstance(box, dict) else box
                    regions.append((x / size[1], y / size[0],
                                    w / size[1], h / size[0]))
            if observations:
                time_kwargs["change_regions"] = regions
            object_observations, decisions = detection.step(
                frame, mapped_ts * 1000.0, run_id,
                capture_seq=capture_seq, **time_kwargs)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": camera_id, "stage": "detect",
                    "error": type(exc).__name__})
            return
        self._handle_detection_outputs(camera_id, adapter,
                                       object_observations, decisions,
                                       frame=frame)
        self._sync_candidate_hints(camera_id, detection, run_id,
                                   mapped_ts, time_kwargs)

    def _sync_candidate_hints(self, camera_id, detection, run_id, now,
                              time_kwargs):
        """Persist local candidate lifecycle outside the formal projector."""
        if not hasattr(detection, "due_hints"):
            return
        try:
            transitions = detection.candidate_transitions()
            hints = detection.due_hints(float(now) * 1000.0, run_id,
                                        time_kind=time_kwargs.get(
                                            "time_kind", "host_receive"),
                                        media_offset_s=time_kwargs.get(
                                            "media_offset_s"))
            with self._project_lock:
                event = self.store.get_open_event(camera_id)
                for change in transitions:
                    if change["status"] == "confirmed_followup" and event \
                            and event["run_id"] == run_id:
                        change["confirmed_event_id"] = event["event_id"]
                    self.store.transition_candidate_hints(**change)
                for hint in hints:
                    self.store.add_candidate_hint(hint)
        except Exception as exc:
            with self._lock:
                self._errors.append({"camera": camera_id,
                                     "stage": "candidate_hint",
                                     "error": type(exc).__name__})

    def _presence_tick(self, camera_id, now):
        """变化门控下的停留/心跳推进：不跑检测，按跟踪状态结算规则。

        静止对象不再有周期性检测；停留时长与"对象还在"的心跳观察由
        CameraDetection.presence_tick 用已流逝时间结算（见 2026-11-14
        设计：对象保持在场，直到它的区域出现变化且检测不再找到它）。
        """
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
            time_kwargs = {"time_kind": media["time_kind"],
                           "media_offset_s": max(
                               0.0, float(now) - float(media["anchor"]))}
        # 第 71 轮：在场补写继承**最近一次采集帧**的采集序号（不是按时间
        # 新编一个）。用环里最新帧的真实序号；环里没有就如实为 None。
        _latest = self.frames.ring(camera_id).latest_entry()
        _presence_seq = _latest[2] if _latest is not None else None
        try:
            object_observations, decisions = detection.presence_tick(
                float(now) * 1000.0, run_id, capture_seq=_presence_seq,
                **time_kwargs)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": camera_id, "stage": "presence",
                    "error": type(exc).__name__})
            return
        self._handle_detection_outputs(camera_id, adapter,
                                       object_observations, decisions,
                                       frame=None)
        self._sync_candidate_hints(camera_id, detection, run_id, now,
                                   time_kwargs)

    def _handle_detection_outputs(self, camera_id, adapter,
                                  object_observations, decisions, *,
                                  frame=None):
        """对象观察挂接 + 规则裁决落库（检测步进与在场推进共用出口）。"""
        for observation in object_observations:
            try:
                with self._project_lock:
                    decision = self.projector.attach_observation(observation)
                    if decision.action == "unassociated":
                        with self._lock:
                            self._unassociated += 1
            except Exception as exc:
                with self._lock:
                    self._errors.append({
                        "camera": camera_id, "stage": "attach",
                        "error": type(exc).__name__})
        if object_observations:
            # 第 74 轮（条线 C）：这一帧**确实检出了对象框**——记下来，
            # 关闭阶段优先用它作为源帧（过程中有框的帧必须进得了理解，
            # 否则 L2 只能在关闭那一次侥幸拿到框）。
            _boxed_frames = [o for o in object_observations
                             if self._observation_has_boxes(o)]
            if _boxed_frames:
                _at = getattr(_boxed_frames[0], "observed_at", None)
                _seq = None
                for _obs in _boxed_frames:
                    _payload = getattr(_obs, "payload", None) or {}
                    if isinstance(_payload, str):
                        try:
                            _payload = json.loads(_payload)
                        except ValueError:
                            _payload = {}
                    if isinstance(_payload, dict) and \
                            _payload.get("frame_seq") is not None:
                        _seq = _payload.get("frame_seq")
                        break
                # 第 77 轮：像素框一并记住（兜底帧追加成源帧后 worker 取不到
                # 这些观察，框必须随兜底路径走，否则落库 n_boxes=0）。
                _bx, _lb, _cf = self._pixel_boxes_for_frame(
                    frame, _boxed_frames)
                self._remember_boxed_frame(camera_id, frame, _at, _seq,
                                           len(_boxed_frames),
                                           boxes_px=_bx, labels=_lb,
                                           confidences=_cf)
            lifted = self._recheck_quiet(camera_id, object_observations,
                                         frame)
            try:
                if lifted is None and not self._misreport_quiet(camera_id):
                    self._push_object_arrival(camera_id,
                                              object_observations)
                elif lifted:
                    # 解除误报静默的那条提醒已包含新对象，不再重复推送。
                    with self._project_lock:
                        event = self.store.get_open_event(camera_id)
                    if event is not None:
                        with self._lock:
                            self._awaiting_object.discard(event["event_id"])
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append({"camera": camera_id,
                                         "stage": "object-push",
                                         "error": type(exc).__name__})
        for decision in decisions:
            try:
                with self._project_lock:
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
                        # 规则升级通知：独立于事实提醒；不修改事件边界。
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
            except Exception as exc:
                with self._lock:
                    self._errors.append({
                        "camera": camera_id, "stage": "rule",
                        "error": type(exc).__name__})

    def _track_peak(self, camera_id, frame, observed_at, observations,
                    *, capture_seq=None):
        """记录事件期间变化最强的帧（峰值代表帧）。

        强度取观察里的 motion_ratio；没有该字段按零处理，
        不猜强度、不伪造代表帧。

        第 71 轮：同时保存该帧的**采集序号**（v2 身份的一部分）。
        峰值帧是从读帧线程直接捕获的，序号在那一刻已经分配，
        不需要事后按采样时间回查（时间不该再承担身份）。
        """
        if frame is None or observed_at is None:
            return
        strength = 0.0
        for observation in observations or ():
            payload = getattr(observation, "payload", None)
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = None
            if isinstance(payload, dict):
                try:
                    strength = max(strength,
                                   float(payload.get("motion_ratio") or 0.0))
                except (TypeError, ValueError):
                    continue
        with self._peak_lock:
            current = self._peak.get(camera_id)
            if current is None or strength > current[0]:
                # 条目： (strength, frame, observed_at, capture_seq)
                self._peak[camera_id] = (strength, frame, observed_at,
                                         capture_seq)

    @staticmethod
    def _observation_has_boxes(observation):
        """这条对象观察是否带可读的框（第 74 轮）。读不出就当没有。"""
        payload = getattr(observation, "payload", None)
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                return False
        if not isinstance(payload, dict):
            return False
        boxes = payload.get("boxes")
        if isinstance(boxes, (list, tuple)) and boxes:
            return True
        return bool(payload.get("bbox"))

    @staticmethod
    def _pixel_boxes_for_frame(frame, object_observations):
        """把这一帧的对象观察转成**像素框**（第 77 轮，条线 C）。

        为什么必须在这里算：`_source_frame_records` 刻意不预置 boxes（框由
        worker 在 handoff 阶段按观察取）。但兜底帧是被**追加**进来的，它的
        观察往往不在本事件已关联的观察里，worker 取不到 → 落库 n_boxes=0、
        boxes_px 为空 → L2 仍 skipped_insufficient_input。p76 的 B 库 v3 就
        是这个形状：boxed_source=incremental 但框是空的。

        纪律：只做归一化→像素的换算与「同一 object_ref 取最高置信度」的去重，
        不新增任何判定；取不到帧尺寸或框非法就返回空（如实为空，不猜）。
        """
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
            payload = getattr(observation, "payload", None)
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    continue
            if not isinstance(payload, dict):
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
            # 归一化 [x,y,w,h] -> 像素 [x1,y1,x2,y2]（与 worker 同一口径）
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
        """记下「这一帧真的检出了对象框」（第 74 轮，条线 C）。

        只在 n_boxes>0 时写入；没有框的帧不会覆盖掉上一个有框帧——那正是
        关闭时需要的「过程中有框的帧」。条目与峰值帧同形，strength 位改记
        框数，读库时可直接看出这一帧当时检到几个对象。
        """
        try:
            count = int(n_boxes or 0)
        except (TypeError, ValueError):
            return
        if frame is None or observed_at is None or count <= 0:
            return
        # 第 77 轮：把**像素框**一起记住。兜底帧被追加进源帧时 worker 往往
        # 已经取不到它的观察（不在本事件关联观察里），所以框必须现在就带上；
        # 否则落库 n_boxes=0，L2 仍用不了这一帧。
        _boxes = tuple(boxes_px or ())
        _labels = tuple(labels or ())
        _confs = tuple(confidences or ())
        if _boxes and len(_labels) != len(_boxes):
            # 框与标签不等长就不带框（宁可为空，也不把错配的数据当证据）
            _boxes = ()
            _labels = ()
            _confs = ()
        with self._last_boxed_lock:
            self._last_boxed[camera_id] = (count, frame, observed_at,
                                           capture_seq, _boxes, _labels,
                                           _confs)

    def _take_last_boxed(self, camera_id):
        """取出并清空该相机「最近一次有框的帧」；没有则 None（不伪造）。

        返回 (n_boxes, frame, observed_at, capture_seq)。
        """
        with self._last_boxed_lock:
            entry = self._last_boxed.pop(camera_id, None)
        if entry is None:
            return None
        if len(entry) >= 4:
            return entry
        return (entry[0], entry[1], entry[2], None)

    def _peek_last_boxed_entry(self, camera_id):
        """看一眼「最近一次有框的帧」的完整条目但不消费（第 75 轮）。

        返回 (n_boxes, frame, observed_at, capture_seq[, boxes, labels,
        confidences])；没有则 None。增量路径需要**帧对象**本身（不是只读
        摘要），因为要把这一帧作为源帧投给理解——只给时刻无法把图送出去。
        第 77 轮：后三项是这一帧的像素框/标签/置信度，随条目一起走。
        """
        with self._last_boxed_lock:
            entry = self._last_boxed.get(camera_id)
        if entry is None:
            return None
        if len(entry) >= 4:
            return entry
        return (entry[0], entry[1], entry[2], None)

    def _peek_last_boxed(self, camera_id):
        """看一眼「最近一次有框的帧」但不消费（状态接口用）。"""
        with self._last_boxed_lock:
            entry = self._last_boxed.get(camera_id)
        if entry is None:
            return None
        return (entry[0], entry[2], entry[3] if len(entry) > 3 else None)

    def _take_peak(self, camera_id):
        """取出并清空该相机的峰值帧；没有则返回 None（不伪造）。

        返回 (strength, frame, observed_at, capture_seq)；旧条目没有第 4 项时
        补 None，调用方按"没有序号"处理（不按时间推算）。
        """
        with self._peak_lock:
            entry = self._peak.pop(camera_id, None)
        if entry is None:
            return None
        if len(entry) >= 4:
            return entry
        return (entry[0], entry[1], entry[2], None)

    def _project_batch(self, observations, frame=None, previous_frame=None,
                       *, capture_seq=None):
        """同一帧的多条观察：单事务批量提交，逐条记录决策。

        capture_seq（第 71 轮）：本帧的采集序号，随打开/转折两条路径一起
        传下去。此前提交时按采样时间回查台账，时间事实上仍在承担身份键。
        """
        opened = []
        opened_info = {}
        closed = []
        advanced = []
        all_decisions = []
        # 第 71 轮：本帧的采集序号（可能为 None）。它随打开/转折两条路径
        # 一起往下传，不在提交时按采样时刻反查。
        _opened_seqs = [capture_seq] if capture_seq is not None else []
        try:
            with self._project_lock:
                with self.store.transaction():
                    for observation in observations:
                        decisions = self.projector.observe_in_transaction(
                            observation)
                        for decision in decisions:
                            all_decisions.append(decision)
                            if decision.action == "opened":
                                opened.append(decision.event_id)
                                # 事件、签名、学习结果与初始提醒同一事务：
                                # 事件可见时提醒必然已在（不留空窗）。
                                opened_info[decision.event_id] = \
                                    self._learn_and_notify(
                                        observation.camera_id,
                                        decision.event_id, frame,
                                        observation.observed_at,
                                        observations, commit=False)
                            elif decision.action == "closed":
                                closed.append(decision.event_id)
                            elif decision.action == "advanced":
                                # 第 61 轮（C1）：**状态转折触发增量理解**。
                                # 只推进事件状态、不提交理解的旧行为会让
                                # 长事件在 close 之前完全看不见过程。
                                advanced.append(decision.event_id)
                            # 批量路径同样要发布通知：实际运行几乎都走这里，
                            # 漏掉会让 SSE 永远收不到事件（已实测）。
                            self._publish_decision(decision)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": observations[0].camera_id,
                    "stage": "project-batch",
                    "error": type(exc).__name__})
            # 批量失败时退回逐条路径，保证单条错误不吞掉整帧。
            # 逐条路径自带事务；此处不得再持有外层事务（RLock 只解决锁，
            # 不能解决事务嵌套）。
            for observation in observations:
                self._project(observation, frame,
                              previous_frame=previous_frame,
                              capture_seq=capture_seq)
            return all_decisions
        # 第 61 轮（C1）：先处理转折增量，再处理关闭。
        # 同一批观察里既可能推进也可能关闭；关闭走专用的结束材料路径，
        # 已被关闭的事件不再额外发增量（避免重复调用模型）。
        _closed_set = set(closed)
        for event_id in dict.fromkeys(advanced):
            if event_id in _closed_set:
                continue
            self._submit_incremental_understanding(
                observations[0].camera_id, event_id, frame,
                observations[0].observed_at, observations,
                capture_seq=capture_seq)
        for event_id in closed:
            self._submit_understanding_on_close(
                observations[0].camera_id, event_id,
                observations[0].observed_at)
        for event_id in opened:
            self._after_open(
                observations[0].camera_id, event_id, frame,
                observations[0].observed_at, opened_info.get(event_id) or {},
                previous_frame=previous_frame,
                capture_seqs=_opened_seqs)
        return all_decisions

    def _project(self, observation, frame=None, previous_frame=None,
                 *, capture_seq=None):
        self._tick_if_due(observation.camera_id)
        opened_event_id = None
        opened_learning = {}
        advanced_event_id = None
        closed_event_id = None
        try:
            with self._project_lock:
                decisions = self.projector.observe(observation)
                for decision in decisions:
                    if decision.action == "opened":
                        opened_event_id = decision.event_id
                        opened_learning = self._learn_and_notify(
                            observation.camera_id, decision.event_id, frame,
                            observation.observed_at, [observation])
                    # 第 63 轮：单条路径也要接**状态转折的增量**与**关闭**。
                    # 批量路径早已接线，单条路径此前只处理 opened，
                    # 于是走单条时长事件在关闭前同样看不见过程。
                    elif decision.action == "advanced":
                        advanced_event_id = decision.event_id
                    elif decision.action == "closed":
                        closed_event_id = decision.event_id
                    self._publish_decision(decision)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": observation.camera_id,
                    "stage": "project",
                    "error": type(exc).__name__})
            return
        # 第 63 轮：单条路径的转折增量与关闭，与批量路径同构。
        # 已关闭的事件不再额外发增量（避免重复调用模型）。
        if advanced_event_id is not None and advanced_event_id != closed_event_id:
            self._submit_incremental_understanding(
                observation.camera_id, advanced_event_id, frame,
                observation.observed_at, [observation],
                capture_seq=capture_seq)
        if closed_event_id is not None:
            self._submit_understanding_on_close(
                observation.camera_id, closed_event_id,
                observation.observed_at)
        if opened_event_id is not None:
            # 与批量路径共用同一打开后流程，避免两条路径漂移。
            self._after_open(
                observation.camera_id, opened_event_id, frame,
                observation.observed_at, opened_learning,
                previous_frame=previous_frame,
                capture_seqs=([capture_seq] if capture_seq is not None
                              else []))

    def _on_event_opened(self, camera_id, event_id, frame, observed_at,
                         observations, previous_frame=None,
                         capture_seqs=None):
        """事件打开的完整流程（测试与单条路径共用的组合入口）。

        第 72 轮（条线 D 补漏）：这个入口此前**不接采集序号**，于是凡是从
        这里打开的事件，源帧只能靠台账时间回查（p71 库里 seq=50 那条
        ledger_lookup 就是这么来的）。现在把序号一并转下去。
        """
        with self._project_lock:
            learning = self._learn_and_notify(camera_id, event_id, frame,
                                              observed_at, observations)
        self._after_open(camera_id, event_id, frame, observed_at, learning,
                         previous_frame=previous_frame,
                         capture_seqs=capture_seqs)

    def _learn_and_notify(self, camera_id, event_id, frame, observed_at,
                          observations, *, commit=True):
        """情形签名 → 用户反馈学习 → 推送分级 → 初始提醒。

        调用方持有 _project_lock；commit=False 时并入调用方事务。
        学习只决定“推不推送、花不花模型钱”，事件事实照常落库。
        """
        learning = self._learn_on_open(camera_id, event_id, frame,
                                       observed_at, observations,
                                       commit=commit)
        quiet_by = learning.get("quiet_by")
        policy_quiet = None
        if not quiet_by:
            policy_quiet = self._policy_quiet_reason(camera_id, observed_at)
            if policy_quiet == "no_object_yet":
                with self._lock:
                    self._awaiting_object.add(event_id)
        self._notify_initial(event_id, quiet_by=quiet_by,
                             label=learning.get("label"),
                             policy_quiet=policy_quiet, commit=commit)
        return learning

    def _after_open(self, camera_id, event_id, frame, observed_at, learning,
                    previous_frame=None, capture_seqs=None):
        """事务外：证据落盘与理解投递（慢，不能拖住投影锁）。"""
        if frame is None:
            return
        evidence_id = self._save_evidence(camera_id, event_id, frame,
                                          observed_at)
        if (learning or {}).get("quiet_by"):
            # 用户已明确这类情形是误报：不为它调用理解模型（省钱、省算力）。
            # 若稍后出现新类别，解除静默时再补投理解。
            with self._lock:
                # 第 72 轮：解除静默时要补投理解，**采集序号必须一起存下来**，
                # 否则那条提交只能按时间回查台账（p71 的漏传入口之一）。
                self._quiet_pending[event_id] = (frame, observed_at,
                                                 evidence_id, previous_frame,
                                                 tuple(capture_seqs or ()))
                self._learning_counters["quiet"] += 1
            return
        # 第 72 轮：把「当前帧序号 + 前帧序号」一起补齐。调用方只给当前帧
        # 序号时，前帧序号从**帧环**按帧对象同一性取回（环里存的是采帧当下
        # 的序号）；取不到就留 None，绝不按时间反推。这样不会因为某个调用
        # 入口忘传而让源帧退化成 ledger_lookup。
        _seqs = list(capture_seqs or ())
        _frame_list = []
        if previous_frame is not None:
            _frame_list.append(previous_frame)
        _frame_list.append(frame)
        if _frame_list and len(_seqs) < len(_frame_list):
            _pad = []
            for _index in range(len(_frame_list) - len(_seqs)):
                _pad.append(self._ring_seq_for(camera_id, _index,
                                               _frame_list))
            _seqs = _pad + _seqs
        self._submit_understanding(
            camera_id, event_id, frame, observed_at, evidence_id,
            stage="onset", previous_frame=previous_frame,
            capture_seqs=_seqs)

    def _learn_on_open(self, camera_id, event_id, frame, observed_at,
                       observations, *, commit=True):
        """写入情形签名并匹配用户教过的情形；任何失败都不影响事件。"""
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
                classes = feedback.recent_classes(conn, camera_id,
                                                  observed_at)
                signature = feedback.record_signature(
                    conn, event_id, camera_id, frame=frame, boxes=boxes,
                    size=size, classes=classes, now=observed_at,
                    commit=commit)
                result = feedback.apply_learning(
                    conn, signature, now=self._clock(),
                    ttl_s=self.feedback_ttl_s, commit=commit)
            if result.get("label"):
                with self._lock:
                    self._learning_counters["labelled"] += 1
            return result
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._errors.append({"camera": camera_id,
                                     "stage": "learning",
                                     "error": type(exc).__name__})
            return {}

    def _effective_push_policy(self, camera_id):
        policy = self.push_policy
        if policy == "auto":
            return "objects" if self._camera_detects.get(camera_id) else "all"
        if policy == "objects" and not self._camera_detects.get(camera_id):
            # 没有能用的检测器还要求“检出对象才推送”，等于永远不推：
            # 不打扰不能以漏报为代价，退回全部推送。
            return "all"
        return policy

    def _policy_quiet_reason(self, camera_id, observed_at):
        """按推送分级决定初始提醒是否只进工作台。返回原因或 None。"""
        policy = self._effective_push_policy(camera_id)
        if policy == "all":
            return None
        if policy == "rules":
            return "rules_only"
        from . import convergence_feedback as feedback
        try:
            with self._project_lock:
                classes = feedback.recent_classes(self.store.conn, camera_id,
                                                  observed_at)
        except Exception:  # noqa: BLE001
            classes = set()
        return None if classes else "no_object_yet"

    def _misreport_quiet(self, camera_id):
        """当前开放事件是否仍处于“用户误报情形”静默中。"""
        from . import convergence_feedback as feedback
        with self._project_lock:
            event = self.store.get_open_event(camera_id)
            if event is None:
                return False
            state = feedback.learning_state(self.store.conn,
                                            event["event_id"])
        return bool(state and state.get("quiet"))

    def _push_object_arrival(self, camera_id, object_observations):
        """纯画面变化的事件里检出了对象：这才值得打扰人，推送一次。"""
        classes = sorted({(getattr(o, "payload", None) or {}).get("cls")
                          for o in object_observations or ()} - {None, ""})
        if not classes:
            return None
        with self._project_lock:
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
        """静默中的事件出现误报情形里没有的对象 → 恢复提醒并补投理解。"""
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
            with self._project_lock:
                event = self.store.get_open_event(camera_id)
                if event is None:
                    return None
                event_id = event["event_id"]
                fresh = feedback.check_unquiet(self.store.conn, event_id,
                                               classes, now=self._clock())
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
            with self._lock:
                self._errors.append({"camera": camera_id,
                                     "stage": "unquiet",
                                     "error": type(exc).__name__})
            return None
        with self._lock:
            pending = self._quiet_pending.pop(event_id, None)
            self._learning_counters["unquiet"] += 1
        if pending is not None:
            # 第 72 轮：解除静默补投时把当时存下的采集序号一起带上。
            # 兼容旧的 4 元组（升级中的进程内状态），缺省即空 → 如实没有序号。
            onset_frame, observed_at, evidence_id, previous_frame = pending[:4]
            _pending_seqs = (list(pending[4])
                             if len(pending) > 4 else [])
            self._submit_understanding(
                camera_id, event_id, frame if frame is not None
                else onset_frame, observed_at, evidence_id, stage="onset",
                previous_frame=previous_frame,
                capture_seqs=_pending_seqs)
        return fresh

    def _publish_decision(self, decision):
        """事件建/关/推进 → 总线通知（供 SSE 增量刷新）。"""
        bus = getattr(self, "bus", None)
        if bus is None:
            return
        action = getattr(decision, "action", None)
        mapping = {"opened": "event_opened", "closed": "event_closed",
                   "updated": "event_updated",
                   # 状态转折（推进）同样要通知，否则长事件在闭合前看不见过程。
                   "advanced": "event_advanced"}
        event_type = mapping.get(action)
        if event_type is None:
            return
        try:
            bus.publish(event_type, event_id=decision.event_id)
        except Exception:  # noqa: BLE001
            pass

    def _submit_incremental_understanding(self, camera_id, event_id, frame,
                                          observed_at, observations,
                                          *, capture_seq=None):
        """状态转折时提交**增量**理解（第 61 轮，C1）。

        设计依据（L1–L4 统一设计 §有界预算「长事件增量」）：
          状态转折时提交增量，并设最长更新等待，即使事件一直不闭合。

        三条闸门（全部来自**生产读取的场所配置**，不是写死的数字）：
          1. `enabled`      关闭时完全不提交（既有行为不变）；
          2. `min_interval_s` 两次增量之间至少隔这么久（防抖，避免每帧一调）；
          3. `max_wait_s`   即使没有新转折，超过它也必须更新一次。

        转折判定：本次运动量相对上次增量时的变化超过 `turn_motion`，
        或距上次增量已超过 `max_wait_s`（最长等待兜底）。
        运动量只作为**选材信号**，不冒充语义转折判断。
        """
        if not self.incremental_enabled:
            return False
        now = self._clock()
        state = self._incremental_state.get(event_id) or {}
        last_at = state.get("last_at")
        last_motion = state.get("last_motion")
        # 观察里取本次运动量（有就用，没有就是 None，不编造）
        motion = None
        for observation in observations or ():
            payload = getattr(observation, "payload", None)
            if isinstance(payload, dict) and payload.get("motion") is not None:
                try:
                    motion = float(payload.get("motion"))
                except (TypeError, ValueError):
                    motion = None
                break
        # 闸门 2：最小间隔（0 表示不限制）
        if (last_at is not None and self.incremental_min_interval_s > 0
                and now - last_at < self.incremental_min_interval_s):
            self._incremental_suppressed = (
                getattr(self, "_incremental_suppressed", 0) + 1)
            return False
        # 闸门 3：最长更新等待（0 表示不启用）
        overdue = (last_at is not None and self.incremental_max_wait_s > 0
                   and now - last_at >= self.incremental_max_wait_s)
        # 转折判定。
        # `advanced` 决策本身就是投影器给出的**状态转折**（事件被推进了），
        # 因此默认就是转折；`turn_motion` 是**额外**的运动量过滤，只在
        # 两侧都有运动量可用时才生效（缺数据时不假装判过）。
        # 不能因为"没配阈值"就把所有转折都吞掉——那是静默不更新。
        turned = True
        if (self.incremental_turn_motion > 0
                and motion is not None and last_motion is not None):
            turned = abs(motion - last_motion) >= self.incremental_turn_motion
        if not (turned or overdue):
            return False
        evidence_id = self._save_evidence(camera_id, event_id, frame,
                                          observed_at)
        previous = self.frames.ring(camera_id).before(observed_at)
        # 第 75 轮（条线 C）：增量版本的源帧**必须带一张有框的帧**。
        # 为什么不能只用当前帧：对象观察由检测线程异步写入，而这里是读帧
        # 线程提交，当前帧此刻往往还没有已确认对象观察 → L2 又 skipped_no_boxes。
        # 所以把「最近一次真的检出对象框的帧」附在源帧末位（handoff 以
        # records[-1] 主取框），并显式标注它是增量版本、不是关闭版本。
        _boxed_tail = self._peek_last_boxed_entry(camera_id)
        self._submit_understanding(
            camera_id, event_id, frame, observed_at, evidence_id,
            stage="onset",
            previous_frame=(previous[1] if previous is not None else None),
            capture_seqs=([capture_seq] if capture_seq is not None else []),
            boxed_tail=_boxed_tail,
            incremental_boxed=True)
        self._incremental_state[event_id] = {
            "last_at": now,
            "last_motion": motion,
            "count": int(state.get("count") or 0) + 1}
        with self._lock:
            self._learning_counters["incremental"] = (
                self._learning_counters.get("incremental", 0) + 1)
        return True

    def _submit_understanding(self, camera_id, event_id, frame,
                              observed_at, evidence_id=None, stage="onset",
                              previous_frame=None, capture_seqs=None,
                              boxed_tail=None, incremental_boxed=False):
        """投递理解：onset 带变化前帧；close 带结束后帧。

        缺帧一律显式缺失，绝不用其它帧冒充。

        previous_frame 由调用方在 push 当前帧**之前**取出并传入；
        未提供时才回退到环查询（此时可能只剩当前帧）。
        """
        ring = self.frames.ring(camera_id)
        frames = []
        # 第 52 轮：同时收集**每帧的真实采样时刻**，作为源帧身份来源。
        # 这些时刻来自帧环 push 时记录的值，不是这里编的序号或哈希。
        stamps = []
        missing = []
        if stage == "onset":
            if previous_frame is not None:
                frames.append(previous_frame)
                # 调用方在 push 当前帧前取出的前帧：其时刻必早于当前帧，
                # 用环里的 before() 取真实采样时刻（取不到就留 None）。
                found = ring.before(observed_at)
                stamps.append(found[0] if found is not None else None)
            else:
                previous = ring.before(observed_at)
                if previous is not None and previous[1] is not None:
                    frames.append(previous[1])
                    stamps.append(previous[0])
                else:
                    # 方案要求：前帧缺失必须**显式标注**，不得静默只有 1 帧。
                    missing.append("pre_frame")
        frames.append(frame)
        stamps.append(observed_at)
        # 第 71 轮：采集序号由调用方直给（当前帧 = capture_seqs[-1]），
        # 不由这里按采样时刻回查台账。前帧序号同样由调用方一并给出。
        seqs = list(capture_seqs or ())
        if len(seqs) < len(frames):
            # 调用方没给全：缺的那些留 None（不按时间推算）。
            seqs = ([None] * (len(frames) - len(seqs))) + seqs
        # 第 75 轮（条线 C）：增量版本把「最近一次有框的帧」附在末位。
        # handoff 以 records[-1] 主取框，所以它必须是最后一条；帧对象同一性
        # 去重，避免与当前帧/前帧重复投同一张。
        _boxed_idx = None
        _bt_boxes, _bt_labels, _bt_confs = (), (), ()
        if boxed_tail is not None and boxed_tail[1] is not None:
            _bt_count, _bt_frame, _bt_at, _bt_seq = boxed_tail[:4]
            # 第 77 轮：兜底帧自带的像素框（没有就如实为空）。
            if len(boxed_tail) >= 7:
                _bt_boxes = tuple(boxed_tail[4] or ())
                _bt_labels = tuple(boxed_tail[5] or ())
                _bt_confs = tuple(boxed_tail[6] or ())
            if any(_bt_frame is existing for existing in frames):
                # 第 76 轮：兜底帧已在源帧里（当前帧自己就有框）时不算「兜底生效」。
                # 必须单独计数，否则读库的人会把「本来就有框」误当成兜底起了作用。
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
                    # 第 77 轮：兜底条目自带的像素框数。0 说明「记这帧时没算出
                    # 框」，读库的人能据此判断该版本为什么还是没框可用。
                    self._learning_counters["boxed_tail_pixel_boxes"] = (
                        self._learning_counters.get(
                            "boxed_tail_pixel_boxes", 0) + len(_bt_boxes))
        source_frames = self._source_frame_records(
            event_id=event_id, camera_id=camera_id, frames=frames,
            stamps=stamps, seqs=seqs)
        if _boxed_idx is not None and _boxed_idx < len(source_frames):
            # 第 78 轮：`close_source` 只表示「关闭路径带来的最近有框帧」。
            # 增量路径复用同一段搬运逻辑时，此前也把 close_source 写成
            # last_boxed_frame —— 读库的人会把**过程中**的版本误判成
            # 「覆盖了关闭点」（p77 终盘 ledger 的 v3 covers_close 就是这么
            # 被写成 true 的，而库里的 stage=onset）。这里按路径分开标。
            if stage == "close":
                source_frames[_boxed_idx]["close_source"] = (
                    "last_boxed_frame")
            else:
                source_frames[_boxed_idx].pop("close_source", None)
            source_frames[_boxed_idx]["boxed_frame_objects"] = int(
                boxed_tail[0])
            if incremental_boxed:
                source_frames[_boxed_idx]["boxed_source"] = "incremental"
            # 第 77 轮（条线 C）：框必须随兜底帧**落库**，否则 L2 拿不到、
            # 版本仍是 skipped_insufficient_input。这里只做搬运：框来自
            # _pixel_boxes_for_frame 的换算结果，不在这里新增任何判定。
            if _bt_boxes:
                source_frames[_boxed_idx]["boxes"] = list(_bt_boxes)
                source_frames[_boxed_idx]["labels"] = list(_bt_labels)
                source_frames[_boxed_idx]["confidences"] = list(_bt_confs)
                source_frames[_boxed_idx]["box_source"] = (
                    "boxed_tail_pixels")
        facts = source_frames[-1]["facts"] if source_frames else ()
        # 第 63 轮：认领该相机待认领的检测丢弃，随这次理解交给账目。
        # 让"这段时间漏了检测"落在**具体事件**上，而不是只留进程级计数。
        with self._lock:
            _drops = int(self._detection_drops.pop(camera_id, 0) or 0)
            _gated = int(self._gated_skips.pop(camera_id, 0) or 0)
        self.understanding.submit(
            event_id, frame,
            evidence_refs=((evidence_id,) if evidence_id else ()),
            observed_at=observed_at, frames=frames, object_facts=facts,
            stage=stage, missing_frames=tuple(missing),
            source_frames=source_frames,
            detection_drops=_drops,
            gated_skips=_gated,
            priority=self._attention_priority(camera_id, observed_at))

    #: 采集序号台账的每 (相机, 运行批次) 上限：只用于把异步提交与采集帧
    #: 对上，不需要保留整段录像。超出即淘汰最旧（有界，不随长跑无限增长）。
    FRAME_SEQ_BOOK_LIMIT = 4096

    def _remember_frame_seq(self, camera_id, run_id, observed_at,
                            capture_seq):
        """登记一帧的采集序号（第 72 轮：键是**序号**，不是采样时刻）。

        值只存该序号的采样时刻，作审计属性；查表一律按序号查。
        这样同毫秒两帧各有自己的序号、互不覆盖（时间不再当键）。
        序号缺失时什么都不记。
        """
        if observed_at is None or capture_seq is None:
            return
        try:
            stamp = round(float(observed_at), 3)
        except (TypeError, ValueError):
            return
        book = self._frame_seq.setdefault(
            (str(camera_id), str(run_id)), {})
        book[int(capture_seq)] = stamp
        limit = int(getattr(self, "FRAME_SEQ_BOOK_LIMIT", 4096) or 0)
        if limit and len(book) > limit:
            # 淘汰最旧：dict 保持插入顺序，超出部分从头删。
            overflow = len(book) - limit
            for stale in list(book)[:overflow]:
                book.pop(stale, None)

    def _frame_time_at(self, camera_id, run_id, capture_seq):
        """按**采集序号**查该帧的采样时刻（审计用）；查不到返回 None。

        第 72 轮：方向反过来就够用了——生产提交时序号是**已知输入**
        （采集侧给出、随帧入环、随任务下传），台账只回答"这个序号对应
        哪一刻"，不再承担"这一刻对应哪个序号"这种把时间当键的职责。
        """
        if capture_seq is None:
            return None
        book = self._frame_seq.get((str(camera_id), str(run_id)))
        if book is not None and int(capture_seq) in book:
            return book[int(capture_seq)]
        # 事件行没有 run_id（实时值守旧库/无 runs 记录）时按**相机**扫。
        for (cam, _run), candidate in self._frame_seq.items():
            if cam != str(camera_id):
                continue
            if int(capture_seq) in candidate:
                return candidate[int(capture_seq)]
        return None

    def _ring_seq_for(self, camera_id, index, frames):
        """从帧环按**帧对象同一性**取回该帧的采集序号（第 72 轮补漏）。

        用于调用方漏传序号的情形：环条目 (observed_at, frame, frame_seq)
        是采帧当下写入的，序号随帧一起在环里；这里用 `is` 比对帧对象，
        **不比对时间**，所以同毫秒两帧不会串。取不到返回 None。
        """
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

    def _source_frame_records(self, *, event_id, camera_id, frames, stamps,
                              seqs=None):
        """为提交的每帧建立**源帧记录**（第 52 轮）。

        每条记录携带：源帧身份、真实采样时刻、相机、运行批次、
        该帧自身的对象事实。**身份口径以 v2 为准**：

          - v2 优先：capture_batch（= 运行批次）+ frame_seq（批次内
            递增的采集序号），三元组是 (camera, batch, seq)；采样时间
            **不参与**唯一性。frame_key_v2 / source_id 都取这一形态。
          - v1 回退：只有该帧确实没有序号时才退回时间形态
            frame:{camera}:{run}:{time:.3f}，并在 source_id_kind 标
            legacy_time_v1。它必须仍然可见——绝不冒充 v2。
          - source_id_kind 标注这一条到底用的是哪套：frame_seq_v2 /
            legacy_time_v1 / None（既无序号也无采样时刻）。
          - frame_seq_source 标注序号从哪来：capture_explicit（调用方
            直给）/ ring_lookup（按帧对象同一性从帧环取回）/ none。

        同一帧多个目标共享这一身份，不因提交次数而重置，也不跨事件
        碰撞（event 参与作用域但不进身份前缀）。

        采样时刻缺失（None）时不说"有身份"：source_id 置 None，
        绝不用序号或图片散列顶替。
        """
        from .l1_material import (frame_key, frame_key_label_v2,
                                  frame_key_v2)

        run_id = None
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

        records = []
        # 第 64 轮：质量元数据来自该事件观察的 payload（不另存一份）。
        try:
            _obs_rows = [dict(row) for row in self.store.conn.execute(
                "SELECT o.payload, o.observed_at, o.camera_id, o.run_id"
                " FROM event_observations eo JOIN observations o"
                "   ON o.observation_id = eo.observation_id"
                " WHERE eo.event_id=?", (event_id,))]
        except Exception:  # noqa: BLE001
            _obs_rows = []
        # 第 70 轮（条线 D 收口）：v2 源帧身份改为使用**采集时分配**的序号。
        # 第 69 轮的做法是"按采样时刻现编号"——那等于让时间继续承担唯一性，
        # 只是把时间换成了时间派生出来的序号。现在序号来自帧环（由
        # VusObservationAdapter 在 read_frame() 时分配并随帧入环），这里只
        # 按 (相机, 采样时刻) **查表**搬运；查不到就如实为 None。
        #
        # 仍按 stamp 查表的原因：同一次提交里要给"每帧"配一个序号，而调用方
        # 传下来的是 (frame, stamp) 两个并行列表。查表键是采样时刻，但
        # **序号本身与时间无关**（同一批采集里序号由读帧顺序决定；
        # 时间只用于把记录与帧对上，不进入身份三元组）。
        # 第 71/72 轮：序号由**调用方按帧下标**直接给（采集侧在那一刻就
        # 知道序号），这里只按**位置**取值——不再拿采样时刻当键去查台账。
        # 逐帧序号与逐帧时刻是两个并行列表，按 index 对齐；对不齐时
        # 如实为 None（绝不按时间反推）。
        #
        # 台账（_frame_time_at）只在"调用方没给这一帧序号、但环里这帧
        # 还带着序号"时做兜底，而且查的是**序号 -> 时刻**方向，
        # 不会反过来用时刻找序号。
        _seq_list = list(seqs or ())
        run_seq = {}
        seq_source = {}
        for _index in range(len(frames)):
            _explicit = (_seq_list[_index]
                         if _index < len(_seq_list) else None)
            if _explicit is not None:
                run_seq[_index] = _explicit
                seq_source[_index] = "capture_explicit"
                continue
            # 本轮补漏：调用方漏传这一帧序号时，从帧环里按**帧对象同一性**
            # 取回它的采集序号（环里存的是采帧当下的序号），不查时间台账。
            _from_ring = self._ring_seq_for(camera_id, _index, frames)
            if _from_ring is not None:
                run_seq[_index] = _from_ring
                seq_source[_index] = "ring_lookup"
                continue
            run_seq[_index] = None
            seq_source[_index] = "none"
        for index, item_frame in enumerate(frames):
            stamp = stamps[index] if index < len(stamps) else None
            key = frame_key(camera_id, run_id, stamp) if stamp is not None else None
            facts = ()
            status = "unknown"
            _frame_match_meta = {}
            if stamp is not None:
                # 第 70 轮：事实与框共用**同一个** v2 身份（相机+采集批次+
                # 批次内序号），时间只作显式回退。
                # 第 72 轮：序号按**帧下标**取。旧写法在这里仍用采样时刻
                # 做键（run_seq.get(round(stamp,3))），台账改名后必然取不到
                # → 每帧都退回 exact_ms。这正是"时间还在当键"的残留，
                # 由同毫秒碰撞探针暴露（两帧同刻、序号不同，却都标 exact_ms）。
                facts, status, _match = self._event_object_facts(
                    event_id, camera_id, run_id, stamp,
                    capture_batch=run_id,
                    frame_seq=run_seq.get(index))
                # 逐帧记录**自己**的匹配元信息（第 70 轮修正）：
                # 此前共用 self._last_frame_match，多个源帧会互相覆盖，
                # 落库的 match_rule 可能来自另一帧（无法据此核对 v2 是否生效）。
                _frame_match_meta = dict(_match or {})
            # 第 53/54 轮：把匹配状态定成**词表**，一路带到请求清单与落库。
            # 三者必须能区分：unknown（无法判定）/ unmatched（有观察但非此帧）
            # / no_objects（此帧有观察且确实没有对象）。事件内根本没有对象
            # 观察时只能算 unknown——没有检测就不能声称"确认无对象"。
            # 状态完全由**统一匹配**的结果推出，不再二次推断。
            # 第 56 轮口径修正：**坏数据 / 解析失败不等于"确认无对象"**。
            #   frame_matched 且有事实  -> confirmed
            #   frame_matched 但无事实  -> unknown（匹配到了但读不出对象，
            #                              没有有效负检证据，不能声称 no_objects）
            #   frame_matched_empty     -> unknown（payload 坏/解析失败）
            #   no_frame_match          -> unmatched（有观察，非此帧）
            # 只有拿到**明确有效负检证据**时才应写 no_objects；当前上游
            # 不提供这种证据，因此 no_objects 在生产路径上不产生。
            if stamp is None:
                match_status = "unknown"
            elif status == "frame_matched":
                match_status = "confirmed" if facts else "unknown"
            elif status == "frame_matched_empty":
                match_status = "unknown"
            elif status == "no_frame_match":
                match_status = "unmatched"
            else:
                match_status = "unknown"
            # 第 70 轮：直接用**本帧自己的**匹配结果，不再读类级
            # self._last_frame_match（多帧提交时会互相覆盖，落库信息串帧）。
            _match_meta = dict(_frame_match_meta or {})
            # 第 69 轮（条线 D）：同时给出 **v2 身份**（相机 + 采集批次 + 批次内序号）。
            # 第 72 轮：序号按**帧下标**取（不再经采样时刻中转）；v1 字段
            # （source_id 的时间形式）只在真的没有序号时才出现。
            _run_seq = run_seq.get(index)
            records.append({
                # 源帧身份 v2：采集批次 = 运行批次；seq = 该批次内递增源序号
                "capture_batch": run_id,
                "frame_seq": _run_seq,
                # 第 71/72 轮：序号从哪来（调用方直给 / 帧环取回 / 没有）。
                # 读库的人据此判断这条 v2 身份有多硬，不必猜。
                "frame_seq_source": seq_source.get(index),
                "frame_key_v2": (frame_key_label_v2(
                    frame_key_v2(camera_id, run_id, _run_seq))
                    if _run_seq is not None else None),
                # 源帧标识（第 72 轮）：**优先 v2**（相机+批次+序号），
                # 只有该帧确实没有序号时才退回 v1 的时间形式，并标明是
                # 回退——不让 source_id 继续默认由时间承担唯一性。
                "source_id": (frame_key_label_v2(frame_key_v2(
                    camera_id, run_id, _run_seq))
                    if _run_seq is not None
                    else ("frame:%s:%s:%.3f" % (key[0], key[1], key[2])
                          if key is not None else None)),
                "source_id_kind": ("frame_seq_v2"
                                    if _run_seq is not None else
                                    ("legacy_time_v1" if key is not None
                                     else None)),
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
                # 框由 worker 在 handoff 阶段按同一时刻从观察里取，
                # 这里不预置，避免与观察真值分叉成两套。
                "boxes": (),
                "labels": (),
                "confidences": (),
                # 第 64 轮：质量元数据随源帧记录走。取该时刻观察载荷里的
                # 成像条件（亮度/红外/低照度）。没有就留空——读描述的人
                # 至少能区分「没采到」与「采到了是什么值」。
                "quality": _quality_at(_obs_rows, camera_id, run_id,
                                       stamp),
            })
        # 第 73 轮（条线 D）：逐条统计时间回退（细节见 _note_source_frame_records）。
        self._note_source_frame_records(records, camera_id)
        return records

    def _attention_priority(self, camera_id, at):
        """偏离场所基线的程度 → 排队优先级。算不出来就给 0，不影响理解。"""
        try:
            from .attention_baseline import attention_for
            score, detail = attention_for(
                self.store.path, camera=camera_id, now=at,
                cache=self._attention_cache)
            self._attention_last = {"level": detail.get("level"),
                                    "priority": score,
                                    "ratio": detail.get("ratio")}
            return score
        except Exception:  # noqa: BLE001
            return 0

    def _submit_understanding_on_close(self, camera_id, event_id,
                                       closed_at, *, stream_end=False):
        """事件闭合时补投「结束后帧」，用于理解完整动作。

        取闭合时刻**之后**的帧；没有后帧就不投递（不拿旧帧冒充后帧）。

        第 73 轮（条线 C）：**文件/流读完（stream_end=True）时必须放行末帧**。
        此前这条门槛一律要求 `最新帧时刻 > t_last`；而收尾时最后一帧的
        时刻恰好**等于** t_last（事件就是被这一帧推进到最后一次的），于是
        关闭理解在文件分析里几乎从不投递——p72 的 A/B 库里 108 条有框的
        对象观察、事件开到 run_end，却只有 onset（seq=0、n_boxes=0）进过
        理解，L2 因此 skipped_no_boxes。
        这里不放宽 tick 闭合（那才是「可能拿到比闭合时刻更旧的帧」的情形）；
        只在流确实读完时允许「等于」，并在落库标 close_at_stream_end，
        读库的人能分清这一帧是「流末帧」还是「闭合之后的新帧」。
        """
        # 事件已闭合：推送分级/误报静默的进行中状态在任何分支都要清掉。
        with self._lock:
            self._awaiting_object.discard(event_id)
            still_quiet = self._quiet_pending.pop(event_id, None) is not None
        ring = self.frames.ring(camera_id)
        latest_entry = ring.latest_entry()
        if latest_entry is None:
            return False
        timestamp, frame = latest_entry[0], latest_entry[1]
        if frame is None:
            return False
        # 后帧 = 事件最后观察之后产生的帧。静默闭合时最新帧通常早于闭合时刻
        # （闭合是被 tick 触发的），因此不能用“晚于闭合时刻”作为条件。
        event = self.store.get_event(event_id)
        if event is None:
            return False
        _t_last = float(event["t_last"])
        if timestamp < _t_last:
            return False
        if timestamp == _t_last and not stream_end:
            # tick 触发的闭合：最新帧仍是事件内的最后一帧，不能当「后帧」。
            return False
        # 闭合阶段补齐【峰值代表帧 + 结束帧】：方案要求中帧，
        # 只有结束帧会漏掉动作最剧烈的瞬间。
        #
        # 第 53 轮：**逐图建立来源记录**。峰值帧用它自己保存的采样时刻，
        # 结束帧用结束帧自己的时刻。此前把两张图统一赋成结束时刻，
        # 于是峰值帧的身份/时间/对应观察全是错的（复现见 p53 证据）。
        close_frames = []
        close_stamps = []
        close_seqs = []
        # 第 74 轮（条线 C）：**过程中有框的帧必须进得了理解**。
        # 峰值帧按变化强度选、结束帧是环里最新帧，两者都可能没有已确认
        # 对象观察（p73 实测 seq=36 就没有框）——那样 L2 依旧拿不到框。
        # 这里先把「最近一次真的检出对象框的帧」取出来，稍后**放在最后一位**：
        # worker 的 handoff 以 records[-1] 为主取框源帧，放最后才能保证
        # 框真的落在这一帧上（放第一张时实测框被挂到了另一帧）。
        boxed = self._take_last_boxed(camera_id)
        peak = self._take_peak(camera_id)
        if peak is not None and peak[1] is not None:
            close_frames.append(peak[1])
            # peak = (strength, frame, observed_at, capture_seq)：用它自己的
            # 采样时间与**采集时分配的序号**（第 71 轮不再按时间回查）。
            peak_at = peak[2] if len(peak) > 2 else None
            peak_seq = peak[3] if len(peak) > 3 else None
            if peak_at is None:
                # 峰值帧没有采样时间就如实置 None（不拿结束时刻冒充）
                close_stamps.append(None)
            else:
                close_stamps.append(float(peak_at))
            close_seqs.append(peak_seq)
        def _append_close(item_frame, item_stamp, item_seq):
            """按**帧对象同一性**去重后追加（第 74 轮）。

            最新帧往往就是那个有框帧（同一帧对象），不去重会把同一帧
            投两次（实测 seq=47 出现两遍）。
            """
            if item_frame is None:
                return
            if any(existing is item_frame for existing in close_frames):
                return
            close_frames.append(item_frame)
            close_stamps.append(item_stamp)
            close_seqs.append(item_seq)

        if frame is not None:
            # 峰值帧与结束帧相同时不重复投递。
            _append_close(frame, float(timestamp),
                          latest_entry[2] if len(latest_entry) > 2 else None)
        # 第 74 轮：有框帧**放最后**（handoff 以 records[-1] 为主取框源帧）。
        if boxed is not None and boxed[1] is not None:
            # 第 77 轮：条目可能带像素框（7 元组），这里只取前 4 项。
            _boxed_count, _boxed_frame, _boxed_at, _boxed_seq = boxed[:4]
            _append_close(_boxed_frame,
                          float(_boxed_at) if _boxed_at is not None else None,
                          _boxed_seq)
        if still_quiet:
            # 整个事件都处于“用户认定的误报情形”：不花模型钱，只登记录像位置。
            self._record_recording_refs(camera_id, event_id)
            return False
        # 第 52 轮：close 也要带源帧记录，且用事件范围内的对象事实
        # （不再用"相机最近若干个观察"那种会跨事件串味的口径）。
        # 第 53 轮：stamps 已在上面按**各图自己的采样时刻**逐项填好。
        close_sources = self._source_frame_records(
            event_id=event_id, camera_id=camera_id, frames=close_frames,
            stamps=close_stamps, seqs=close_seqs)
        if stream_end and close_sources:
            # 第 73 轮：标明这次关闭理解是**流末**触发的（末帧时刻 == t_last）。
            # 读库时能与「闭合之后又出现新帧」区分开，不把两者混成一种。
            for _src in close_sources:
                _src["close_at_stream_end"] = True
        if close_sources and boxed is not None and boxed[1] is not None:
            # 第 74 轮：标出哪一条源帧是「过程中有框的帧」，以及它当时检到
            # 几个对象框——读库能直接核对 L2 到底吃的是哪一帧、有没有框。
            # 用帧对象同一性定位（顺序可能被去重改变）。
            _close_boxed_boxes = (tuple(boxed[4] or ()) if len(boxed) >= 7
                                  else ())
            _close_boxed_labels = (tuple(boxed[5] or ()) if len(boxed) >= 7
                                   else ())
            _close_boxed_confs = (tuple(boxed[6] or ()) if len(boxed) >= 7
                                  else ())
            for _idx, _src_frame in enumerate(close_frames):
                if _src_frame is boxed[1] and _idx < len(close_sources):
                    close_sources[_idx]["close_source"] = \
                        "last_boxed_frame"
                    close_sources[_idx]["boxed_frame_objects"] = int(boxed[0])
                    # 第 78 轮：把这一帧的**像素框**也写进 close 源帧。
                    # 此前只写了标记不写框，读库看到「有框帧」但 n_boxes=0 ——
                    # 与增量路径同一个缺口（那一侧 p77 已修，这一侧没修）。
                    if _close_boxed_boxes:
                        close_sources[_idx]["boxes"] = list(
                            _close_boxed_boxes)
                        close_sources[_idx]["labels"] = list(
                            _close_boxed_labels)
                        close_sources[_idx]["confidences"] = list(
                            _close_boxed_confs)
                        close_sources[_idx]["box_source"] = (
                            "boxed_tail_pixels")
                    break
        close_facts = (close_sources[-1]["facts"] if close_sources else ())
        submitted = self.understanding.submit(
            event_id, frame, observed_at=timestamp, frames=close_frames,
            object_facts=close_facts, stage="close",
            source_frames=close_sources,
            priority=self._attention_priority(camera_id, timestamp))
        # 事件闭合后登记它在分段录像里的位置（仅在启用录像时）。
        self._record_recording_refs(camera_id, event_id)
        return submitted

    def _record_recording_refs(self, camera_id, event_id):
        """尽力登记录像引用；失败只记录，不影响事件与描述。"""
        hook = getattr(self, "recording_hook", None)
        if hook is None:
            return None
        try:
            with self._project_lock:
                event = self.store.get_event(event_id)
                if event is None:
                    return None
                return hook({"event_id": event_id, "camera_id": camera_id,
                             "event": dict(event), "store": self.store})
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._errors.append({
                    "camera": camera_id, "stage": "recording-ref",
                    "error": type(exc).__name__})
            return None

    def _maintenance_loop(self):
        """录像维护：跨日轮换目录、进程守护、保留清理（含级联删事件）。"""
        while not self.stop_event.wait(self.maintenance_interval_s):
            try:
                self.run_maintenance()
            except Exception as exc:
                # A transient filesystem failure must not kill future maintenance.
                with self._lock:
                    self._maintenance['last_error'] = 'maintenance:' + type(exc).__name__

    def storage_usage_snapshot(self):
        return self._storage_usage.snapshot()

    def retention_snapshot(self):
        """Effective per-camera policy for API consumers, including recording-off cameras."""
        return dict(self._effective_retention)

    def confirm_cleanup(self, token):
        """Approve only the exact pending cleanup plan, once."""
        with self._maintenance_serial:
            if not token or token != self._cleanup_pending:
                return False
            self._cleanup_approved = token
            return True

    def _guard_recording_space(self, recorder, now):
        from .storage_safety import disk_usage, low_space
        from .recorder import RetentionPolicy
        usage = disk_usage(recorder.storage_root)
        if not low_space(usage):
            recorder._low_space_stopped = False
            return 0
        policy = RetentionPolicy(recorder.storage_root, retention_days=0)
        total = sum(os.path.getsize(p) for p in policy._segments())
        deficit = max(5 * 1024**3, usage.total * .05) - usage.free
        policy.cap_gb = max(1e-12, (total-deficit) / 1024**3)
        try:
            policy.enforce(protected=[recorder.current_segment] if recorder.current_segment else [], now=now)
        finally:
            # Even a failed reclaim must stop the producer before the disk fills.
            try:
                self.store.detach_recording_segments(policy.capacity_paths)
            finally:
                recorder.stop()
            if not getattr(recorder, '_low_space_stopped', False) and self.bus is not None:
                self.bus.publish('recording_status', camera_id=recorder.camera_id,
                                 state='stopped', reason='low_disk_space')
            recorder._low_space_stopped = True
            self._maintenance['last_error'] = 'low_disk_space'
        return len(policy.capacity_paths)

    def run_maintenance(self, now=None):
        import hashlib
        from .recorder import RetentionPolicy
        from .storage_safety import disk_usage, low_space
        now = self._clock() if now is None else float(now)
        with self._maintenance_serial:
            mono = time.monotonic()
            previous = self._cleanup_clock
            self._cleanup_clock = (now, mono)
            if previous and abs((now-previous[0])-(mono-previous[1])) > 3600:
                self._maintenance['last_error'] = 'clock_jump'
                return dict(segments_removed=0, events_removed=0, files_removed=0,
                            errors=['clock_jump'], paused='clock_jump')
            doomed, expired = set(), []
            reclaimed = 0
            with self._project_lock:
                for recorder in self.recorders:
                    try:
                        reclaimed += self._guard_recording_space(recorder, now)
                    except (OSError, RuntimeError) as exc:
                        recorder.stop()
                        recorder._low_space_stopped = True
                        self._maintenance['last_error'] = 'storage:' + type(exc).__name__
                    if getattr(recorder, '_low_space_stopped', False):
                        continue
                    protected = [recorder.current_segment] if recorder.current_segment else []
                    policy = RetentionPolicy(recorder.storage_root,
                        retention_days=recorder.retention_days, cap_gb=recorder.cap_gb)
                    try:
                        policy.enforce(protected=protected, now=now, dry_run=True)
                    except (OSError, RuntimeError) as exc:
                        self._maintenance['last_error'] = 'cleanup_plan:' + type(exc).__name__
                        return dict(segments_removed=reclaimed, events_removed=0, files_removed=0,
                                    errors=[self._maintenance['last_error']], paused='plan_unavailable')
                    expired.extend(policy.expired_paths)
                    doomed.update(self.store.events_referencing_segments(policy.expired_paths))
                    if recorder.retention_days:
                        doomed.update(self.store.closed_events_before(
                            now-float(recorder.retention_days)*86400,
                            camera_ids=[recorder.camera_id]))
                for cid, days in self.event_retention.items():
                    if days:
                        doomed.update(self.store.closed_events_before(now-days*86400, camera_ids=[cid]))
                total = self.store.conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
                token = hashlib.sha256(repr((sorted(doomed), sorted(expired))).encode()).hexdigest()
                if total and len(doomed) > total * .2 and self._cleanup_approved != token:
                    self._cleanup_pending = token
                    self._maintenance.update(last_error='confirmation_required',
                        confirmation_token=token, pending_events=len(doomed))
                    return dict(segments_removed=reclaimed, events_removed=0, files_removed=0,
                        errors=[], paused='confirmation_required')
                self._cleanup_approved = self._cleanup_pending = None
                self._maintenance.update(confirmation_token=None, pending_events=0)
                summary = self._run_maintenance_unchecked(now)
                summary['segments_removed'] += reclaimed
                self._maintenance['segments_removed'] += reclaimed
                # 第 61 轮（C2）：磁盘侧有界材料保留也在这里执行。
                # 与录像保留分开：这里管**证据材料**（源帧/裁图/请求图），
                # 超限先保全到事件 payload 再删，失败的不删。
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
        """执行一轮录像维护；返回本轮统计。单个相机失败不影响其它相机。

        统一保留口径：分段被保留策略删除时，引用它的事件一并删除；
        同一保留天数之前结束的已闭合事件也一并清理。没开录像的相机按
        事件保留天数清理已闭合事件。
        """
        from .evidence_gc import remove_unreferenced
        from .recorder import RetentionPolicy
        now = self._clock() if now is None else float(now)
        summary = {"segments_removed": 0, "events_removed": 0,
                   "files_removed": 0, "errors": []}
        orphan_paths = []
        for recorder in self.recorders:
            camera_id = getattr(recorder, "camera_id", None)
            if getattr(recorder, '_low_space_stopped', False):
                summary['errors'].append('%s:low_disk_space' % camera_id)
                continue
            try:
                # 跨日时重启 ffmpeg，新分段落进新日期目录；进程退出时拉起。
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
                with self._project_lock:
                    doomed = self.store.events_referencing_segments(
                        policy.expired_paths)
                    self.store.detach_recording_segments(policy.capacity_paths)
                    self.store.detach_recording_segments(policy.expired_paths, reason='retention_expired')
                    doomed.extend(self.store.closed_events_before(
                        now - float(retention_days) * 86400.0,
                        camera_ids=[camera_id]) if retention_days else [])
                    outcome = self.store.delete_events(doomed)
                    summary["events_removed"] += outcome["events"]
                    orphan_paths.extend(outcome["orphan_evidence"])
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append("%s:events:%s"
                                         % (camera_id, type(exc).__name__))
        for camera_id, days in self.event_retention.items():
            # 0 = 不按天数清理（界面文案与配置校验都这么写）。不能把它当成
            # "立刻删除所有已闭合事件"。
            if not days:
                continue
            try:
                with self._project_lock:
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
                summary["errors"].append("gc:%s" % (type(exc).__name__,))
        with self._lock:
            self._maintenance["runs"] += 1
            for key in ("segments_removed", "events_removed",
                        "files_removed"):
                self._maintenance[key] += summary[key]
            self._maintenance["last_error"] = (summary["errors"][-1]
                                               if summary["errors"] else
                                               self._maintenance["last_error"])
            for error in summary["errors"]:
                self._errors.append({"camera": None, "stage": "maintenance",
                                     "error": error})
        return summary

    def _event_object_facts(self, event_id, camera_id, run_id,
                            observed_at, *, capture_batch=None,
                            frame_seq=None):
        """**该事件、该源帧时刻**的对象事实（第 52 轮）。

        为什么不再用旧的"相机最近 8 条观察"：那条查询不按事件、不按运行
        批次、不按时间，等于把此刻画面之外的旧观察当成当前事实——
        跨事件、跨批次、跨时刻都会串味，任务明令移除。

        现在的口径：
          - 只取本事件关联的观察（event_observations 关联）；
          - 再按 (camera_id, run_id, 采样时刻) 收窄到**这一帧**；
          - 取不到就返回空并标记 unknown，不借用历史补齐。
        """
        try:
            rows = self.store.conn.execute(
                "SELECT o.payload, o.observed_at, o.camera_id, o.run_id"
                " FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=? AND o.kind='object'",
                (event_id,)).fetchall()
        except Exception:  # noqa: BLE001
            return (), "query_failed", {}
        if not rows:
            # 第 71 轮：事件里一条对象观察都没有 —— 但**判定依据**仍必须
            # 说明它是按 v2 身份判的（exact_frame_seq + no_observations），
            # 而不是什么都返回、让落库退回 exact_ms 看起来像在靠时间匹配。
            return (), "no_observations", {
                "status": "no_observations",
                "rule": ("exact_frame_seq"
                         if (capture_batch is not None
                             and frame_seq is not None)
                         else "exact_ms"),
                "target_key": ([str(capture_batch), int(frame_seq)]
                                if (capture_batch is not None
                                    and frame_seq is not None) else None),
                "n_seen": 0,
            }
        # 第 54 轮：与框共用**同一个**匹配函数（毫秒键严格相等），
        # 不再各自用不同容差（此前事实 0.02、框 0.05，会各自落进不同组）。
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
            # 第 70 轮：观察 payload 自带 v2 身份时提升到行上，匹配才能走
            # exact_frame_seq（否则只能显式回退 v1）。
            payload = record["payload"]
            if isinstance(payload, str):
                try:
                    payload = __import__("json").loads(payload or "{}")
                except Exception:  # noqa: BLE001
                    payload = None
            if isinstance(payload, dict):
                for _key in ("capture_batch", "frame_seq"):
                    if _key in payload:
                        record[_key] = payload[_key]
            records.append(record)
        # 第 70 轮：v2 身份优先（相机+采集批次+批次内序号），时间退出唯一键；
        # 任一侧没有序号时匹配函数会显式标 fallback_exact_ms，不冒充已收口。
        match = match_source_frame(records, camera_id=camera_id,
                                   run_id=run_id, observed_at=observed_at,
                                   capture_batch=capture_batch,
                                   frame_seq=frame_seq)
        self._last_frame_match = match
        if match["status"] != "matched":
            # 不是这一帧（可能完全没有观察）：如实未匹配/未知，不借用别的时刻
            return (), ("no_frame_match"
                        if match["status"] == "unmatched"
                        else "no_observations"), match
        counts = {}
        matched = 0
        for observation in match["observations"]:
            try:
                payload = __import__("json").loads(
                    observation.get("payload") or "{}")
            except Exception:  # noqa: BLE001
                continue
            cls = payload.get("cls") or payload.get("class")
            if isinstance(cls, str) and cls:
                counts[cls] = counts.get(cls, 0) + 1
                matched += 1
        if not matched:
            # 匹配到这一帧，但其中没有对象类别：matched 且无对象
            return (), "frame_matched_empty", match
        return (tuple("%s×%d" % (name, count)
                      for name, count in sorted(counts.items())),
                "frame_matched", match)

    def _evidence_root(self):
        """证据文件根目录（与 EventStore 同目录，证据按内容哈希存放）。"""
        import os
        return os.path.dirname(os.path.abspath(self.store.path))

    def _material_entries(self):
        """登记当前事件的材料条目（供有界保留裁决）。

        只用**既有**事件库里的记录：不新建材料表、不维护第二套账。
        每条带 event_id / path / created_at / pinned / state，
        路径一律相对证据根。
        """
        # evidence 表**没有** event_id 列（按内容哈希存放、一份文件多处引用），
        # 归属关系在 event_evidence 里。必须 join 才能拿到事件作用域，
        # 否则"淘汰了谁的材料"无从记账。
        entries = []
        try:
            rows = self.store.conn.execute(
                "SELECT ee.event_id AS event_id, e.path AS path,"
                " e.created_at AS created_at, e.state AS state"
                " FROM event_evidence ee JOIN evidence e"
                "   ON e.evidence_id = ee.evidence_id"
                " ORDER BY e.created_at").fetchall()
        except Exception:  # noqa: BLE001
            # 表结构不同：如实返回空，由 retain 侧报"登记不到材料"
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
        """执行一次**磁盘侧**有界保留（第 61 轮，C2）。

        规则（与模块内一致，不在此重写）：
          - 未超限：什么都不做；
          - 超限：先 `persist_cb` 把淘汰信息写进**事件作用域**
            （events.payload.material_evicted + gaps），成功才删文件；
          - 保全失败的那条**不删**，并计入降级。

        线程安全：本方法在维护线程里被调用，不持投影锁执行文件 IO。
        """
        retention = getattr(self, "material_retention", None)
        if retention is None:
            return None
        try:
            entries = self._material_entries()
            plan = retention.plan(entries)
            if not plan.get("evict"):
                self._retention_stats = retention.stats()
                return plan
            from .material_retention import (eviction_records,
                                             failure_gaps, gap_records,
                                             merge_eviction_payload)
            _pending = {}

            def _persist(event_id, info):
                """先把淘汰写进事件作用域，成功后才允许删文件。"""
                if not event_id:
                    return False
                _pending.setdefault(event_id, []).append(info)
                try:
                    # get_event 返回 sqlite3.Row，不能当 dict 用（`.get` 会抛），
                    # 必须按列取名；否则 persist_cb 永远返回 False，
                    # 淘汰就永远删不掉文件、也永远记不了账。
                    event = self.store.get_event(event_id)
                    current = None
                    if event is not None:
                        try:
                            current = event["payload"]
                        except (KeyError, IndexError, TypeError):
                            current = None
                    import json as _json
                    try:
                        current = (_json.loads(current or "{}")
                                   if isinstance(current, str) else current)
                    except (TypeError, ValueError):
                        current = {}
                    if not isinstance(current, dict):
                        current = {}
                    records = eviction_records([info])
                    updates = merge_eviction_payload(current, records)
                    self.store.merge_event_payload(event_id, updates)
                    # 同步进该事件的累计账目（同形 gaps，complete 立刻变 False）
                    ledger = self.understanding._ledger_for_event(event_id)
                    if ledger is not None:
                        for gap in gap_records(records):
                            if gap not in ledger.gaps:
                                ledger.gaps.append(dict(gap))
                        ledger.evicted_materials += 1
                        self.understanding.record_gap(
                            event_id, ledger,
                            kind="material_evicted",
                            detail={"path": info.get("path"),
                                    "size_bytes": info.get("size_bytes")})
                    return True
                except Exception:  # noqa: BLE001
                    return False

            result = retention.apply(plan, persist_cb=_persist)
            self._retention_stats = retention.stats()
            # 保全/删除失败必须暴露在事件账目上，不能只活在计数里
            _failed = list(result.get("retained_before_evict_failed_items")
                           or ()) or list(result.get("retained") or ())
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
            with self._lock:
                self._errors.append({"camera": "*", "stage": "retention",
                                     "error": type(exc).__name__})
            return None

    def _save_evidence(self, camera_id, event_id, frame, observed_at):
        """事件打开时保存原帧（内容哈希去重）并关联到事件。

        payload 用合并写入：只补 best_frame_evidence_id，不覆盖投影器或
        其它阶段已写入的键。整个过程持投影锁、复用运行时的写连接。
        失败只降级证据，不阻断事件。
        """
        from .convergence_evidence import save_event_frame
        try:
            with self._project_lock:
                evidence_id, error = save_event_frame(
                    self.store.path, camera_id, event_id, frame,
                    observed_at=observed_at, store=self.store)
                if error is None:
                    self.store.merge_event_payload(
                        event_id, {"best_frame_evidence_id": evidence_id})
        except Exception as exc:  # noqa: BLE001
            evidence_id, error = None, type(exc).__name__
        if error is not None:
            with self._lock:
                self._errors.append({
                    "camera": camera_id, "stage": "evidence",
                    "error": str(error)})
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
            text = "检测到画面变化：可能是「%s」（沿用你的命名，未核实）" % (
                label,)
            payload["label"] = label
        else:
            text = "检测到画面变化（事件已记录，理解尚未开始）"
        if quiet_by:
            # 安静提醒：工作台照常显示，外部出口不推送（不打扰人）。
            payload.update({"quiet": True, "quiet_by_event": quiet_by})
            text += "；与你标记过的误报情形相同，已静默"
        elif policy_quiet:
            # 推送分级：只进工作台；检出对象（或规则触发）时另行推送。
            payload.update({"quiet": True, "quiet_reason": policy_quiet})
        try:
            self.store.add_notification(
                "initial:%s" % (event_id,), event_id, "initial_fact",
                text, dedupe_key="initial", t_event=event["t_start"],
                created_at=self._clock(), payload=payload, commit=commit)
        except Exception as exc:
            with self._lock:
                self._errors.append({
                    "camera": event["camera_id"], "stage": "notify",
                    "error": type(exc).__name__})

    def register_aux_thread(self, thread, *, timeout_s=None):
        """把辅助线程（如文件分析）纳入停机管理。

        登记后 stop() 会发出停止信号并**有界等待**它退出；
        超时未退出则出现在 stop() 返回的存活列表里，由调用方据此报异常退出。
        """
        if thread is None:
            return None
        if timeout_s is not None:
            self.aux_stop_timeout_s = float(timeout_s)
        # 同一条线程重复登记只保留一份，避免 join 多次。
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
        # 检测线程与相机线程不同：它们由队列驱动，必须在停止时一并等待，
        # 否则会在线程表里残留（真实泄漏，已被线程生命周期测试抓到）。
        detection_threads = [state["worker"]
                             for state in self._detection_queues.values()
                             if state.get("worker") is not None]
        for thread in detection_threads:
            thread.join(timeout=5.0)
        # 第 36 轮：把外部登记进来的辅助线程（文件分析）也纳入停机等待。
        # 它们独立于相机线程，但同样要在报告停止前收尾——否则可能在
        # 分析结果写完之前就报告正常退出。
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
        # 顺序很重要：projector.shutdown() 会闭合仍开放的事件，并**为它们
        # 投递 close 阶段的理解**。若先关理解队列，这些事件就永远拿不到
        # 描述——实测长时间事件（大段对象观察）全部因此丢失理解。
        try:
            decisions = self.projector.shutdown(
                camera_ids=[camera["id"] for camera in self.cameras]) or ()
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._errors.append({"camera": None,
                                     "stage": "shutdown-close",
                                     "error": type(exc).__name__})
            decisions = ()
        # 闭合后补投理解：camera_id 从事件行取，不猜。
        for decision in decisions:
            if getattr(decision, "action", None) != "closed":
                continue
            try:
                event = self.store.get_event(decision.event_id)
                if event is None:
                    continue
                self._submit_understanding_on_close(
                    event["camera_id"], decision.event_id, time.time())
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append({"camera": None,
                                         "stage": "shutdown-submit",
                                         "error": type(exc).__name__})
        # 给排队中的理解任务有限宽限：CPU 单次推理 3–16 秒，直接硬停
        # 会丢掉已提交的任务（实测 19 提交只完成 12）。宽限有限，
        # 用尽后照常停止，不无限等待。
        abandoned = []
        try:
            abandoned = self.understanding.close(drain_timeout_s=45.0) or []
        except TypeError:
            self.understanding.close()
        # 用**主连接**补写停机丢弃记录：理解 worker 自己开的新连接
        # 在主库已被占用时可能写不进去，用户就看不到"为什么没有描述"。
        for item in abandoned or ():
            event_id = item.get("event_id") if isinstance(item, dict) else None
            if not event_id:
                continue
            try:
                self.store.record_understanding_attempt(
                    "att:%s:abandoned" % (event_id,), event_id, "dropped",
                    detail="停机时仍未处理（算力不足或排队过长），"
                           "本事件没有产出描述",
                    model_ref=self.understanding.model_ref)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._errors.append({"camera": None,
                                         "stage": "abandoned-record",
                                         "error": type(exc).__name__})
        self.store.close()
        self._closed = True
        return alive

    def latest_frame(self, camera_id):
        """返回该相机最新帧（BGR）或 None；供工作台预览，不阻塞采集。"""
        try:
            ring = self.frames.ring(camera_id)
            latest = ring.latest()
        except Exception:  # noqa: BLE001
            return None
        if latest is None:
            return None
        frame = latest[1]
        return frame

    def snapshot(self):
        """工作台相机快照：与 WorkbenchState.cameras() 的读取契约一致。"""
        rows = []
        for camera in self.cameras:
            camera_id = camera.get("id") if isinstance(camera, dict) else None
            if not camera_id:
                continue
            frame = self.latest_frame(camera_id)
            has_frame = frame is not None
            detector = self._detector_states.get(camera_id) or {}
            # 检测装配失败时，hint 必须说出"检测不可用"而不是只说画面状态：
            # 否则用户看到"在线（有画面）"却永远等不到告警。
            base_hint = ("在线（有画面）" if has_frame
                         else "已连接但暂无画面")
            if detector.get("capability") == "detector_unavailable":
                base_hint += "；检测不可用：%s" % (
                    detector.get("detail") or "模型未就绪")
            elif detector.get("capability") == "monitor_only":
                base_hint += "；仅预览：未启用检测器"
            # 第 49 轮：state 必须反映检测不可用。
            # 此前只按 has_frame 给 "online"，于是 /api/health 的
            # runtime.cameras 把检测故障相机也说成 online，
            # 顶栏弹层据此显示"在线"——用户看不出真实状况。
            if not has_frame:
                state_text = "connecting"
            elif detector.get("capability") == "detector_unavailable":
                state_text = "detector_unavailable"
            else:
                state_text = "online"
            rows.append({"camera": camera_id,
                         "online": has_frame,
                         "has_frame": has_frame,
                         # hint 供前端直接展示；缺它会显示“状态未知”。
                         "hint": base_hint,
                         "state": state_text,
                         # 第 47 轮：检测能力与失败原因（固定码，不含路径）。
                         "capability": detector.get("capability"),
                         "detector_issue": detector.get("issue"),
                         "detector_detail": detector.get("detail")})
        return {"cameras": rows}

    def material_retention_snapshot(self):
        """材料保留的真实状态（第 65 轮）。

        `degraded` 表示"配了但没生效 / 生效中有失败"，必须在状态里可见：
          - `no_limit_configured`：只给了水位/空配置，没有任何上限 → 保留未启用；
          - `persist_failed` / `delete_failed` / `usage_over_limit`：来自模块 stats；
          - `disabled`：完全没配置（不算降级，如实说明未启用）。
        这不是"给个数字"，而是把"上限从未生效"这件事变成可读状态。
        """
        retention = getattr(self, "material_retention", None)
        degraded = getattr(self, "_retention_degraded", None)
        stats = getattr(self, "_retention_stats", None)
        if retention is None:
            return {"enabled": False,
                    "degraded": degraded,
                    "reason": (degraded or "not_configured"),
                    "stats": dict(stats) if isinstance(stats, dict) else None}
        try:
            live = retention.stats()
        except Exception:  # noqa: BLE001
            live = dict(stats) if isinstance(stats, dict) else None
        reasons = list((live or {}).get("degrade_reasons") or ())
        if degraded and degraded not in reasons:
            reasons.insert(0, degraded)
        return {"enabled": True,
                "degraded": degraded,
                "reason": (reasons[0] if reasons else None),
                "degrade_reasons": reasons,
                "stats": live}

    def _detection_queue_depths(self):
        """逐相机检测队列的实时深度（第 67 轮）。

        覆盖**所有已配置相机**：有队列就给实时深度，还没有队列就给 None
        （明确"没有队列"，不是 0——编 0 会把"还没起检测"说成"队列很空"）。
        这是"过载的瞬时形状"唯一可读的入口——累计丢弃数看不出
        是持续背压还是一次抖动。
        """
        out = {}
        for camera in self.cameras:
            camera_id = camera.get("id")
            if camera_id:
                out[camera_id] = None
        for camera_id, state in list(self._detection_queues.items()):
            try:
                out[camera_id] = int(state["queue"].qsize())
            except Exception:  # noqa: BLE001
                out[camera_id] = None
        return out

    def _note_source_frame_records(self, records, camera_id):
        """登记本轮交付的源帧记录与其中的时间回退（第 73 轮，条线 D）。

        回退必须保持可见（source_id_kind=legacy_time_v1），但"还剩多少帧
        在靠时间"要能直接读：计数按相机累计，分母是本运行时交付过的源帧
        记录总数，比率由 _legacy_time_ratio() 给出并在 status() 暴露。
        计数只描述现场，不进事件库——它不改变任何一条证据的身份。
        """
        try:
            total = len(records or ())
        except TypeError:
            return
        legacy_n = sum(1 for rec in (records or ())
                       if rec.get("source_id_kind") == "legacy_time_v1")
        with self._lock:
            self._source_frame_records_total = int(getattr(
                self, "_source_frame_records_total", 0) or 0) + total
            if legacy_n:
                key = str(camera_id)
                self._legacy_time_fallbacks[key] = int(
                    self._legacy_time_fallbacks.get(key) or 0) + legacy_n

    def _legacy_time_ratio(self):
        """时间回退帧占已交付源帧记录的比例（第 73 轮）。

        分母是**已交付**的源帧记录总数（不是采集帧数）：回退只可能发生在
        交付给理解的那几条记录上，用交付口径才能和 legacy_time_fallbacks
        对得上。没有交付过就返回 None（不是 0.0——那会被读成"零回退"）。
        """
        total = int(getattr(self, "_source_frame_records_total", 0) or 0)
        if total <= 0:
            return None
        legacy = sum(int(v or 0)
                     for v in self._legacy_time_fallbacks.values())
        return round(float(legacy) / float(total), 6)

    def status(self):
        with self._lock:
            errors = list(self._errors)
            maintenance = dict(self._maintenance)
        return {
            "cameras": len(self.cameras),
            "threads_alive": sum(1 for t in self._threads if t.is_alive()),
            "errors": errors,
            "unassociated_observations": self._unassociated,
            "recovered_open_events": self.recovered_open_events,
            "detection_dropped": self._detection_dropped,
            # 第 67 轮：把「覆盖受损」的两处盲区补进状态接口。
            # 此前只有累计丢弃数与内部字典可读：
            #   1) 尚未写进任何事件账目的丢弃（事件关闭后不再补记，
            #      按事件追责会少算）——必须暴露，否则事件账目被误当成全量；
            #   2) 逐相机检测队列实时深度（过载的瞬时形状）。
            "detection_drops_unclaimed": dict(self._detection_drops),
            # 第 69 轮：周期性全画面观察的配置与已触发次数（能力是否真在用）。
            "periodic_observe_s": dict(self._periodic_observe_s),
            "periodic_observe_count": dict(self._periodic_observe_count),
            # 第 70 轮：v2 源帧身份的采集序号进度（按 相机+运行批次），
            # 供现场核对"序号确实在按读帧顺序增长"，而不是按时间推算。
            # 第 72 轮：台账键改成采集序号，这里报"已登记多少个序号"。
            "frame_seq_book": {("|".join(k)): len(v)
                               for k, v in self._frame_seq.items()},
            "read_seq_count": {("|".join(k)): v
                               for k, v in self._read_seq.items()},
            "detection_queue_depth": self._detection_queue_depths(),
            # 第 73 轮（条线 D）：源帧身份的**回退计数**。
            # legacy_time_fallbacks     = 逐相机累计的 v1 时间回退帧数
            #                              （source_id_kind=legacy_time_v1）；
            # legacy_time_fallback_ratio = 回退帧 / 已交付源帧记录总数。
            # 名字与任务口径一致：读它就能回答"还剩多少帧在靠时间"。
            "legacy_time_fallbacks": dict(self._legacy_time_fallbacks),
            "legacy_time_fallback_total": sum(
                int(v or 0) for v in self._legacy_time_fallbacks.values()),
            "source_frame_records_total": int(
                getattr(self, "_source_frame_records_total", 0) or 0),
            "legacy_time_fallback_ratio": self._legacy_time_ratio(),
            # 用户反馈学习：静默了几件、因新对象恢复了几件、沿用命名几件。
            "learning": dict(self._learning_counters),
            "understanding": self.understanding.status(),
            "notify": (self.notifier.status()
                       if self.notifier is not None else None),
            "maintenance": maintenance,
            "retention_days": self.retention_snapshot(),
            "storage_usage": self.storage_usage_snapshot(),
            # 第 65 轮：材料保留（磁盘侧有界）必须在**状态里**可见。
            # 此前只配 high_watermark 时上限从未生效，而这里什么都不报，
            # 工作台完全看不出"有界保留其实没开"。
            "material_retention": self.material_retention_snapshot(),
            "path_warnings": list(getattr(self, "path_warnings", ())),
            "closed": self._closed,
            "open_events": len(self.store.list_open_events())
            if not self._closed else 0,
        }

    def health_snapshot(self):
        """运行时健康与提示快照（含 >150 字符长路径提示）。"""
        return self.status()


def run_from_config(config_path, *, event_db=None, duration_s=None,
                    stop_event=None):
    """从场所档案启动收敛主链（真实入口的最小可用路径）。

    - 只读取 cameras 的 id/source/source_kind；检测与规则暂未接入；
    - 新事件库默认放在旧库同目录的 events-v3.db；
    - duration_s 仅供受控验收；正常产品由外部 stop_event 停止。
    """
    import json
    from .config import validate_venue
    from .editions import WIN11_WORKSTATION

    with open(config_path, encoding="utf-8-sig") as handle:
        venue = json.load(handle)
    errors = validate_venue(venue)
    if errors:
        raise ConvergenceStartupError("场所档案不合法: " + "; ".join(errors))
    # file_mode="analyze" 的相机由主入口按文件分析处理，不进实时运行时。
    cameras = [c for c in venue.get("cameras", [])
               if c.get("enabled", True) and c.get("file_mode") != "analyze"]
    if not cameras:
        raise ConvergenceStartupError("没有已启用相机")
    target = event_db or default_event_db(
        WIN11_WORKSTATION.default_db())

    try:
        runtime = build_runtime(venue, cameras, event_db=target,
                                stop_event=stop_event)
    except L2ConfigError as exc:
        # 第 25 轮：配置错误必须原样带出来（含字段名与修正方式），
        # 让调用方按配置错误处理；这里不吞、不降级、不换后端。
        raise L2ConfigError(
            "场所档案的 l2 段配置不完整：" + str(exc)) from None
    runtime.start()
    return runtime


#: L3 高性能参数白名单：只在配置显式给出时透传，绝不擅自改精度。
_L3_PERF_KEYS = ("dtype", "precision_mode", "attention_implementation",
                 "vision_chunk_size")


def _enhancement_should_assemble(venue):
    """四层是否装配：新配置默认装配，旧配置保持原行为。

    原计划要求取消“增强链缺省即关闭”：新配置默认装配 L1→L2→L3→L4。
    但默认装配 != 无条件调用模型——缺模型/未授权/输入不适用时，
    各层仍返回 skipped_* 状态，四层交接合同保留。

    旧配置（无 policy_defaults 标记）不静默改变：保持“不装配”，
    并给出迁移提示，避免悄悄新增云端付费调用或上传。
    """
    cfg = venue.get("enhancement") or {}
    enabled = cfg.get("enabled")
    if enabled is False:
        return False, "explicit_disable", None
    if enabled is True:
        return True, "explicit_enable", None
    if venue.get(POLICY_DEFAULTS_KEY) == "generic":
        return True, "default_assembled", None
    notice = ("此配置由旧版本创建，增强链保持原行为（不装配）。"
              "如需启用四层，请在配置里写 enhancement.enabled=true。")
    return False, "legacy_not_assembled", notice


def _build_enhancement(venue):
    """构造增强流水线。

    装配与发布门禁**分离**：
    - 装配：新配置默认装配（取消缺省关闭）；显式关闭仍生效；
    - 发布门禁：无收益证据时 L4 标记 publish_gated，不进正式告警。

    这样破除“要证据才能开增强、要开增强才有证据”的循环依赖：
    首次运行可以装配并产出材料，但不冒充通过收益裁决。
    """
    assemble, reason, notice = _enhancement_should_assemble(venue)
    if not assemble:
        if notice:
            print("[convergence] " + notice)
        return None
    cfg = venue.get("enhancement") or {}
    evaluation_only = cfg.get("evaluation_mode") is True
    publish_gated = False
    if not evaluation_only:
        try:
            from .enhancement_gate import require_evidence
            require_evidence("l4", cfg.get("evidence"),
                             video_path=cfg.get("baseline_video"))
        except Exception as exc:  # noqa: BLE001
            publish_gated = True
            print("[convergence] 增强链已装配，但 L4 未通过收益裁决"
                  "（publish_gated）：%s" % (exc,))
    else:
        print("[convergence] 增强层处于评估模式：仅用于对照测量，"
              "不解除生产门禁")
    from .p3_pipeline import EnhancementPipeline
    from .p3_fusion_runner import make_l4_fuser
    from .slow_path import L1Budget

    # L4Stage 的身份在构造时固定（camera/run/config）。用占位身份构造再
    # 喂真实材料会被 identity_rejected 拒绝，因此按真实身份惰性创建。
    stages = {}

    def _stage_for(context):
        event = context.get("event") or {}
        camera_id = event.get("camera_id")
        run_id = event.get("run_id")
        if not camera_id or not run_id:
            return None
        key = (camera_id, run_id)
        stage = stages.get(key)
        if stage is None:
            from .win11_l4 import L4Stage
            stage = L4Stage(camera_id, run_id, "convergence-v1")
            stages[key] = stage
        return stage

    def fuse(context, relations, summary=None):
        stage = _stage_for(context)
        if stage is None:
            return None
        return make_l4_fuser(stage, config_version="convergence-v1")(
            context, relations, summary)

    l2_runner = _build_l2_runner(venue)
    pipeline = EnhancementPipeline(enabled=True, l2_runner=l2_runner,
                                   l3_runner=None, l4_fuser=fuse,
                                   evaluation_only=evaluation_only)
    # 发布门禁状态：无收益证据时 L4 不进入正式告警（装配仍然成功）。
    pipeline.publish_gated = bool(publish_gated)
    pipeline.crop_hook = _build_crop_hook(venue)
    # L1 预算：帧数与裁图数来自场所配置；L2 的墙钟上限同样只在这里给，
    # 缺省不设（同步调用），显式配置才启用有界等待。
    l3_cfg = venue.get("l3") or {}
    l2_cfg = venue.get("l2") or {}
    pipeline.budget = L1Budget(
        max_frames=int(l3_cfg.get("onset_frames") or 3),
        max_crops=int(l2_cfg.get("max_crops_per_event") or 2),
        crop_max_side=int(l3_cfg.get("crop_max_side") or 512),
        l2_budget_s=l2_cfg.get("timeout_s"))
    return pipeline


#: 新版本创建配置时写入的策略默认标记。它的存在与否是区分"新配置"与
#: "旧配置"的唯一依据——不能靠猜，也不能靠配置文件时间戳。
POLICY_DEFAULTS_KEY = "policy_defaults"

#: 旧配置沿用 guard 时的提示语（明确告知，不静默发生）。
LEGACY_GUARD_NOTICE = (
    "此配置由旧版本创建、未填写角色，沿用旧版默认「安防（guard）」行为；"
    "如需改为中性观察，请在策略里显式设置 role=generic。")


def _cache_reuse_switch(l3_cfg, venue):
    """缓存复用资格开关（第 35 轮插件化，与 server 侧同一判定规则）。

    三态：
      - l3.confirmation.cache_reuse_enabled 显式布尔 → 按它；
      - 新配置（policy_defaults == "generic"）      → 默认**关闭**；
      - 旧配置（无标记）                            → 保持原行为（开启）。
    """
    l3_cfg = l3_cfg if isinstance(l3_cfg, dict) else {}
    venue = venue if isinstance(venue, dict) else {}
    confirmation = l3_cfg.get("confirmation")
    if not isinstance(confirmation, dict):
        confirmation = (venue.get("l3") or {}).get("confirmation") \
            if isinstance(venue.get("l3"), dict) else {}
    if isinstance(confirmation, dict):
        explicit = confirmation.get("cache_reuse_enabled")
        if isinstance(explicit, bool):
            return explicit
    return venue.get(POLICY_DEFAULTS_KEY) != "generic"


def _build_policy_config(l3_cfg, venue=None, event_db=None):
    """组装分层策略配置；没有角色与需求时返回 None（退回简单结构化提示）。"""
    l3_cfg = l3_cfg or {}
    venue = venue or {}
    policy_cfg = l3_cfg.get("policy") or venue.get("policy") or {}
    role = policy_cfg.get("role")
    requirements = policy_cfg.get("requirements") or []
    memories = policy_cfg.get("memories") or []
    if policy_cfg.get("enabled") is False:
        # 显式关闭：退回简单结构化提示（不做关注判断，也就不会主动叫人）。
        return None
    base = {"requirements": list(requirements),
            "memories": list(memories),
            "venue_note": policy_cfg.get("venue_note"),
            # 事实层：按相机检索注入，而不是把整张事实表塞进提示词。
            # 默认就用事件库：事实表与事件同库，少一个要配置的路径。
            "facts_db": policy_cfg.get("facts_db") or event_db,
            "max_facts": policy_cfg.get("max_facts") or 5}
    # 缺省角色的兼容规则（第 12 轮）：
    #   - 显式写 role：一律以它为准；
    #   - 没写 role：必须区分"旧配置"与"新配置"。旧部署过去实际按 guard
    #     运行，升级后静默变 generic 等于替用户取消了他原有的关注项——
    #     "不静默改变既有告警语义"优先于"新配置默认中性"。
    marker = venue.get(POLICY_DEFAULTS_KEY)
    is_new_config = marker == "generic"
    # 第 35 轮（五阶段原计划阶段 4）：角色模板改为可选插件，
    # **新配置默认关闭**，退回纯事实描述；旧配置保持原语义。
    #
    # 显式开关优先：role_enabled 明确写了就按它来（新旧配置都适用）。
    # 没写时按配置代次取默认：
    #   新配置（marker == "generic"）→ 关闭（默认不预设业务场景）；
    #   旧配置（无标记）            → 开启（保持它一直以来的行为）。
    # 关键区分：**显式关闭**（role_enabled=False）与**默认关闭**不同。
    #   - 显式 False：用户明确不要角色模板，连显式 role 一起关掉；
    #   - 默认关闭（新配置未配置该键）：只是没启用插件，
    #     若用户还显式写了 role，说明他就是要这个角色，按 role 走。
    explicit_role_enabled = policy_cfg.get("role_enabled")
    if explicit_role_enabled is None:
        role_enabled = not is_new_config
    else:
        role_enabled = explicit_role_enabled
    if role and explicit_role_enabled is not False:
        return dict(base, role=role, role_enabled=True)
    if not role_enabled:
        # 关闭角色模板：不注入任何角色关注项，只保留底层条款与输出契约。
        # 这是"纯事实描述"档位，不是"什么都没说"。
        return dict(base, role=None, role_enabled=False,
                    role_disabled_reason=(
                        "policy.role_enabled=false"
                        if policy_cfg.get("role_enabled") is False
                        else "new_config_default_off"))
    if is_new_config:
        # 新配置且显式打开了角色模板但没写 role：给中性 generic。
        return dict(base, role="generic", role_enabled=True)
    # 没有新标记 = 旧配置。这是**可靠**判定，不是猜测：
    # 标记由当前版本写入，任何缺标记的配置都早于本次升级，
    # 而它们过去一律按 guard 运行。保留原行为并明确提示。
    # （连 l3 段都没有的配置同样属于旧配置，不能因此静默取消关注判断。）
    return dict(base, role="guard", role_enabled=True,
                legacy_role_default=True,
                legacy_notice=LEGACY_GUARD_NOTICE)


def _l2_local_snapshot_exists(repo_id):
    """本地 HF 缓存里是否已有该模型的快照（不联网）。"""
    try:
        from huggingface_hub import try_to_load_from_cache
    except Exception:  # noqa: BLE001
        return False
    try:
        hit = try_to_load_from_cache(repo_id, "model.pth")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(hit, str) and os.path.isfile(hit)


def _build_relsgg_runner(l2_cfg):
    """RelateAnything（relsgg）后端：惰性加载，失败只记录不阻断。

    下载纪律（第 20 轮）：默认只用本地缓存，绝不自动下载；
    要联网下载必须显式写 l2.allow_download=true。
    """
    # 默认只用本地缓存；显式 allow_download 才联网。
    allow_download = l2_cfg.get("allow_download") is True
    holder = {}
    repo_id = l2_cfg.get("repo_id") or "maelic/relsgg-vits16plus"
    device = l2_cfg.get("device") or "cpu"
    topk = int(l2_cfg.get("topk") or 10)
    vocabulary = list(l2_cfg.get("vocabulary") or [])
    vocabulary_id = str(l2_cfg.get("vocabulary_id") or "relsgg")

    def runner(context):
        from .p3_l2 import run_l2
        from .p3_l2_relsgg import L2Unavailable as RelsggUnavailable
        from .p3_l2_relsgg import RelsggAdapter, load_model
        from .p3_l2 import L2Unavailable

        adapter = holder.get("adapter")
        if adapter is None:
            try:
                model = load_model(
                    repo_id=repo_id, device=device,
                    repo_path=l2_cfg.get("repo_path"),
                    allow_download=allow_download)
            except RelsggUnavailable as exc:
                raise L2Unavailable(str(exc)) from None
            adapter = RelsggAdapter(
                model=model, topk=topk,
                min_score=float(l2_cfg.get("min_score") or 0.0),
                min_pair_confidence=l2_cfg.get("min_pair_confidence"))
            holder["adapter"] = adapter
        frames = context.get("frames") or ()
        if not frames:
            raise L2Unavailable("l2_no_frame")
        boxes = context.get("l1_boxes_px") or []
        labels = context.get("l1_labels") or []
        confidences = context.get("l1_confidences") or None
        try:
            candidates, _rejected, scope = run_l2(
                adapter, frames[-1], boxes, labels, vocabulary,
                vocabulary_id=vocabulary_id, confidences=confidences,
                with_scope=True)
        except TypeError:
            # 旧适配器不接受 confidences：退回不带置信度的调用。
            candidates, _rejected, scope = run_l2(
                adapter, frames[-1], boxes, labels, vocabulary,
                vocabulary_id=vocabulary_id, with_scope=True)
        # 把支持范围交给上层：L3 要知道"这些对象的关系没算过"，
        # 而不是"算过且没有关系"（第 13 轮 L3 交接）。
        if isinstance(scope, dict):
            context["l2_scope"] = scope
        return candidates

    # 供装配断言与诊断：明确这是哪个后端（第 23 轮）。
    runner.backend_kind = "relsgg"
    return runner


def _crop_budget(venue):
    """裁图预算：来自 l2 配置，缺省用契约默认值。"""
    from .win11_l2_contract import L2Budget
    l2_cfg = venue.get("l2") or {}
    total = l2_cfg.get("max_crops_total")
    if total is None:
        return L2Budget()
    try:
        return L2Budget(max_crops_total=int(total))
    except Exception:  # noqa: BLE001
        return L2Budget()


def _recording_params(venue, camera):
    """录像参数：相机级 record_* 优先，退回场所级 recording.*。"""
    cfg = venue.get("recording") or {}
    from .config import effective_retention_days

    def pick(camera_key, venue_key, default):
        value = camera.get(camera_key)
        if value is None:
            value = cfg.get(venue_key)
        return default if value is None else value

    return {"segment_seconds": int(pick("record_segment_seconds",
                                        "segment_seconds", 600)),
            "retention_days": effective_retention_days(venue, camera),
            "cap_gb": pick("record_cap_gb", "cap_gb", None)}


#: 没有任何保留配置时事件保留的天数。
DEFAULT_EVENT_RETENTION_DAYS = 30


def _event_retention(venue, cameras):
    """事件与录像使用相同的保留天数；旧事件配置仅作兼容回退。"""
    from .config import effective_retention_days
    return {camera['id']: effective_retention_days(venue, camera) for camera in cameras}


def _recording_root(venue, data_dir=None):
    """录像根目录；相对路径按数据目录解析。

    设置页写入的是 ``storage/recordings``（相对数据目录）或它展开后的绝对
    路径。相对路径若按进程工作目录解析，从托盘/计划任务启动时会落到
    System32 之类的目录，录像看起来"开启了却什么都没有"。
    """
    cfg = venue.get("recording") or {}
    root = cfg.get("storage_root") or cfg.get("segments_root")
    if not root:
        return None
    root = str(root)
    if not os.path.isabs(root):
        base = data_dir or os.getcwd()
        root = os.path.join(base, root)
    return os.path.normpath(root)


def _build_recorders(venue, cameras, *, data_dir=None):
    """按相机 record_enabled 启动分段录像；不满足条件时说明原因。

    分段录像是事件回看的**唯一原料**：RTSP 直播没有可回溯源文件。
    """
    cfg = venue.get("recording") or {}
    if cfg.get("enabled") is not True:
        wanted = [c.get("id") for c in cameras if c.get("record_enabled")]
        if wanted:
            print("[convergence] 相机要求录像但录像总开关未启用，分段录像关闭")
        return []
    root = _recording_root(venue, data_dir)
    if not root:
        print("[convergence] 录像已启用但未配置存储目录，分段录像保持关闭")
        return []
    try:
        from .recorder import SegmentRecorder
    except Exception as exc:  # noqa: BLE001
        print("[convergence] 分段录像组件不可用（%s）" % (type(exc).__name__,))
        return []
    recorders = []
    for camera in cameras:
        if camera.get("record_enabled") is not True:
            continue
        source = camera.get("source")
        if not source:
            continue
        # 只对直播流录像：文件源本身就是源文件，再录一遍没有意义。
        if str(camera.get("source_kind") or "rtsp") != "rtsp":
            print("[convergence] 相机 %s 不是直播源，跳过分段录像"
                  % (camera.get("id"),))
            continue
        params = _recording_params(venue, camera)
        recorders.append(SegmentRecorder(
            camera.get("id"), source, storage_root=root,
            segment_seconds=params["segment_seconds"],
            retention_days=params["retention_days"],
            cap_gb=params["cap_gb"],
            # 回看要能读"正在写"的那一段，必须是分片 MP4。
            fragmented=True))
    if not recorders:
        print("[convergence] 录像已启用但没有直播相机要求录像，分段录像未启动")
    return recorders


def _build_recording_hook(venue, cameras, *, data_dir=None):
    """启用录像时返回录像引用钩子；否则 None（没有录像就没有回看）。"""
    cfg = venue.get("recording") or {}
    if cfg.get("enabled") is not True:
        return None
    root = _recording_root(venue, data_dir)
    if not root:
        print("[convergence] 未配置录像存储目录，事件回看保持关闭")
        return None
    seconds = {camera.get("id"): _recording_params(venue, camera)[
        "segment_seconds"] for camera in cameras}
    from .recording_refs import make_recording_hook
    return make_recording_hook(
        storage_root=root,
        segment_seconds_for=lambda camera_id: seconds.get(camera_id, 600))


def _observations_time_kind(observations):
    """裁图身份里的时间类型取自观测本身（最新一条），不硬编码。"""
    kind = None
    for item in observations:
        value = (item.get("time_kind") if isinstance(item, dict)
                 else getattr(item, "time_kind", None))
        if isinstance(value, str) and value:
            kind = value
    return kind or "host_receive"


def _build_crop_hook(venue):
    """拆图钩子：仅当 L2 启用时返回；无模型时不产生裁图。"""
    if (venue.get("l2") or {}).get("enabled") is not True:
        return None
    budget = _crop_budget(venue)
    max_records = int((venue.get("l2") or {}).get("max_crops_per_event") or 2)

    def hook(context, relations):
        from .p3_crop_stage import crop_stage
        frames = context.get("frames") or ()
        event = context.get("event") or {}
        camera_id = context.get("camera_id") or event.get("camera_id")
        if not frames or not camera_id or not context.get("store"):
            return None
        identity = {"camera_id": camera_id,
                    "run_id": event.get("run_id"),
                    "config_version": "convergence-v1",
                    "frame_id": "evt:%s" % (event.get("event_id"),),
                    "t_capture_ms": float(event.get("t_start") or 0.0) * 1000.0,
                    "timestamp_kind": _observations_time_kind(
                        context.get("observations") or ())}
        # 送 L3 的裁图（需要时为增强图）只放在上下文内存里，不落盘。
        model_inputs = context.setdefault("model_crops", [])
        summary = crop_stage(
            store=context.get("store"), event_id=context.get("event_id"),
            camera_id=camera_id, frame_bgr=frames[-1], identity=identity,
            candidates=relations,
            observations=context.get("observations") or (),
            budget=budget, max_records=max_records,
            model_inputs=model_inputs)
        # 只有**真正的失败**才抛错；"没有对象框"是正常降级，
        # 把它当异常会让每次无框事件都污染 last_error（已实测）。
        tolerable = {"no_object_boxes"}
        error = summary.get("error")
        if error and error not in tolerable:
            detail = summary.get("error_detail") or ""
            raise RuntimeError("crop_failed:" + str(error)
                               + (" | " + detail if detail else ""))
        return summary

    return hook


def _l2_assembly_decision(venue):
    """L2 是否尝试装配。返回 (decision, reason)。

    decision: "try" | "off"

    关键语义：**未写 l2 段 != 用户明确关闭**——两者的 reason 不同，
    日志与门禁可以据此区分「用户关的」与「出厂默认关的」。
    - 显式 enabled=false → 关闭（explicit_disable）；
    - 显式 enabled=true  → 尝试装配（explicit_enable），缺模型时在加载期报状态；
    - 新配置（policy_defaults == generic）没写 l2 段 → **默认关闭**
      （new_config_default_off）。第 20 轮曾按「未写即尝试」处理，但那等于
      替用户默认加载一个几十 MB 的关系推理模型；出厂配置现在显式写
      enabled=false（scam/win11_setup.py），缺键也不再被当成开启。
    - 旧配置（无标记）→ 关闭（legacy_not_enabled），行为与历史完全一致。
    """
    l2_cfg = venue.get("l2") or {}
    enabled = l2_cfg.get("enabled")
    if enabled is False:
        return "off", "explicit_disable"
    if enabled is True:
        return "try", "explicit_enable"
    if venue.get(POLICY_DEFAULTS_KEY) == "generic":
        return "off", "new_config_default_off"
    return "off", "legacy_not_enabled"

class L2ConfigError(ValueError):
    """L2 配置本身有错（例如写了不支持的后端名）。

    与「模型不可用」区分开：后者是运行环境问题（可用 None / L2Unavailable
    表达），前者是配置写错了，必须让用户当场看到，而不是静默换后端。
    """


L2_SUPPORTED_BACKENDS = ("relsgg", "legacy")


_GATED_LAYERS = ("l2", "l4", "superres", "habituation")


def _gate_problems_for_venue(venue):
    """检查冻结层的收益裁决，返回未通过原因列表（不抛异常）。

    第 24 轮修复：此前门禁先算 section = venue.get(layer)，再因 l2 默认
    装配把 enabled 置 True，却仍对可能是 None 的 section 调 .get()，
    于是抛 AttributeError: NoneType has no attribute get，把「没有证据」
    这条正常约束报成了崩溃。这里统一成：段缺失就用空 dict 兜底，
    裁决标准一个字不改——缺证据照样记录一条发布受限。
    """
    venue = venue or {}
    problems = []
    try:
        from .enhancement_gate import require_evidence
    except Exception as exc:  # noqa: BLE001
        return ["gate_import_failed:" + type(exc).__name__]
    for layer in _GATED_LAYERS:
        raw = venue.get(layer)
        # 段缺失 / 写成 null 都按空对象处理：这是「没配」不是「配错」。
        section = raw if isinstance(raw, dict) else {}
        enabled = section.get("enabled") is True
        if not enabled and layer == "l2":
            decision, _reason = _l2_assembly_decision(venue)
            enabled = decision == "try"
        if not enabled:
            continue
        try:
            require_evidence(layer, section.get("evidence"),
                             video_path=section.get("baseline_video"))
        except Exception as exc:  # noqa: BLE001
            problems.append("%s:%s" % (layer, exc))
    return problems

def _build_l2_runner(venue):
    """构造 L2 关系推理；模型缺失时返回 None（不伪造关系）。

    支持两种后端：
    - `backend="relsgg"`（推荐）：用 HF Hub 上的 RelateAnything 权重；
    - 旧式 repo_path + checkpoint。
    """
    l2_cfg = venue.get("l2") or {}
    # 未写 l2 段 != 明确关闭，但新配置缺键即关闭（P81 减法 B）；
    # 只有显式 enabled=true 才尝试装配。
    decision, reason = _l2_assembly_decision(venue)
    if decision != "try":
        if reason == "legacy_not_enabled":
            print("[convergence] 旧配置未启用 L2 关系")
        return None
    backend = (l2_cfg.get("backend") or "").lower()
    repo_path = l2_cfg.get("repo_path")
    checkpoint = l2_cfg.get("checkpoint")
    # 显式写了旧式路径：以它为准，绝不改走默认 relsgg 后端。
    # （无论 backend 写成什么——rel sgg/legacy/未知值——只要给了路径就优先，
    # 这是第 23 轮确立、第 25 轮保持不变既有契约。）
    if backend != "relsgg" and (repo_path or checkpoint):
        if not repo_path or not checkpoint:
            print("[convergence] l2.repo_path 与 l2.checkpoint 需成对给出")
            return None
        import os as _os
        if not _os.path.exists(repo_path) or not _os.path.exists(checkpoint):
            print("[convergence] L2 模型文件不存在；L2 关系不可用")
            return None
        return _build_legacy_l2_runner(l2_cfg, repo_path, checkpoint)
    # 第 25 轮：显式 backend=legacy 但没有任何路径 -> 配置不完整。
    # 此前会掉进末尾的默认 relsgg 分支，等于静默换后端。
    if backend == "legacy":
        raise L2ConfigError(
            "l2.backend='legacy' 但缺少 l2.repo_path 与 l2.checkpoint："
            "显式 legacy 后端必须成对给出这两个字段"
            "（或改用 backend='relsgg' / 省略 backend）")
    # 第 24 轮：显式写了不认识的后端名（且没有旧式路径）->
    # 配置错误，不得静默换后端。
    if backend and backend not in L2_SUPPORTED_BACKENDS:
        raise L2ConfigError(
            "l2.backend=" + repr(backend) + " 不受支持；可选值："
            + ", ".join(L2_SUPPORTED_BACKENDS)
            + "（或省略 backend 走默认 relsgg）")

    # 其余情况一律走 relsgg 本地后端（第 23 轮修复）：未写 l2 段 / 空段 /
    # 只写 enabled=true 都应真正装配执行器，而不是被记成
    # disabled/no_l2_runner。模型是否可用在**加载时**判定。
    return _build_relsgg_runner(l2_cfg)


def _build_legacy_l2_runner(l2_cfg, repo_path, checkpoint):
    """旧式 RelateAnything 后端（repo_path + checkpoint）。"""

    adapter_holder = {}

    def runner(context):
        from .p3_l2 import run_l2
        adapter = adapter_holder.get("adapter")
        if adapter is None:
            from .win11_l2_backend import RelateAnythingAdapter
            adapter = RelateAnythingAdapter(repo_path, checkpoint)
            adapter_holder["adapter"] = adapter
        frames = context.get("frames") or ()
        if not frames:
            raise RuntimeError("l2_no_frame")
        boxes = context.get("l1_boxes_px") or []
        labels = context.get("l1_labels") or []
        vocabulary = list(l2_cfg.get("vocabulary") or [])
        candidates, _rejected, scope = run_l2(
            adapter, frames[-1], boxes, labels, vocabulary,
            vocabulary_id=str(l2_cfg.get("vocabulary_id") or "default"),
            with_scope=True)
        if isinstance(scope, dict):
            context["l2_scope"] = scope
        return candidates

    # 供装配断言与诊断：明确这是哪个后端（第 23 轮）。
    runner.backend_kind = "legacy"
    return runner


def _l3_perf_kwargs(l3_cfg):
    """挑出显式声明的性能参数；未声明的绝不默认注入。"""
    kwargs = {}
    for key in _L3_PERF_KEYS:
        if key in l3_cfg and l3_cfg[key] is not None:
            kwargs[key] = l3_cfg[key]
    return kwargs


def _build_local_backend(l3_cfg):
    """按 l3 配置构建本地理解后端；不可用返回 None（不抛异常）。

    抽成独立函数是为了让云端分支能复用它做回退——
    否则"云端失败转本地"就没有本地实例可用。
    """
    model_path = l3_cfg.get("model_path")
    if not model_path:
        return None
    # 先回答"这套环境能不能跑本地理解"。
    # 发行包为控制体积不随带 transformers/torch，本地理解必然不可用；
    # 不在这里说清楚，用户只会看到数据库里一条条 ModuleNotFoundError，
    # 而界面上一切正常——核心功能已经全面失效却无人知晓。
    from .l3_availability import local_understanding_availability
    available, reason = local_understanding_availability()
    if not available:
        print("[convergence] 本地理解不可用：" + reason)
        return None
    try:
        from .win11_l3_backend import LocalTransformersL3Backend
    except Exception:  # noqa: BLE001
        return None
    shared = l3_cfg.get("shared_provider")
    if shared is not None:
        return shared
    # 进程隔离（l3.isolation="process"）：重模型在独立子进程里跑，
    # 卡死可强杀、崩溃不带走主服务。默认仍是进程内（不改变既有行为）。
    if str(l3_cfg.get("isolation") or "inproc").lower() == "process":
        try:
            from .win11_l3_process import SubprocessL3Backend
            backend = SubprocessL3Backend(
                model_path=model_path,
                max_new_tokens=l3_cfg.get("max_new_tokens"),
                timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
                infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
                load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
                **{key: l3_cfg[key] for key in (
                    "dtype", "precision_mode", "attention_implementation",
                    "vision_chunk_size") if l3_cfg.get(key) is not None})
            print("[convergence] 本地理解模型在独立子进程中运行")
            return backend
        except Exception as exc:  # noqa: BLE001
            print("[convergence] 子进程隔离后端不可用（%s）；回退进程内"
                  % (type(exc).__name__,))
    # 装载器选择：显式 l3.channel。hf-vlm 走标准 processor+generate，
    # 不绑定模型族；缺省（transformers）保持既有 InternVL 路径不变。
    if str(l3_cfg.get("channel") or "transformers").lower() == "hf-vlm":
        try:
            from .hf_vlm import build_hf_vision_provider
            from .win11_l3_backend import LocalTransformersL3Backend
            provider = build_hf_vision_provider({
                "model_path": model_path,
                "timeout": float(l3_cfg.get("timeout") or 120.0),
                "max_new_tokens": l3_cfg.get("max_new_tokens"),
                "dtype": l3_cfg.get("dtype") or "float32",
            })
            return LocalTransformersL3Backend(
                provider=provider,
                timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
                infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
                load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
                max_new_tokens=l3_cfg.get("max_new_tokens"))
        except Exception as exc:  # noqa: BLE001
            # 不回退默认装载器：界面读到的 channel 仍是 hf-vlm，落到 InternVL
            # 装载器就是"以为在用 A、实际用了 B"——本文件云端协议分支已就
            # 此写明同一立场。这里如实报出异常类型与消息要点，并拒绝装配。
            message = " ".join(str(exc).split())[:200]
            print("[convergence] hf-vlm 通道装配失败（%s）：%s；"
                  "不回退默认装载器，本地理解按不可用处理"
                  % (type(exc).__name__, message or "无异常信息"))
            return None
    try:
        return LocalTransformersL3Backend(
            model_path=model_path,
            max_new_tokens=l3_cfg.get("max_new_tokens"),
            timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
            infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
            load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
            **_l3_perf_kwargs(l3_cfg))
    except Exception as exc:  # noqa: BLE001
        # 只说异常类名等于没说。dtype 与 channel 这一对配错是本路径最常见的
        # 失败原因，而两者都是配置值——不写出来，用户看到的只有一句
        # “本地理解后端不可用”，既分不清是精度问题还是通道问题，也不知道
        # 该改哪一个。两个值都是配置项（不含路径与凭据），直接进日志。
        message = " ".join(str(exc).split())[:200]
        print("[convergence] 本地理解后端不可用（%s）：%s；"
              "装载方式（l3.channel）=%s，计算精度（l3.dtype）=%s"
              % (type(exc).__name__, message or "无异常信息",
                 l3_cfg.get("channel") or "transformers",
                 l3_cfg.get("dtype") or "float32"))
        return None


def _warn_if_low_accuracy_detector(detector):
    """加载时提示检测器的已知局限，不静默采用。

    依据：RTMDet 在人工真值对照里有人帧漏检 11%（人贴画面边缘、身体被裁掉
    一半时容易漏），躺倒/跪伏也漏。安防最关心倒地，所以必须说清它只能算
    “可用”，不得据此宣称具备跌倒检测能力——提示而不是假装没问题。
    """
    name = type(detector).__name__
    if name == "RTMDet":
        print("[convergence] 检测器 RTMDet：人贴画面边缘/身体被裁时可能漏检，"
              "躺倒跪伏也有漏检；不具备跌倒检测能力。")
        return True
    if name == "YoloOnnxDetector":
        print("[convergence] 检测器 YOLO（自备权重）：其许可证由你自行确认，"
              "不随包分发。")
        return True
    return False


def build_runtime(venue, cameras, *, event_db, stop_event=None,
                  merge_gap_s=10.0, quiesce_s=30.0, habituation=None,
                  bus=None, baseline_db=None, media_runs=None):
    """唯一装配路径：检测、理解模型与通知出口都只在这里接线。

    main() 与 run_from_config() 必须共用本函数；任何一处另建运行时都会
    造成“配置了模型却不理解”的入口漂移（已实测复现）。

    media_runs 给定时是文件分析：不录像、不推送外部通知（分析的是过去
    的画面，推送会误导人），其余检测/理解装配与实时完全一致。
    """
    analyzing = bool(media_runs)
    from .convergence_detection import CameraDetection

    def _detection_factory(camera):
        det_cfg = camera.get("detector") or {}
        # 显式 engine=none 表示明确不要检测器（即使配了模型路径）。
        if det_cfg.get("engine") == "none":
            return CameraDetection(camera, None)
        if not det_cfg.get("model"):
            return CameraDetection(camera, None)
        # 自动识别模型格式：RTMDet / YOLO 都能直接用，不必先查文档填
        # engine 字段（填错会静默跑不动）。识别失败按无检测器处理并
        # 记录原因，绝不静默假装在检测。
        # 第 47 轮：不再吞异常。此前 except Exception 后直接 return None，让
        # 缺失文件/未知权重/类别不兼容全部表现成"正常启动但始终空检测"，
        # 用户在工作台只看到"在线（有画面）"，永远等不到告警。
        # 现在统一走 plan_detector：成功或失败都带能力状态与固定原因。
        from .detector_factory import plan_detector
        plan = plan_detector(
            det_cfg["model"],
            conf=det_cfg.get("conf"),
            classes=det_cfg.get("classes", DEFAULT_PERSON_CLASSES),
            input_size=det_cfg.get("input_size"))
        if not plan.ok:
            print("[convergence] 相机 %s 检测不可用（%s）：%s"
                  % (camera.get("id"), plan.issue or "unknown",
                     plan.detail or ""))
            failed = CameraDetection(camera, None)
            failed.detector_plan = plan
            return failed
        _warn_if_low_accuracy_detector(plan.detector)
        ok = CameraDetection(camera, plan.detector)
        ok.detector_plan = plan
        return ok

    understanding_provider = None
    understanding_model_ref = None
    l3_cfg = venue.get("l3") or {}
    # 理解调度已改为"同事件合并不排队"（2026-11-14）：不再有固定间隔
    # 节流——旧 l3.min_interval_s 的"间隔内丢弃"语义已删除，素材一律
    # 并入该事件未开始的调用，或塌缩成唯一一条跟进调用。
    # 云端分支：配置界面早就能选"云端图片理解"，但理解链此前只装配本地后端，
    # 云端配置被静默忽略——用户配好服务商与密钥、界面显示已启用，
    # 实际一条描述都不会产生。这里补齐装配。
    if l3_cfg.get("enabled") is True and l3_cfg.get("provider") == "cloud":
        try:
            from .cloud_l3 import build_cloud_backend
            cloud_backend, reason = build_cloud_backend(l3_cfg)
        except Exception as exc:  # noqa: BLE001
            cloud_backend, reason = None, type(exc).__name__
        if cloud_backend is None:
            print("[convergence] 云端理解未启用：%s；基础事件照常" % (reason,))
            understanding_model_ref = None
        else:
            understanding_provider = cloud_backend
            understanding_model_ref = cloud_backend.model_ref
            print("[convergence] 云端理解已启用：%s" % (
                l3_cfg.get("model") or "?",))
            # 云端依赖外网，而网络抖动/额度耗尽/密钥过期都会让它连续失败。
            # 配了本地模型时挂上回退：云端熔断期间自动转本地，
            # 而不是让理解能力整个消失。
            local_backend = _build_local_backend(l3_cfg)
            if local_backend is not None:
                try:
                    from .l3_fallback import FallbackVisionBackend
                    understanding_provider = FallbackVisionBackend(
                        cloud_backend, local_backend,
                        fail_threshold=int(
                            l3_cfg.get("fallback_after_failures") or 3),
                        cooldown_s=float(
                            l3_cfg.get("fallback_cooldown_s") or 300.0))
                    understanding_model_ref = (
                        "%s|fallback:%s" % (cloud_backend.model_ref,
                                            local_backend.model_ref))
                    print("[convergence] 已挂载本地回退：云端连续失败后自动转本地")
                except Exception as exc:  # noqa: BLE001
                    print("[convergence] 本地回退未挂载（%s）；仅用云端"
                          % (type(exc).__name__,))
    if l3_cfg.get("enabled") is True and l3_cfg.get("provider", "local") == "local":
        model_path = l3_cfg.get("model_path")
        if not model_path:
            print("[convergence] l3.enabled 需要显式 model_path；理解保持关闭")
        else:
            try:
                # 允许注入已建好的 provider：连续跑多个场景时复用同一实例。
                # 反复新建会不断累积 RSS（大模型内存不归还操作系统，
                # 即使对象已被回收），实测连跑十个场景后某次加载失败。
                understanding_provider = _build_local_backend(l3_cfg)
                if understanding_provider is None:
                    raise RuntimeError("local_backend_unavailable")
                understanding_model_ref = "local:%s" % (model_path,)
                # 首调用实测 16.4s、稳态约 5s：启动时预热，把加载开销从
                # 第一个真实事件里移走；预热失败只提示，不阻断启动。
                warm = getattr(understanding_provider, "warmup", None)
                if callable(warm):
                    result = warm()
                    if not result.get("ok"):
                        print("[convergence] 模型预热失败（%s）；首个事件会"
                              "承担加载开销" % (result.get("error"),))
            except Exception as exc:  # noqa: BLE001
                print("[convergence] 本地理解模型不可用（%s）；基础事件照常"
                      % (type(exc).__name__,))
                understanding_provider = None

    # 录像根目录可能是相对数据目录的写法，起运行时统一按事件库目录解析。
    data_dir = os.path.dirname(os.path.abspath(str(event_db))) if event_db else None
    runtime = ConvergenceRuntime(
        cameras, event_db=event_db, stop_event=stop_event,
        merge_gap_s=merge_gap_s, quiesce_s=quiesce_s,
        detection_factory=_detection_factory,
        understanding_provider=understanding_provider,
        understanding_model_ref=understanding_model_ref,
        # 首版理解的帧预算：实测 1 帧 4.4s / 2 帧 6.8s / 3 帧 15.5s。
        onset_frame_limit=int(l3_cfg.get("onset_frames") or 3),
        # 叙事层默认关闭：每次多一次模型调用，属成本取舍。
        narrative_enabled=l3_cfg.get("narrative") is True,
        # 一次调用多要几样（人数/姿态/关系）：默认开启，因为不增加调用次数。
        structured_prompt=l3_cfg.get("structured") is not False,
        # 分层策略：角色 + 用户需求 + 场所记忆（见 semantic_policy）。
        policy=_build_policy_config(l3_cfg, venue, event_db=event_db),
        # 第 61 轮（C1）：长事件增量参数由场所配置真正传入生产运行时。
        # 缺省关闭，行为与既有版本一致；数值不写死在代码里。
        incremental_cfg=(l3_cfg.get("incremental")
                         if isinstance(l3_cfg.get("incremental"), dict)
                         else None),
        # 第 61 轮（C2）：磁盘侧有界材料保留上限同样来自场所配置。
        # 未配置则不启用（既有行为不变），degraded 由 stats 如实暴露。
        retention_cfg=(venue.get("material_retention")
                       if isinstance(venue.get("material_retention"), dict)
                       else None),
        recording_hook=(None if analyzing
                        else _build_recording_hook(venue, cameras,
                                                   data_dir=data_dir)),
        habituation=habituation,
        bus=bus,
        # 分段录像是事件回看的原料：按相机 record_enabled 起，由运行时统一
        # 启停、跨日轮换与保留清理。
        recorders=[] if analyzing else _build_recorders(venue, cameras,
                                                        data_dir=data_dir),
        event_retention=({} if analyzing
                         else _event_retention(venue, cameras)),
        enhancement=_build_enhancement(venue),
        notify_cfg=None if analyzing else (venue.get("notify") or None),
        media_runs=media_runs)
    # 环境基线在旧库里（新事件库没有这些表）：显式传入，
    # 供自动建立与注意力排序使用；检测门控只看画面变化，不读它。
    runtime.baseline_db_path = baseline_db
    # 暴露理解模型：环境识别需要复用同一个模型实例（不重复加载），
    # 也避免调用方去猜内部变量。
    runtime.understanding_provider = understanding_provider
    return runtime


def _local_environment_provider(venue, understanding_provider):
    """把本地理解模型包装成环境识别通道；拿不到就返回 None（走原通道）。

    为什么绕这一层：环境识别默认通道要求本机运行外部服务，
    未安装时基线建不起来，门控因此永不生效。项目本身已经加载了
    本地理解模型，直接复用即可让基线可建、且数据不出本机。

    纪律：模型不可用时返回 None，绝不用假数据凑一份"基线"。
    """
    model = understanding_provider
    if model is None:
        return None
    try:
        from .environment_local import LocalProseEnvironment
        return LocalProseEnvironment(model)
    except Exception:  # noqa: BLE001
        return None

def _auto_establish_baselines(server, runtime, cameras, *,
                               wait_s=20.0, timeout_s=60.0):
    """为缺少环境基线的相机自动建立一次（后台线程，slow系统不阻塞启动）。

    为什么需要：基线供注意力排序等消费方使用，此前只能由管理员在工作台
    手动点击建立，命令行/无人值守运行时会永远不建立。注意：检测门控
    只看画面变化，与基线是否就绪无关（2026-11-14 起两者解耦）。

    纪律：
    - 只有**确实缺少基线**的相机才建立，绝不覆盖既有有效版本；
    - 等首帧可用（相机刚启动时可能还没有画面），超时则放弃并如实提示；
    - 后台执行，失败只记一条提示，不影响值守主链。
    """
    db_path = getattr(runtime, "baseline_db_path", None)
    if not db_path:
        return

    def _worker():
        from .db import connect as _connect
        from .db import environment_baseline_status, init_schema
        # 旧库可能还不存在（首次启动）。连接只创建空文件、不建表，
        # 直接查询会报 "no such table: meta" 并被异常分支静默跳过，
        # 结果就是基线永远建不起来、门控永远不生效。这里必须先建表。
        try:
            bootstrap = _connect(db_path)
            try:
                init_schema(bootstrap)
            finally:
                bootstrap.close()
        except Exception as exc:  # noqa: BLE001
            print("[convergence] 环境基线库不可用（%s）；环境基线保持未建立"
                  % (type(exc).__name__,))
            return
        for camera in cameras:
            camera_id = camera.get("id")
            if not camera_id:
                continue
            try:
                conn = _connect(db_path)
                try:
                    status = environment_baseline_status(conn, camera_id)
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                continue
            if status.get("state") == "ready":
                continue        # 已有有效基线，绝不覆盖
            deadline = time.time() + wait_s
            while time.time() < deadline:
                try:
                    if getattr(server, "monitors", {}).get(camera_id) is not None:
                        break
                except Exception:  # noqa: BLE001
                    break
                time.sleep(0.5)
            # 建立基线是工作台**状态对象**的方法，不在服务器对象上。
            # 此前查服务器上不存在的方法后直接 return，导致函数静默退出、
            # 基线永远建不起来。
            target = server
            if not callable(getattr(target, "establish_environment_baseline",
                            None)):
                target = getattr(server, "state", None)
            establish = getattr(target, "establish_environment_baseline", None)
            if not callable(establish):
                print("[convergence] %s 环境基线无法自动建立（工作台未提供建立入口）"
                      % (camera_id,))
                continue
            try:
                state, _payload = establish(camera_id)
            except Exception as exc:  # noqa: BLE001
                print("[convergence] %s 环境基线建立失败（%s）"
                      % (camera_id, type(exc).__name__))
                continue
            if state == "ok":
                print("[convergence] %s 环境基线已建立"
                      % (camera_id,))
            else:
                print("[convergence] %s 环境基线未建立（%s）"
                      % (camera_id, state))

    thread = threading.Thread(target=_worker, name="baseline-bootstrap",
                              daemon=True)
    thread.start()


def _merge_saved_zones(cameras, primary_db, *, legacy_db=None):
    """把工作台保存的圈选并进相机配置（工作台 zones 表 → 运行时相机配置）。

    为什么需要：工作台把圈选存在 zones 表，而收敛链按 cameras 里的 zones
    建 CameraDetection。两条路不合并的话，界面能保存、能回显，规则却永远
    不生效——用户会以为"圈了但没用"。读取失败只打印原因，不改配置：
    区域是增强项，不能让整个值守起不来。

    第 41/42 轮修正（与 WorkbenchState.zone_config 共用 zones.resolve_zone_set，
    保证「编辑器里看到的」和「检测器实际跑的」永远一致）：

    1. 用本次实例的库（primary_db = event_db），不再固定读旧库——默认库和
       自定义 --db 下两者不是同一文件，保存的区域会读不到。
    2. 逐相机回退：本次实例库 → 旧库 → 档案。某层有行就以该行为准。
    3. 「已保存空列表」是有效结果：用户明确清空后，不得被档案旧区域填回，
       否则旧区域的规则会继续触发。
    """
    from .zones import resolve_zone_set

    for camera in cameras:
        camera_id = camera.get("id")
        if not camera_id:
            continue
        archive = camera.get("zones") or []
        zones, source = resolve_zone_set(
            camera_id, [primary_db, legacy_db], archive)
        if source == "none":
            # 三层都没有该相机的记录：保持档案原样（可能根本没有 zones 键）。
            # 给从未保存过区域的相机塞一个空数组，会让"还没配"和"明确清空"
            # 在下游无法区分。
            continue
        camera["zones"] = zones


def analyze_run_identity(path):
    """同一文件（路径+大小+修改时间）→ 同一运行号与分析相机号。

    重跑同一文件得到同一运行号：时间锚点沿用、观察按身份去重，
    中断后重跑只补没做完的部分，不产生重复事件。
    """
    import hashlib
    full = os.path.abspath(str(path))
    info = os.stat(full)
    key = "%s|%d|%d" % (os.path.normcase(full), info.st_size,
                        info.st_mtime_ns)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return {"path": full, "run_id": "analyze:" + digest[:16],
            "camera_id": "file-" + digest[:8],
            "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def resolve_media_anchor(path, *, start_time=None, existing_run=None,
                         clock=time.time):
    """文件分析的时间锚点 → (锚点墙钟, 时间类型, 来源)。

    - 已有同一运行：沿用它的锚点（重跑一致）；
    - 显式给出开始时间：可信，media_attested；
    - 我们自己录像器的分段文件名（seg_YYYYmmdd-HHMMSS.mp4）：可信；
    - 否则：分析开始的墙钟，media_relative（只保证片内相对时间）。
    文件修改时间/容器元数据不作为可信起点。
    """
    if existing_run is not None and existing_run["media_anchor"] is not None:
        return (float(existing_run["media_anchor"]),
                existing_run["time_kind"],
                existing_run["start_source"] or "previous_run")
    if start_time is not None:
        return float(start_time), "media_attested", "explicit"
    from .recorder import seg_start_time
    named = seg_start_time(path)
    if named is not None:
        return float(named), "media_attested", "segment_name"
    return float(clock()), "media_relative", "analysis_start"


def _parse_start_time(text):
    """--start-time：本地时间 'YYYY-mm-dd HH:MM:SS' 或纪元秒。"""
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(text, fmt))
        except ValueError:
            continue
    raise ValueError("无法解析开始时间：%s（用 YYYY-mm-dd HH:MM:SS）" % (text,))


def analyze_file(venue, path, *, event_db, camera_id=None, start_time=None,
                 stop_event=None, merge_gap_s=10.0, quiesce_s=30.0,
                 runtime_factory=None):
    """分析一个视频文件：尽快读完一遍，事件按媒体时钟落进同一个事件库。

    camera_id 只选用哪路相机的配置（区域、检测器、VUS 参数）作模板；
    事件的相机号固定是 file-<文件指纹>，不与实时相机的开放事件冲突。
    返回 {"state", "run_id", "camera_id", "time_kind", "frames"}。
    """
    identity = analyze_run_identity(path)
    cameras = [c for c in venue.get("cameras", []) if c.get("enabled", True)]
    template = None
    if camera_id is not None:
        template = next((c for c in venue.get("cameras", [])
                         if c.get("id") == camera_id), None)
        if template is None:
            raise ConvergenceStartupError("找不到相机配置：%s" % (camera_id,))
    elif cameras:
        template = cameras[0]
    camera = {key: value for key, value in (template or {}).items()
              if key not in ("record_enabled", "detect_source")}
    camera.update({"id": identity["camera_id"], "source": identity["path"],
                   "source_kind": "file", "enabled": True})
    store = EventStore(event_db)
    try:
        existing = store.get_run(identity["run_id"])
    finally:
        store.close()
    result = {"run_id": identity["run_id"],
              "camera_id": identity["camera_id"]}
    if existing is not None and existing["state"] == "completed":
        result.update({"state": "already_completed",
                       "time_kind": existing["time_kind"],
                       "frames": existing["frames"]})
        return result
    anchor, time_kind, start_source = resolve_media_anchor(
        identity["path"], start_time=start_time, existing_run=existing)
    media_runs = {identity["camera_id"]: {
        "run_id": identity["run_id"], "anchor": anchor,
        "time_kind": time_kind, "path": identity["path"]}}
    factory = runtime_factory or build_runtime
    runtime = factory(venue, [camera], event_db=event_db,
                      stop_event=stop_event, merge_gap_s=merge_gap_s,
                      quiesce_s=quiesce_s, media_runs=media_runs)
    runtime.store.begin_run(
        identity["run_id"], identity["camera_id"], mode="analyze",
        time_kind=time_kind, media_anchor=anchor,
        start_trusted=time_kind == "media_attested",
        start_source=start_source, source_ref=identity["path"],
        payload={"template_camera": (template or {}).get("id"),
                 "size": identity["size"],
                 "mtime_ns": identity["mtime_ns"]})
    runtime.start()
    try:
        while not runtime.media_done.wait(0.5):
            if runtime.stop_event.is_set():
                break
    except KeyboardInterrupt:
        pass
    finally:
        runtime.stop()
    outcome = runtime.media_results.get(identity["camera_id"]) or {}
    result.update({"state": outcome.get("state", "interrupted"),
                   "time_kind": time_kind,
                   "frames": outcome.get("frames", 0)})
    return result


def analyze_cameras(venue):
    """配置里 file_mode="analyze" 的相机：它们的文件读完一遍即收尾，
    不进实时运行时。"""
    return [c for c in venue.get("cameras", [])
            if c.get("enabled", True) and c.get("file_mode") == "analyze"]


def analyze_configured(venue, cameras, *, event_db, stop_event=None,
                       merge_gap_s=10.0, quiesce_s=30.0, analyze=None):
    """逐个分析 file_mode="analyze" 的相机文件；返回每个文件的结果。

    相机自己的配置（区域、检测器）作模板；file_start_time 是可选的开头
    真实时间。单个文件失败只记录，不影响其它文件。
    """
    analyze = analyze or analyze_file
    results = []
    for camera in cameras:
        if stop_event is not None and stop_event.is_set():
            break
        path = camera.get("source")
        try:
            if not path or not os.path.isfile(path):
                raise ValueError("视频文件不存在")
            result = analyze(
                venue, path, event_db=event_db, camera_id=camera["id"],
                start_time=_parse_start_time(camera.get("file_start_time")),
                stop_event=stop_event, merge_gap_s=merge_gap_s,
                quiesce_s=quiesce_s)
        except (ConvergenceStartupError, ValueError, OSError) as exc:
            result = {"state": "failed", "error": str(exc)}
        result["config_camera"] = camera["id"]
        print("[convergence] 文件分析 %s（%s）：运行 %s，时间 %s，帧 %s%s"
              % (result.get("state"), camera["id"], result.get("run_id"),
                 result.get("time_kind"), result.get("frames"),
                 ("，" + result["error"]) if result.get("error") else ""))
        results.append(result)
    return results


from .instance_lock import single_instance


@single_instance
def main(argv=None, *, edition=None, stop_event=None, lifecycle_hook=None):
    """收敛主链产品入口（Win11 默认）。

    支持与旧入口一致的关键参数：--config/--db/--host/--port/--no-workbench。
    桌面壳通过 stop_event 请求停机、通过 lifecycle_hook 接收 ready/stopping/
    stopped 事实事件（与旧入口签名一致，壳无需分支）。
    """
    import argparse

    def _lifecycle(event, **fields):
        """只上报事实；钩子异常绝不改变停机语义。"""
        if lifecycle_hook is None:
            return
        try:
            lifecycle_hook(event, **fields)
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="Win11 收敛主链（VUS 观察 → 统一事件）")
    parser.add_argument("--config", required=True)
    parser.add_argument("--db", default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8600)
    parser.add_argument("--no-workbench", action="store_true")
    parser.add_argument("--seconds", type=float, default=None,
                        help="受控验收运行时长；省略则等待 Ctrl+C")
    parser.add_argument("--merge-gap", type=float, default=10.0)
    parser.add_argument("--quiesce", type=float, default=30.0)
    parser.add_argument("--legacy", action="store_true",
                        help="仅用于对照验收：走旧运行时（不作为产品默认）")
    parser.add_argument("--analyze", default=None, metavar="视频文件",
                        help="分析一个视频文件（尽快读完一遍，事件写入同一事件库）")
    parser.add_argument("--camera", default=None,
                        help="--analyze 时沿用哪路相机的配置（区域/检测器）")
    parser.add_argument("--start-time", default=None,
                        help="--analyze 时视频开头的真实时间"
                             "（YYYY-mm-dd HH:MM:SS，本地时间）")
    args, _unknown = parser.parse_known_args(argv)
    # 第 47 轮：argparse 取最后一个取值，而实例锁取第一个。同一条命令出现
    # 两个不同目录的 --db / 两个不同档案的 --config 时，锁与运行时会指向
    # 不同位置。这里明确拒绝，保证三者看到同一份解析结果。
    from .instance_lock import DuplicatePathArg, single_path_arg
    try:
        single_path_arg(argv, '--db')
        single_path_arg(argv, '--config')
    except DuplicatePathArg as exc:
        print('[convergence] 拒绝启动：' + str(exc))
        print('[convergence] 同一路径参数只能指定一次；请只保留一个取值后重试。')
        return 5

    if args.legacy:
        from .nvr import main as legacy_main
        return legacy_main(argv, edition="win11")

    from .editions import WIN11_WORKSTATION
    from .server import WorkbenchServer, WorkbenchState

    # 首次接入向导只由 win11.py 入口负责；收敛入口只消费已存在的配置，
    # 不重复触发向导（否则测试/桌面壳会二次弹窗并挂起）。
    event_db = args.db or default_event_db(WIN11_WORKSTATION.default_db())
    # SQLite 不会为不存在的父目录建库；首次启动必须显式创建数据目录。
    # 注意：打包后 sys.executable 指向包内 exe，而这里的 event_db 是用户路径，
    # 必须原样使用绝对路径，不能依赖进程 cwd。
    event_db = os.path.abspath(event_db)
    # 第 43 轮：旧库路径在入口**取一次**，同时交给启动恢复和工作台。
    # 此前工作台自己 try 导入 WIN11_WORKSTATION（那个名字只在函数内导入，
    # 模块并不导出），失败被 except 吞掉 → 工作台静默跳过旧库。
    # 于是升级期检测器按旧库的 A 跑、编辑器却显示档案的 C。
    legacy_zone_db = WIN11_WORKSTATION.default_db()
    try:
        data_dir = os.path.dirname(event_db)
        os.makedirs(data_dir, exist_ok=True)
        # SQLite 打开失败时错误很含糊（unable to open database file）；启动前
        # 显式探测目录写入能力，给出可操作原因，而不是让用户面对通用错误码。
        #
        # 第 47 轮：用**独占创建的唯名临时文件**探测。此前固定名
        # .write-probe 用 "w" 打开，会截断并删除用户目录里同名文件——
        # 发生在读相机配置之前，后续启动失败也救不回那份数据。
        import tempfile
        fd, probe = tempfile.mkstemp(prefix=".write-probe-",
                                    dir=data_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("ok")
        finally:
            # 只清理本次自己创建的那个文件。
            try:
                os.unlink(probe)
            except OSError:
                pass
    except OSError:
        print("[convergence] 数据目录不可写：" + data_dir)
        print("[convergence] 请把 --db 指向当前用户可写的目录，或修复该目录权限。")
        if os.environ.get("SCAM_DEBUG_TRACEBACK") == "1":
            import traceback
            traceback.print_exc()
        return 1
    import json
    from .config import validate_venue
    try:
        with open(args.config, encoding="utf-8-sig") as handle:
            venue = json.load(handle)
    except (OSError, ValueError) as exc:
        print("[convergence] 无法读取场所档案：" + type(exc).__name__)
        return 1
    errors = validate_venue(venue)
    if errors:
        print("[convergence] 场所档案不合法：" + "; ".join(errors))
        return 1
    # 阶段 4：冻结层的收益裁决。
    # 第 24 轮：交给 _gate_problems_for_venue 统一处理段缺失（此前对
    # None 调 .get() 会抛 AttributeError，把“没证据”报成崩溃）。
    # 裁决标准不变：缺证据仍记一条发布受限，只是不再中断启动。
    gate_problems = _gate_problems_for_venue(venue)
    for problem in gate_problems:
        print("[convergence] 冻结层未通过收益裁决（发布受限）：" + problem)
    if args.analyze:
        try:
            start_time = _parse_start_time(args.start_time)
            if not os.path.isfile(args.analyze):
                print("[convergence] 视频文件不存在")
                return 1
            result = analyze_file(
                venue, args.analyze, event_db=event_db,
                camera_id=args.camera, start_time=start_time,
                stop_event=stop_event, merge_gap_s=args.merge_gap,
                quiesce_s=args.quiesce)
        except (ConvergenceStartupError, ValueError) as exc:
            print("[convergence] 文件分析未启动：" + str(exc))
            return 2
        print("[convergence] 文件分析 %s：运行 %s，相机 %s，时间 %s，帧 %s"
              % (result["state"], result["run_id"], result["camera_id"],
                 result.get("time_kind"), result.get("frames")))
        return 0 if result["state"] in ("completed",
                                        "already_completed") else 3
    # 配置里 file_mode="analyze" 的相机按文件分析处理，不进实时运行时。
    to_analyze = analyze_cameras(venue)
    analyze_ids = {c["id"] for c in to_analyze}
    cameras = [c for c in venue.get("cameras", [])
               if c.get("enabled", True) and c["id"] not in analyze_ids]
    if to_analyze and not cameras:
        results = analyze_configured(
            venue, to_analyze, event_db=event_db, stop_event=stop_event,
            merge_gap_s=args.merge_gap, quiesce_s=args.quiesce)
        done = ("completed", "already_completed")
        return 0 if all(r.get("state") in done for r in results) else 3
    if not cameras:
        print("[convergence] 没有已启用相机")
        return 1
    # 工作台保存的圈选在旧库 zones 表里，而收敛链按相机配置读区域。
    # 不合并的话：界面能存、能显示，规则却永远不生效（实测——区域配置
    # 保存后重启仍然“没有区域”）。以工作台保存的为准，档案作兜底。
    # 第 41 轮：必须用本次实例的 event_db。
    # 此前固定读 WIN11_WORKSTATION.default_db()（旧库），而工作台把区域写进
    # event_db：默认库与自定义 --db 下两者是不同文件，于是“界面保存成功、
    # 检测器按档案里的旧区域运行”。
    _merge_saved_zones(cameras, event_db,
                       legacy_db=legacy_zone_db)

    # 习惯化缓存：工作台确认与理解链路共享同一实例。
    bus = None
    try:
        from .convergence_bus import ConvergenceBus
        bus = ConvergenceBus()
    except Exception:  # noqa: BLE001
        bus = None
    habituation_cache = None
    # main() 作用域里没有 l3_cfg，从 venue 取（与 build_runtime 同一来源）。
    cache_reuse_enabled = _cache_reuse_switch(venue.get("l3") or {}, venue)
    if cache_reuse_enabled:
        try:
            from .p4_habituation import HabituationCache
            # 绑定事件库：确认结果写入 pattern_cache，重启后仍可命中。
            habituation_cache = HabituationCache(event_db=event_db)
        except Exception:  # noqa: BLE001
            habituation_cache = None
    # 关闭时不构造缓存：不复用=不查表也不写表，退回每次重新理解。
    # 注意这只关"要不要尝试复用"；即使开启，can_reuse() 仍要求指纹一致，
    # 未确认条目永远不会被复用。
    state = None
    server = None
    if not args.no_workbench:
        # 传入场所档案路径：工作台因此可以直接读写理解配置，
        # 不必再另起一个临时向导服务（方案 P0-4）。
        # 工作台读的库必须与运行时写的库是同一个文件（本轮根因）：
        # 此前用 WIN11_WORKSTATION.default_db()（旧库），而运行时写 event_db，
        # 两者是不同文件；在隔离/迁移环境下旧库父目录不存在时，
        # 工作台所有 _conn() 都会 OperationalError。
        state = WorkbenchState(event_db, config_path=args.config,
                                legacy_db=legacy_zone_db)
        state.convergence_db = event_db
        # 环境识别的理解后端在运行时启动后接上（复用同一个模型实例，
        # 见下方 _local_environment_provider），这里不另建第二份模型。
        try:
            from .instance_lock import bind_workbench, _active, entry_root
            server = bind_workbench(WorkbenchServer, state,
                                     root=_active.get() or entry_root(argv),
                                     host=args.host, port=args.port,
                                     habituation=habituation_cache, bus=bus)
            args.port = server.server_port
        except OSError as exc:
            print("[convergence] 工作台启动失败：" + str(exc))
            return 1

    # 与 run_from_config 共用同一装配函数：模型/检测/通知接线只写一处，
    # 避免两条路径漂移（此前 main() 另建一套，导致配置了模型也不理解）。
    try:
        runtime = build_runtime(
            venue, cameras, event_db=event_db,
            merge_gap_s=args.merge_gap, quiesce_s=args.quiesce,
            habituation=habituation_cache, bus=bus,
            # 环境基线在旧库里：门控据此判断是否必须检测。
            baseline_db=WIN11_WORKSTATION.default_db()).start()
    except L2ConfigError as exc:
        # 第 25 轮：配置写错必须当场说清楚，不能打印未处理堆栈，
        # 也不能降级成“L2 静默关闭”（那会让人以为功能已生效）。
        print("[convergence] 配置错误（l2 段）：" + str(exc))
        print("[convergence] 请修正场所档案里的 l2.backend / repo_path / "
              "checkpoint 后重试；本次未启动任何相机。")
        if server is not None:
            server.server_close()
        return 2
    except ConvergenceStartupError as exc:
        print("[convergence] 启动失败：" + str(exc))
        if server is not None:
            server.server_close()
        return 2

    # 运行时内存态挂到工作台：否则 /api/cameras 为空、/api/frame 恒 404、
    # /api/health 提示“尚未接线相机状态”。
    if state is not None:
        state.runtime = runtime
        # 环境识别复用同一个本地理解模型：默认通道依赖本机外部服务，
        # 未安装时基线建不起来、按变化跳过检测从不生效。模型不可用时
        # 不动原通道，行为零变化。
        _env_provider = _local_environment_provider(
            venue, getattr(runtime, 'understanding_provider', None))
        if _env_provider is not None:
            state.environment_provider = _env_provider
    server_thread = None
    if server is not None:
        server_thread = threading.Thread(target=server.serve_forever,
                                         daemon=True)
        server_thread.start()
        print("[convergence] 工作台: http://%s:%d" % (args.host, args.port))
        _auto_establish_baselines(server, runtime, cameras)

    print("[convergence] 已启动 %d 路相机；事件库 %s"
          % (len(cameras), event_db))
    if to_analyze:
        # 与实时相机并行：文件逐个分析，写同一个事件库，随运行时一起停。
        # 第 36 轮：登记到 runtime，停机时有界等待它退出——
        # 否则可能在分析结果写完之前就报告正常退出。
        analyze_thread = threading.Thread(
            target=analyze_configured, name="convergence-file-analyze",
            args=(venue, to_analyze),
            kwargs={"event_db": event_db, "stop_event": runtime.stop_event,
                    "merge_gap_s": args.merge_gap,
                    "quiesce_s": args.quiesce},
            daemon=True)
        analyze_thread.start()
        try:
            runtime.register_aux_thread(analyze_thread)
        except AttributeError:          # 兼容不支持登记的旧运行面
            pass
    # 桌面壳同源联动：ready 让 C# 顶栏进入“运行中”，stopping/stopped 收敛退出态。
    # http_ready：工作台端口已可访问，C# 此时再打开浏览器不会撞连接失败。
    if server is not None:
        _lifecycle("http_ready", host=args.host, port=args.port,
                   url="http://%s:%d" % (args.host, args.port))
    _lifecycle("ready", host=args.host, port=args.port,
               cameras=len(cameras), db=event_db)
    # 顶栏要显示真实状态，而不是"未知"。运行时本来就有这些信息：
    # 相机是否出图看 snapshot()，用的是哪个理解模型看理解链的 model_ref。
    # 拿不到就如实标 unavailable / none——不冒充已接线。
    health_source = "unavailable"
    online_cameras = 0
    try:
        rows = (runtime.snapshot() or {}).get("cameras") or []
        if rows:
            health_source = "runtime"
            online_cameras = sum(1 for row in rows if row.get("online"))
    except Exception:  # noqa: BLE001
        health_source = "unavailable"
    # 三种情况必须分开说：没配理解模型 / 配了但说不清 / 具体是哪个。
    # 理解链在未配置时把 model_ref 记为 "unknown"，直接透传会让顶栏
    # 一直显示"未知"，看不出到底是没配还是出了问题。
    try:
        provider = getattr(runtime, "understanding_provider", None)
        if provider is None:
            model_note = "none"
        else:
            model_note = (getattr(runtime.understanding, "model_ref", None)
                          or "unknown")
    except Exception:  # noqa: BLE001
        model_note = "unknown"
    _lifecycle("runtime_state", running=True, cameras=len(cameras),
               cameras_online=online_cameras,
               camera_health_source=health_source, models=model_note,
               workbench=server is not None, db=event_db)
    external_stop = stop_event

    def _report_state():
        """按当前真实状态重报一次运行态。

        只发一次启动快照的话，顶栏的相机状态会永远停在启动那一刻——
        相机后来掉线也不会变，正是要消灭的"假在线/假离线"。
        """
        try:
            rows = (runtime.snapshot() or {}).get("cameras") or []
            source = "runtime" if rows else "unavailable"
            online = sum(1 for row in rows if row.get("online"))
        except Exception:  # noqa: BLE001
            source, online = "unavailable", 0
        _lifecycle("runtime_state", running=True, cameras=len(cameras),
                   cameras_online=online, camera_health_source=source,
                   models=model_note, workbench=server is not None,
                   db=event_db)

    state_period_s = 5.0
    next_state_at = time.monotonic() + state_period_s
    try:
        if args.seconds is not None:
            deadline = time.monotonic() + float(args.seconds)
            while time.monotonic() < deadline:
                if external_stop is not None and external_stop.is_set():
                    break
                time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
                if time.monotonic() >= next_state_at:
                    _report_state()
                    next_state_at = time.monotonic() + state_period_s
        else:
            while not runtime.stop_event.wait(1.0):
                # 壳请求停机：走与 Ctrl+C 相同的正常停机路径。
                if external_stop is not None and external_stop.is_set():
                    break
                if time.monotonic() >= next_state_at:
                    _report_state()
                    next_state_at = time.monotonic() + state_period_s
    except KeyboardInterrupt:
        pass
    finally:
        _lifecycle("stopping", reason="requested")
        if server is not None:
            server.shutdown()
            server.server_close()
        alive = runtime.stop()
    status = runtime.status()
    # 先报运行态结束，再报停止完成：顶栏据此区分"正在收尾"与"已停止"。
    _lifecycle("runtime_state", running=False, cameras=0,
               workbench=False, db=event_db)
    _lifecycle("stopped", threads_alive=list(alive or ()),
               errors=len(status["errors"]))
    print("[convergence] 已停止；线程未退出 %s；错误 %s"
          % (alive, status["errors"]))
    return 3 if alive else 0


if __name__ == "__main__":
    import sys

    sys.exit(main())

