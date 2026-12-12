"""scam.nvr —— NVR 常驻入口（python -m scam.nvr）。

加载场所档案（fail-closed 校验）→ 每相机一个值守线程（Monitor 快系统：
门控→检测→网格判定→告警→SQLite）→ 工作台 HTTP 随驻。
信号在主线程统一注册（SIGINT/SIGTERM → Event 优雅停机）。

区域配置真值：SQLite zones 表（工作台圈选保存的结果）优先，场所档案兜底；
启动时把档案区域种入 SQLite（工作台已保存的不覆盖）。重启后生效。
"""

import argparse
import json
import os
import signal
import sys
import threading
import time

from .config import validate_venue
from .detector_base import DEFAULT_SURVEILLANCE_CLASSES
from .models import build_provider
from .db import (backfill_initial_fact_pairs, connect,
                 finalize_snapshot_records, init_schema,
                  recover_stale_records, snapshot_pending_recovery)
from .monitor import Monitor, to_gray
from .editions import get_edition
from .health import HealthRegistry
from .platform import fix_console_encoding
from .server import (CameraRuntimeRegistry, WorkbenchServer,
                     WorkbenchState)
from .sinks import build_sinks
from .source import CameraSource


def _load_json(path):
    # utf-8-sig：容忍配置文件头部带 BOM 的历史写法
    with open(path, encoding="utf-8-sig") as f:
        value = json.load(f)
    if isinstance(value, dict) and "asset_paths" in value:
        from .config import resolve_venue_asset_paths
        return resolve_venue_asset_paths(value, path)
    return value


def _seed_zones(conn, cams):
    """档案区域种入 zones 表（工作台已保存的相机不覆盖）。"""
    for c in cams:
        conn.execute(
            "INSERT OR IGNORE INTO zones (camera, data) VALUES (?,?)",
            (c["id"], json.dumps(c.get("zones") or [], ensure_ascii=False)))
    conn.commit()


def _zones_of(conn, camera_id, fallback):
    """读相机区域配置：SQLite 优先，档案兜底。"""
    row = conn.execute(
        "SELECT data FROM zones WHERE camera = ?", (camera_id,)).fetchone()
    if row:
        try:
            return json.loads(row["data"])
        except (TypeError, ValueError):
            pass
    return fallback


def _recover_event_truth(conn, *, now=None, stale_after_s=30.0):
    """启动时收口异常退出遗留的开放事实，并公开恢复数量。"""
    counts = recover_stale_records(
        conn, now=time.time() if now is None else now,
        stale_after_s=stale_after_s)
    recovered = sum(counts.values())
    if recovered:
        print("[NVR] 已恢复上次异常退出遗留记录: "
              f"对象 {counts['tracked_objects']}，"
              f"审查段 {counts['review_segments']}，"
              f"语义事件 {counts['semantic_events']}，"
              f"事件 {counts['event_facts']}")
    return counts


def _schedule_pending_recovery(db_path, snapshot, *, delay_s, stop_event=None,
                               on_done=None):
    """宽限窗过后的**一次性**遗留记录复核（F8 收口）。

    - 只处理启动时定格进快照的记录（不扫描新建事实）；
    - 独立数据库连接，绝不占用启动连接；
    - daemon 线程 + 可被停机事件提前唤醒：进程退出不被定时器阻塞；
    - 复核走 CAS（见 `finalize_snapshot_records`），新实例续写、管理员关闭或
      状态改写的记录一律不覆盖。
    """
    if not snapshot:
        return None

    def _worker():
        if stop_event is not None:
            if stop_event.wait(delay_s) or stop_event.is_set():
                return
        else:
            time.sleep(delay_s)
        conn = connect(db_path)
        try:
            counts = finalize_snapshot_records(conn, snapshot)
        except Exception as e:
            # 恢复是兜底动作：任何失败都不许打断值守或退出流程。
            print(f"[NVR] 遗留记录延迟复核失败: {type(e).__name__}")
            return
        finally:
            conn.close()
        if sum(counts.values()):
            print("[NVR] 宽限窗后收口遗留记录: "
                  f"对象 {counts['tracked_objects']}，"
                  f"审查段 {counts['review_segments']}，"
                  f"语义事件 {counts['semantic_events']}")
        if on_done is not None:
            on_done(counts)

    thread = threading.Thread(target=_worker, name="pending-recovery", daemon=True)
    thread.start()
    return thread


def _detector_plan(det_cfg):
    """只按配置判定检测能力（不加载模型）：返回 (能力, 固定issue code)。

    仅预览是管理员明确选择；配置了 ONNX 却缺模型，才算检测不可用。
    """
    if det_cfg.get("engine") != "onnx" or not det_cfg.get("model"):
        return "monitor_only", None
    if not os.path.isfile(det_cfg["model"]):
        return "detector_unavailable", "detector_missing"
    # 模型在位只代表"可加载"，真实加载结果由 _make_detector 覆盖。
    return "alerting", None


def _make_detector(det_cfg):
    """构建检测器；返回 (检测器或None, 能力状态, 固定issue code)。

    模型缺失/加载失败绝不静默零检测：如实进入 detector_unavailable。
    模型格式由 detector_factory 自动识别（RTMDet / YOLO），不必在配置里填
    engine 细节——填错会静默跑不动。
    """
    capability, det_issue = _detector_plan(det_cfg)
    if capability != "alerting":
        if det_issue == "detector_missing":
            print(f"[警告] 检测模型不存在: {det_cfg['model']}"
                  f"（该相机只跑门控，不会产生检测告警；放置模型后重启）")
        return None, capability, det_issue
    model = det_cfg["model"]
    try:
        # 导入也放进 try：onnxruntime/依赖缺失同样是"检测不可用"，
        # 绝不能让异常逃逸后留下一个声称 alerting 的假状态。
        from .detector_factory import load_detector
        return (load_detector(
            model,
            conf=det_cfg.get("conf"),
            classes=det_cfg.get("classes", DEFAULT_SURVEILLANCE_CLASSES),
            input_size=det_cfg.get("input_size")),
                "alerting", None)
    except Exception as e:
        print(f"[警告] 检测模型加载失败: {model}（{e}；"
              f"该相机只跑门控，不会产生检测告警）")
        return None, "detector_unavailable", "detector_load_failed"


def _run_camera(cam_cfg, zones, db_path, stop_event, state, watchdog=None):
    """单相机值守线程：源 → Monitor.step（门控/检测/裁决/告警全在内）。

    值守消费 detect 角色（source_kind 决定源类型；detect_source 可覆盖 source）；
    record 角色与录像接线属 L2（Z3），配置缺省不开录像。
    运行/能力状态只写固定状态与固定issue code——source、凭据、模型路径与异常
    正文都不进工作台。检测在值守线程内同步执行（detect_fn 注入 Monitor）。
    """
    camera_id = cam_cfg["id"]
    runtime = getattr(state, "runtime", None)
    det_cfg = cam_cfg.get("detector") or {}
    # 先按配置判定检测能力：源没打开时也要让管理员看到真实能力与下一步动作。
    # 但“模型在位”只代表可加载：检测器真实构造成功前不得预判 alerting，否则
    # 加载窗口里工作台会显示“检测告警已启用”（C-052）。缺失/加载失败的固定结果
    # 仍按配置如实上报。
    if runtime is not None:
        capability, det_issue = _detector_plan(det_cfg)
        declared = "monitor_only" if capability == "alerting" else capability
        runtime.detector(camera_id, declared, det_issue)
        runtime.starting(camera_id)
    source_kind = cam_cfg.get("source_kind", "rtsp")
    detect_url = cam_cfg.get("detect_source") or cam_cfg["source"]
    source = CameraSource(camera_id, detect_url, source_kind=source_kind)
    # 不改变既有构造签名（测试替身/第三方源可能不接受该关键字）；构造后
    # 注入同一停止事件，退避与节拍等待仍可被正常停机打断。
    source.stop_event = stop_event
    # 文件源的故障口径与网络相机不同（文件不存在/损坏 ≠ 网络/供电问题）。
    open_issue = ("file_source_open_failed" if source_kind == "file"
                  else "source_open_failed")
    read_issue = ("file_source_read_failed" if source_kind == "file"
                  else "source_read_failed")
    if watchdog is not None:
        watchdog.started()
    persistence_reported = None
    had_open_failure = False
    while not stop_event.is_set() and not source.open():
        had_open_failure = True
        if watchdog is not None:
            watchdog.failure("open", "source open failed")
        if runtime is not None:
            runtime.degraded(camera_id, open_issue)
        print(f"[NVR] {camera_id} 源打开失败，5s 后重试")
        stop_event.wait(5.0)
    if stop_event.is_set():
        source.close()
        if watchdog is not None:
            watchdog.stopped()
        if runtime is not None:
            runtime.stopped(camera_id)
        return

    if watchdog is not None:
        watchdog.opened(reconnect=had_open_failure)

    monitor = None
    try:
        det, capability, det_issue = _make_detector(det_cfg)
        if runtime is not None:
            runtime.detector(camera_id, capability, det_issue)
        monitor = Monitor({**cam_cfg, "zones": zones},
                          detect_fn=(det.detect if det else (lambda f: [])),
                          sinks=build_sinks({"sqlite": db_path}))
        if state is not None:
            state.monitors[camera_id] = monitor
        # 首次 online 必须推迟到检测器加载与 Monitor 构造都成功之后：源 open()
        # 成功只证明视频源可达，模型在位但仍在加载的窗口里工作台要保持保守的
        # connecting，不能提前宣称“在线+检测告警已启用”。
        if runtime is not None:
            runtime.online(camera_id)

        print(f"[NVR] {camera_id} 值守启动"
              + ("" if det else "（无检测器：只跑门控，不产生检测告警）"))
        recovering = False
        while not stop_event.is_set():
            ok, frame, ts = source.read()
            if not ok:
                recovering = True
                if watchdog is not None:
                    watchdog.failure("read", "source read failed")
                if runtime is not None:
                    runtime.degraded(camera_id, read_issue)
                # 断流登记：宽限内保留开放事件，超宽限由 Monitor 按合同收口
                monitor.on_stream_lost(time.time() * 1000.0)
                stop_event.wait(0.5)
                continue
            # 真实源时间戳贯穿：仅当源显式证明 source_capture 才采用采集时间；
            # host_receive 含解码等待、unknown 无法溯源——都不能冒充采集时刻
            # （L4 验收口径），此时退回墙钟处理时间。
            kind = (source.stats or {}).get("timestamp_kind")
            monitor.timestamp_kind = kind
            if recovering:
                # 恢复与看门狗无关：无 watchdog 时也必须把状态收回 online。
                if watchdog is not None:
                    watchdog.opened(reconnect=True)
                if runtime is not None:
                    runtime.online(camera_id)
                monitor.on_stream_recovered()
                recovering = False
            if watchdog is not None:
                watchdog.frame(source_ts=ts, timestamp_kind=kind)
            now = (ts * 1000.0) if (ts and kind == "source_capture") \
                else time.time() * 1000.0
            try:
                monitor.step(frame, to_gray(frame, Monitor.GRAY_W), now)
            except Exception as e:
                print(f"[NVR] {camera_id} 单帧处理异常: {e}")
            # 数据面故障（审查段/告警写不进库）必须在健康面可见，不能只留在
            # 监控线程的内部计数里；只在状态变化时写，避免逐帧刷注册表。
            if runtime is not None:
                degraded = monitor.persistence_state()["degraded"]
                code = "persistence_degraded" if degraded else None
                if code != persistence_reported:
                    runtime.persistence(camera_id, code)
                    persistence_reported = code
    finally:
        # 边界3：退出收口的每一项各自得到执行机会——source.close() 抛错不得
        # 跳过事件收口/看门狗/运行状态清理；清理异常逐项记录，绝不掩盖 try 内
        # 更早的主异常；无主异常时上抛第一条清理异常，不静默吞掉。
        in_flight = sys.exc_info()[0] is not None
        cleanup_errors = []

        def _cleanup(label, action):
            try:
                action()
            except Exception as exc:
                cleanup_errors.append((label, exc))

        _cleanup("source-close", source.close)

        def _event_closeout():
            pending = monitor.close_all_event_facts()
            if pending:
                # 边界1：退出前仍未能落库的事件必须如实报"未保存"，
                # 绝不宣称已保存；进程结束后内存快照消失，这是真实丢失。
                print(f"[NVR] {camera_id} 事件收口未完成：{pending} 条事件"
                      "未能写入数据库（未保存）")

        if monitor is not None:
            _cleanup("event-closeout", _event_closeout)
        if watchdog is not None:
            _cleanup("watchdog-stop", watchdog.stopped)
        if runtime is not None:
            _cleanup("runtime-stop", lambda: runtime.stopped(camera_id))
        if state is not None:
            _cleanup("registry-pop", lambda: state.monitors.pop(camera_id, None))
        for label, exc in cleanup_errors:
            print(f"[NVR] {camera_id} 退出清理异常（{label}）: {exc}")
        if cleanup_errors and not in_flight:
            raise cleanup_errors[0][1]
        print(f"[NVR] {camera_id} 值守结束")



def _supervise_camera_threads(threads, stop_event):
    """监督相机线程：全部死亡时置停止并返回死亡索引。

    相机线程的 finally 会标记单相机 stopped；但主进程不能因为线程死了就
    继续声称“值守中”。只要仍有存活线程就继续值守（死亡相机已可见 stopped）；
    全部死亡则返回失败列表，由 main 计入 incomplete 并以非零退出码结束。
    """
    failures = []
    while not stop_event.wait(1.0):
        dead = [index for index, thread in enumerate(threads)
                if not thread.is_alive()]
        if not dead:
            continue
        if len(dead) == len(threads):
            print("[NVR] 全部相机值守线程已退出，运行时无法继续值守")
            failures = dead
            stop_event.set()
            break
        print("[NVR] 相机线程已退出但仍有存活线程，继续值守："
              + ",".join(str(i) for i in dead))
    return failures


def main(argv=None, *, edition=None, stop_event=None,
         lifecycle_hook=None):
    """启动共享运行时。

    edition 由平台入口显式传入；直接运行 ``scam.nvr`` 时仅作为兼容入口，
    默认解析为 Linux NVR。新部署不得再引用兼容入口。
    """
    fix_console_encoding()
    product = get_edition(edition)
    ap = argparse.ArgumentParser(description=product.display_name)
    ap.add_argument("--config", default="cameras.json")
    ap.add_argument("--db", default=product.default_db())
    ap.add_argument("--host", default=product.default_host,
                    help="工作台监听地址（默认仅本机；远程走 SSH 隧道/反向代理）")
    ap.add_argument("--port", type=int, default=product.default_port)
    ap.add_argument("--no-workbench", action="store_true")
    ap.add_argument("--no-slow", action="store_true",
                    help="停用慢系统后台 worker（快路径告警不受影响）")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.config):
        print(f"[NVR] 配置不存在: {args.config}")
        sys.exit(1)
    try:
        cfg = _load_json(args.config)
    except ValueError as e:
        print(f"[NVR] 配置不是合法 JSON: {e}")
        sys.exit(1)
    errs = validate_venue(cfg)
    if errs:
        print("[NVR] 场所档案校验失败（fail-closed，拒绝布防）:")
        for e in errs:
            print(f"  - {e}")
        sys.exit(1)

    cams = [c for c in cfg.get("cameras", []) if c.get("enabled", True)]
    if not cams:
        print("[NVR] 无已启用相机")
        sys.exit(1)

    os.makedirs(os.path.dirname(args.db) or ".", exist_ok=True)
    conn = connect(args.db)
    init_schema(conn)
    # Linux NVR 由 systemd 保证单实例；新进程启动时数据库里的开放状态只可能
    # 属于上一实例，所以立即按最后活动时刻闭合。其他产品保留宽限窗。
    startup_grace_s = 0.0 if product.key == "linux-nvr" else 30.0
    _recover_event_truth(conn, stale_after_s=startup_grace_s)
    # 宽限窗内没被立即闭合的遗留记录不能就此悬挂：定格它们的启动快照，
    # 等宽限窗结束后做一次性 CAS 复核（Linux 零宽限时快照必为空，行为不变）。
    pending_recovery = snapshot_pending_recovery(
        conn, now=time.time(), stale_after_s=startup_grace_s)
    # 崩溃窗口补账：只找缺描述 v1 / 缺 initial_fact 的事件，稳定键分批、
    # 有界执行（UNIQUE 兜底恰一次）；未补完由后台周期续跑，待补数如实显示
    # ——"值守已启动"绝不写成"积压已清零"。
    backfill_pending = 0
    backfill_stats = None
    try:
        backfilled = backfill_initial_fact_pairs(conn, created_at=time.time())
        backfill_pending = backfilled["remaining"]
        backfill_stats = backfilled
        if backfilled["descriptions"] or backfilled["notifications"]                 or backfilled["failed"]:
            print("[NVR] 启动补账：事件描述 v1 ×"
                  f"{backfilled['descriptions']}，初始事实提醒 ×"
                  f"{backfilled['notifications']}，失败 ×"
                  f"{backfilled['failed']}（恰一次）")
        if backfill_pending:
            print(f"[NVR] 补账未完：剩余待补 {backfill_pending} 条，"
                  "后台周期继续补齐")
    except Exception as exc:
        # 补账失败不阻断值守：缺失项仍由后台/下次启动继续；固定摘要不给原文。
        print(f"[NVR] 启动补账未完成（{type(exc).__name__}），后台重试")
        backfill_pending = -1
    _seed_zones(conn, cams)
    zones_by_cam = {c["id"]: _zones_of(conn, c["id"], c.get("zones") or [])
                    for c in cams}
    conn.close()

    # 逐相机运行/能力状态的唯一真值：相机线程写，工作台读。
    runtime = CameraRuntimeRegistry([c["id"] for c in cams])
    state = None
    server = None
    if not args.no_workbench:
        # 审计 08（P0）：工作台环境识别同样**不默认连本机 Ollama**。
        # 只有显式配置 models 时才构建 provider；否则如实为 None
        # （工作台显示"未配置模型"，而不是在另一台机器上持续超时）。
        _env_models = cfg.get("models")
        state = WorkbenchState(
            args.db,
            environment_provider=(build_provider(_env_models)
                                  if _env_models else None))
        state.runtime = runtime
        try:
            server = WorkbenchServer(state, host=args.host, port=args.port)
        except OSError as e:
            print(f"[NVR] 工作台启动失败（{e}）——值守继续，无工作台")
            server = None
            state = None

    # L3 Linux看门狗：即使工作台关闭也持续记录逐相机生命周期；有工作台时先把
    # registry挂到状态对象，API接线由server热区释放后完成。
    health_registry = None
    if product.key == "linux-nvr":
        health_registry = HealthRegistry(
            [c["id"] for c in cams],
            os.path.dirname(os.path.abspath(args.db)))
        if state is not None:
            state.health = health_registry

    # 分段录像：默认关闭，只有显式 record_enabled 的相机才起录像；
    # 录像失败只降级并大声提示，绝不阻断告警（DEC-004）。事件不再另外
    # 导出片段文件——回看直接引用分段录像。
    record_cams = [c for c in cams if c.get("record_enabled")]
    recorders = None
    if record_cams:
        from .recorder import RecordingManager
        db_dir = os.path.dirname(os.path.abspath(args.db))
        recorders = RecordingManager(os.path.join(db_dir, "cameras"))
        for c in record_cams:
            url = c.get("record_source") or c["source"]
            if not recorders.enable(
                    c["id"], url,
                    retention_days=c.get("record_retention_days", 7),
                    cap_gb=c.get("record_cap_gb"),
                    segment_seconds=c.get("record_segment_seconds", 600)):
                print(f"[警告] {c['id']} 录像未启动（告警不受影响）："
                      f"{recorders.status()}")
        if state is not None:
            state.recorders = recorders

    # C152 桌面壳注入点（默认 None → 行为与既有完全一致）：
    # 外部 stop_event 让壳可直接请求正常停机；lifecycle_hook 上报事实性事件。
    stop_event = stop_event if stop_event is not None else threading.Event()

    def _lifecycle(event, **fields):
        """生命周期钩子：只上报事实；钩子异常绝不改变生产停机语义。"""
        if lifecycle_hook is None:
            return
        try:
            lifecycle_hook(event, **fields)
        except Exception:
            pass


    # 旧「进行中事件的语义更新」后台链与异步快系统装配（L1 管道、材料仓、
    # L2/L3/裁图运行面）已随产品线收敛移除：本入口不再提供任何理解装配，
    # 语义理解走 nvr_runtime 的收敛主链（Linux 生产装配，行为不变）。
    # legacy 入口下理解/裁图/材料相关的所有装配恒为关闭——没有任何代码路径
    # 可以在本入口打开它们。

    # 补账后台续跑（工作包 B）：有界批次 + 周期机会，直到积压清零；
    # 待补数写入 state.backfill 供工作台健康面如实显示。
    if state is not None:
        state.backfill = {"pending": backfill_pending,
                          "failed": (backfill_stats or {}).get("failed", 0),
                          "scanned": (backfill_stats or {}).get("scanned", 0),
                          "wrapped": (backfill_stats or {}).get("wrapped", False)}

    def _backfill_worker():
        nonlocal backfill_pending
        while not stop_event.is_set():
            if stop_event.wait(60.0):
                return
            try:
                bconn = connect(args.db)
                try:
                    stats = backfill_initial_fact_pairs(
                        bconn, created_at=time.time())
                finally:
                    bconn.close()
                backfill_pending = stats["remaining"]
                if state is not None:
                    state.backfill = {"pending": stats["remaining"],
                                      "descriptions": stats["descriptions"],
                                      "notifications": stats["notifications"],
                                      "failed": stats["failed"],
                                      "scanned": stats["scanned"],
                                      "wrapped": stats["wrapped"]}
                if stats["remaining"] == 0 and not stats["failed"]:
                    return
            except Exception:
                # 持续失败绝不显示成"已清零"：pending 保留真值并标记运行错误
                if state is not None:
                    state.backfill = {"pending": backfill_pending,
                                      "failed": state.backfill.get("failed", 0),
                                      "error": "backfill_run_failed"}

    if backfill_pending:
        threading.Thread(target=_backfill_worker, name="notify-backfill",
                         daemon=True).start()

    def _recording_loop():
        """录像维护：进程守护、跨日轮转与保留清理（失败下轮重试）。"""
        while not stop_event.wait(60.0):
            try:
                recorders.maintain()
            except Exception as e:
                print(f"[NVR] 录像维护异常（下一轮重试）: {e}")

    if recorders is not None:
        threading.Thread(target=_recording_loop, name="recording-maintain",
                         daemon=True).start()

    # S2 慢系统有界后台接线（Linux 主链）：独立线程消费闭合审查段（S1 核心）；
    # 快路径永不等待，worker 故障只降级慢结果并在 /api/health slow 段可见。
    # provider 暂缺省 None：重复段纯结构匹配零 VLM，新异段 pending_naming
    # 诚实降级（真实 VLM 通道由后续批次按配置显式接入）。
    slow_worker = None
    if product.key == "linux-nvr" and not args.no_slow:
        from .slow_worker import SlowWorker
        # V-JEPA 段嵌入（可选）：任一相机显式配置 slow_embed_model 且文件在
        # 位才构建；缺失/加载失败大声降级为纯结构匹配（零成本，不阻断）。
        embedder = None
        embed_model = next(
            (c.get("slow_embed_model") for c in cams
             if c.get("slow_embed_model")), None)
        if embed_model:
            if os.path.isfile(embed_model):
                try:
                    from .embed import JepaEmbedder
                    embedder = JepaEmbedder(embed_model)
                    print(f"[NVR] 慢系统段嵌入已启用（{embed_model}）")
                except Exception as e:
                    print(f"[警告] 段嵌入模型加载失败（降级纯结构匹配）：{e}")
            else:
                print(f"[警告] 段嵌入模型不存在: {embed_model}"
                      f"（降级纯结构匹配；放置模型后重启）")
        slow_worker = SlowWorker(args.db, [c["id"] for c in cams],
                                 stop_event=stop_event, embedder=embedder)
        slow_worker.start()
        if state is not None:
            state.slow_worker = slow_worker
        print("[NVR] 慢系统 worker 已启动（30s 轮询；--no-slow 可停用）")

    # 通知出口（可选顶层 notify 段）：MQTT + webhook；未配置=线程不启动
    # 零开销；出口失败只计数降级（/api/health notify 段），绝不阻断告警。
    notify_hub = None
    if cfg.get("notify"):
        from .notify import NotificationHub
        notify_hub = NotificationHub(args.db, cfg["notify"],
                                     stop_event=stop_event)
        notify_hub.start()
        if state is not None:
            state.notify_hub = notify_hub
        print("[NVR] 通知出口已启动（配置了 notify 段）")

    def _shutdown(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    threads = []
    for cam in cams:
        t = threading.Thread(
            target=_run_camera,
            args=(cam, zones_by_cam[cam["id"]], args.db, stop_event, state,
                  (health_registry.camera(cam["id"])
                   if health_registry is not None else None)),
            daemon=True)
        t.start()
        threads.append(t)

    if server is not None:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print(f"[NVR] 工作台: http://{args.host}:{args.port}")
        # HTTP 入口已监听：仅此含义，不代表相机/模型就绪。
        _lifecycle("http_ready", host=args.host, port=args.port)

    # 事实性就绪上报：只报可核实项。**模型就绪当前无证据源 → 明确 unknown**，
    # 不得由 HTTP 就绪或等待时长推断。
    _lifecycle("runtime_state", cameras=len(cams),
               camera_health_source=("health_registry"
                                     if health_registry is not None
                                     else "unavailable"),
               models="unknown")

    # 宽限窗结束后做一次性遗留收口（Linux 零宽限时快照为空，不会起线程）。
    _schedule_pending_recovery(args.db, pending_recovery,
                               delay_s=startup_grace_s + 1.0,
                               stop_event=stop_event)

    print(f"[NVR] {product.display_name}值守中"
          f"（{len(cams)} 路相机，Ctrl+C 停机）")
    try:
        camera_failures = _supervise_camera_threads(threads, stop_event)
    except KeyboardInterrupt:
        stop_event.set()
        camera_failures = []
    _lifecycle("stopping")
    # 停机未完成项：能在本段**可靠观察**的组件才计入；无法可靠观察的组件
    # （recorders/notify_hub 的返回状态未被本段使用）保持
    # **unknown/未验证**，不因"调用过 stop"就宣称完成。
    incomplete: list[str] = []
    if camera_failures:
        incomplete.append("相机线程异常退出（全部相机均已停止）")
    if server is not None:
        server.shutdown()
    if recorders is not None:
        recorders.stop_all()
    if slow_worker is not None:
        if not slow_worker.stop(timeout=10.0):
            print("[NVR] 慢系统 worker 关机超时（未完成事实留在水位，"
                  "下次启动续跑）")
            incomplete.append("慢系统 worker（关机超时，未完成事实留在水位）")
    if notify_hub is not None:
        notify_hub.stop(timeout=5.0)
    for index, t in enumerate(threads):
        t.join(timeout=5)
        if t.is_alive():                    # join 后仍存活 → 未完成收尾
            incomplete.append(f"相机线程#{index}（join 后仍存活）")
    if incomplete:
        print("[NVR] 停机未完成（以下组件线程仍在运行，资源未完全释放）："
              + "；".join(incomplete))
    else:
        print("[NVR] 已停机")
    # 事实性收尾上报：incomplete 非空即"已停止但未完成"，壳不得当正常完成。
    # 退出码与握手一致地表示"是否未完成"：未完成 → 3，完整停止 → 0。
    exit_code = 3 if incomplete else 0
    _lifecycle("stopped", incomplete=list(incomplete), exit_code=exit_code)
    return exit_code


if __name__ == "__main__":
    main()
