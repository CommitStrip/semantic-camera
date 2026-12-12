"""Linux NVR 版独立入口：python -m scam.linux_nvr。

默认走当前生产 L1–L4 收敛主链（与 nvr_runtime 共享装配主链同一条事件
理解链：运动/变化可以独立开事件，理解可在事件进行中提交）。旧 nvr.main /
SlowWorker / 闭段 review_segments 路径仅在显式 --legacy 时进入，不再作为
产品默认。

Linux 运维接线（包装层，共享 main 已是 Linux 生产装配）：

- 默认链启动即按 Linux 合同零宽限收口旧库（./storage/scam.db）的开放
  记录（旧 nvr.main 同一合同；收敛链自己的 events 表由运行时启动恢复
  以 crash_recovery 收口）；
- SIGINT/SIGTERM 写入 stop_event 请求停机；隔离验收可注入受控
  runtime（runtime_factory）走同一停机路径，生产 CLI 不注入 factory，
  仍委托共享 main；
- --help 在包装层给出 Linux NVR 收敛主链说明。
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time

from .editions import LINUX_NVR, platform_error


def _has_option(argv, name):
    """命令行是否已给出 --name / --name=…。"""
    prefix = name + "="
    return any(arg == name or arg.startswith(prefix) for arg in argv)


def _wants_help(argv):
    return any(arg in ("--help", "-h") for arg in argv)


def _with_linux_defaults(argv):
    """补 Linux 版默认 --config / --db，不覆盖调用方已给的值。

    新事件库与旧 scam.db 同目录、不同文件：默认 ./storage/events-v3.db，
    落点由工作目录（systemd WorkingDirectory）决定；用户数据目录
    ~/.local/share/semantic-camera/… 不是 Linux 版合同。
    """
    from .nvr_runtime import default_event_db

    args = list(argv)
    if not _has_option(args, "--config"):
        args = ["--config", LINUX_NVR.default_config(), *args]
    if not _has_option(args, "--db"):
        args = ["--db", default_event_db(LINUX_NVR.default_db()), *args]
    return args


def _install_stop_signals(stop_event):
    """无头服务需要 SIGTERM（systemd 默认信号）；收敛 main 本身不注册。"""

    def _shutdown(signum, frame):
        stop_event.set()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)


def _print_linux_help():
    """Linux 版自己的帮助文本（Linux NVR 收敛主链口径）。

    只读帮助：不触碰任何库、不启动任何运行时。
    """
    import argparse
    from .nvr_runtime import default_event_db

    parser = argparse.ArgumentParser(
        prog="python -m scam.linux_nvr",
        description="语义摄像头 Linux NVR 版 — 默认收敛主链"
                    "（观察 → 统一事件 → 进行中理解）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="无头常驻：SIGINT/SIGTERM 请求停机（systemd 默认 SIGTERM）。"
               "Linux 默认链启动时零宽限收口旧库开放记录；事件库默认"
               " ./storage/events-v3.db，与旧 scam.db 不同文件，不使用"
               "用户数据目录。")
    parser.add_argument("--config", metavar="FILE",
                        default=LINUX_NVR.default_config(),
                        help="场所档案（默认：%(default)s）")
    parser.add_argument("--db", metavar="FILE",
                        default=default_event_db(LINUX_NVR.default_db()),
                        help="事件库（默认：./storage/events-v3.db）")
    parser.add_argument("--host", default=LINUX_NVR.default_host,
                        help="产品数据服务监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=LINUX_NVR.default_port,
                        help="产品数据服务端口（默认 %(default)s）")
    parser.add_argument("--no-workbench", action="store_true",
                        help="不启动产品数据服务（纯无头记录）")
    parser.add_argument("--no-window", action="store_true",
                        help="不自动打开产品窗口（产品桌面为主界面）")
    parser.add_argument("--seconds", type=float, default=None,
                        help="受控运行时长（秒）；省略则常驻等 SIGINT/SIGTERM")
    parser.add_argument("--merge-gap", type=float, default=10.0,
                        help="事件合并间隔（秒，默认 %(default)s）")
    parser.add_argument("--quiesce", type=float, default=30.0,
                        help="静默闭合等待（秒，默认 %(default)s）")
    parser.add_argument("--analyze", default=None, metavar="视频文件",
                        help="分析一个视频文件（读完一遍即收尾，不是常驻）")
    parser.add_argument("--camera", default=None,
                        help="--analyze 时沿用哪路相机的配置")
    parser.add_argument("--start-time", default=None,
                        help="--analyze 时视频开头的真实时间"
                             "（YYYY-mm-dd HH:MM:SS）")
    parser.add_argument("--reanalyze", action="store_true",
                        help="--analyze 时显式开新运行（旧运行保留，"
                             "两次结果可并排比较；不改写旧事件）")
    parser.add_argument("--legacy", action="store_true",
                        help="走旧 nvr.main 运行时（对照用，不是产品默认）")
    parser.add_argument("--no-slow", action="store_true",
                        help="已被默认路径忽略：默认链不再启动旧 SlowWorker")
    parser.print_help()


def _recover_legacy_db_zero_grace(legacy_db=None):
    """Linux 默认链启动：旧库开放记录零宽限收口（与 --legacy 同一合同）。

    旧 nvr.main(edition=linux-nvr) 启动时 stale_after_s=0，立即按每条记录
    最后真实活动时间闭合 tracked_objects / review_segments / semantic_events
    / event_facts 的开放记录（Linux 由 systemd 保证单实例，遗留记录只可能
    属于上一实例）。默认链改走收敛主链后旧库不再被旧入口打开；这里在默认
    入口启动时按同一合同收口。只收口产品默认旧库 ./storage/scam.db；自定义
    路径的旧库仍由显式 --legacy --db … 运行收口。收敛链自己的事件库（events
    表）由 ConvergenceRuntime 启动恢复以 crash_recovery 收口，不在本函数。
    """
    path = legacy_db or LINUX_NVR.default_db()
    if not os.path.isfile(path):
        return None
    from .db import connect, recover_stale_records
    try:
        conn = connect(path)
        try:
            counts = recover_stale_records(conn, now=time.time(),
                                           stale_after_s=0.0)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        # 恢复失败不阻断默认链启动：如实说没做完，不冒充已收口。
        print("[Linux NVR] 旧库零宽限恢复未完成（%s）；默认链继续启动"
              % (type(exc).__name__,))
        return None
    if counts and sum(counts.values()):
        print("[Linux NVR] 旧库零宽限恢复: 对象 %d，审查段 %d，"
              "语义事件 %d，事件事实 %d"
              % (counts.get("tracked_objects") or 0,
                 counts.get("review_segments") or 0,
                 counts.get("semantic_events") or 0,
                 counts.get("event_facts") or 0))
    return counts


def _load_venue_for_factory(args):
    """读并校验场所档案；失败时打印原因并返回 (None, 退出码)。"""
    import json

    from .config import validate_venue

    try:
        with open(args.config, encoding="utf-8-sig") as handle:
            venue = json.load(handle)
    except (OSError, ValueError) as exc:
        print("[Linux NVR] 无法读取场所档案：" + type(exc).__name__)
        return None, 1
    errors = validate_venue(venue)
    if errors:
        print("[Linux NVR] 场所档案不合法：" + "; ".join(errors))
        return None, 1
    return venue, 0


def _run_analyze_with_factory(args, *, stop_event, runtime_factory, venue,
                              event_db):
    """等价入口：在注入 runtime_factory 时调用同一条 analyze_file。

    生产 CLI 不走这里（没有 factory 时委托 nvr_runtime.main）。
    本箱若无已校验 VUS，生产适配器会按合同拒绝启动；文件/合成源验收
    通过 factory 注入观察桩，不回退 cv2 冒充 VUS。
    """
    from .nvr_runtime import (analyze_configured, analyze_file,
                              analyze_cameras, _parse_start_time,
                              ConvergenceStartupError)
    if args.analyze:
        try:
            start_time = _parse_start_time(args.start_time)
            if not os.path.isfile(args.analyze):
                print("[Linux NVR] 视频文件不存在")
                return 1
            result = analyze_file(
                venue, args.analyze, event_db=event_db,
                camera_id=args.camera, start_time=start_time,
                stop_event=stop_event, merge_gap_s=args.merge_gap,
                quiesce_s=args.quiesce, runtime_factory=runtime_factory,
                force_new_run=bool(getattr(args, "reanalyze", False)))
        except (ConvergenceStartupError, ValueError) as exc:
            print("[Linux NVR] 文件分析未启动：" + str(exc))
            return 2
        print("[Linux NVR] 文件分析 %s：运行 %s，相机 %s，时间 %s，帧 %s"
              % (result["state"], result["run_id"], result["camera_id"],
                 result.get("time_kind"), result.get("frames")))
        return 0 if result["state"] in ("completed",
                                        "already_completed") else 3
    to_analyze = analyze_cameras(venue)
    if to_analyze:
        results = analyze_configured(
            venue, to_analyze, event_db=event_db, stop_event=stop_event,
            merge_gap_s=args.merge_gap, quiesce_s=args.quiesce,
            analyze=lambda *a, **k: analyze_file(
                *a, runtime_factory=runtime_factory, **k))
        done = ("completed", "already_completed")
        return 0 if all(r.get("state") in done for r in results) else 3
    print("[Linux NVR] 注入 runtime_factory 的等价入口目前只支持 "
          "--analyze 或 file_mode=analyze")
    return 2


def _run_resident_with_factory(args, *, stop_event, runtime_factory, venue,
                               event_db):
    """等价入口：注入受控 runtime 的无头常驻（隔离验收用）。

    生产 CLI 不走这里。停机语义与共享 main 的常驻段同构：stop_event 置位
    → runtime.stop() 有界收尾 → 按线程存活给退出码（0 正常，3 有线程未退）。
    """
    from .nvr_runtime import (analyze_cameras, analyze_configured,
                              ConvergenceStartupError)
    to_analyze = analyze_cameras(venue)
    analyze_ids = {c["id"] for c in to_analyze}
    cameras = [c for c in venue.get("cameras", [])
               if c.get("enabled", True) and c["id"] not in analyze_ids]
    if not cameras:
        print("[Linux NVR] 没有已启用相机")
        return 1
    try:
        runtime = runtime_factory(
            venue, cameras, event_db=event_db, media_runs=None,
            stop_event=stop_event, merge_gap_s=args.merge_gap,
            quiesce_s=args.quiesce).start()
    except ConvergenceStartupError as exc:
        print("[Linux NVR] 启动失败：" + str(exc))
        return 2
    print("[Linux NVR] 已启动 %d 路相机（受控 runtime 注入）；事件库 %s"
          % (len(cameras), event_db))
    if to_analyze:
        # 与共享 main 同构：file_mode=analyze 的相机并行分析，写同一事件库，
        # 停机时有界等待它退出。
        analyze_thread = threading.Thread(
            target=analyze_configured, name="linux-nvr-file-analyze",
            args=(venue, to_analyze),
            kwargs={"event_db": event_db, "stop_event": stop_event,
                    "merge_gap_s": args.merge_gap,
                    "quiesce_s": args.quiesce},
            daemon=True)
        analyze_thread.start()
        try:
            runtime.register_aux_thread(analyze_thread)
        except AttributeError:          # 兼容不支持登记的受控运行面
            pass
    external_stop = stop_event
    runtime_stop = getattr(runtime, "stop_event", None) or external_stop
    try:
        if args.seconds is not None:
            deadline = time.monotonic() + float(args.seconds)
            while time.monotonic() < deadline:
                if external_stop.is_set() or runtime_stop.is_set():
                    break
                time.sleep(min(1.0, max(0.05,
                                        deadline - time.monotonic())))
        else:
            while not runtime_stop.wait(1.0):
                if external_stop.is_set():
                    break
    except KeyboardInterrupt:
        pass
    finally:
        print("[Linux NVR] 收到停止请求，进入停机路径（runtime.stop）…")
        alive = runtime.stop()
    try:
        status = runtime.status()
        errors = status.get("errors") if isinstance(status, dict) else status
    except Exception as exc:  # noqa: BLE001
        errors = "%s" % (type(exc).__name__,)
    print("[Linux NVR] 已停止；线程未退出 %s；错误 %s" % (alive, errors))
    return 3 if alive else 0


def _parse_convergence_args(argv):
    """与 nvr_runtime.main 同一组关键参数；未知参数忽略。

    add_help=False：--help 由包装层拦截（_print_linux_help），绝不落到
    任何内部解析器上。
    """
    import argparse

    parser = argparse.ArgumentParser(
        description="语义摄像头 Linux NVR 版（收敛主链）", add_help=False)
    parser.add_argument("--config", required=True)
    parser.add_argument("--db", default=None)
    parser.add_argument("--host", default=LINUX_NVR.default_host)
    parser.add_argument("--port", type=int, default=LINUX_NVR.default_port)
    parser.add_argument("--no-workbench", action="store_true")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--seconds", type=float, default=None)
    parser.add_argument("--merge-gap", type=float, default=10.0)
    parser.add_argument("--quiesce", type=float, default=30.0)
    parser.add_argument("--analyze", default=None, metavar="视频文件")
    parser.add_argument("--camera", default=None)
    parser.add_argument("--start-time", default=None)
    args, _unknown = parser.parse_known_args(argv)
    return args


def main(argv=None, *, stop_event=None, lifecycle_hook=None,
         runtime_factory=None):
    """Linux NVR 入口。

    runtime_factory 仅供隔离验收/测试注入观察与理解装配；生产命令行
    不使用该参数，默认委托 nvr_runtime.main。
    """
    error = platform_error(LINUX_NVR)
    if error:
        print(f"[Linux NVR] {error}")
        return 2
    args = list(sys.argv[1:] if argv is None else argv)

    if "--legacy" in args:
        from .nvr import main as legacy_runtime
        legacy_args = [item for item in args if item != "--legacy"]
        return legacy_runtime(
            legacy_args, edition=LINUX_NVR.key, stop_event=stop_event,
            lifecycle_hook=lifecycle_hook)

    if _wants_help(args):
        # D：Linux 版帮助在包装层给出（自有文本），不借用共享 main 的
        # 通用帮助。
        _print_linux_help()
        return 0

    # C：默认链启动即按 Linux 合同零宽限收口旧库开放记录。--legacy 由
    # nvr.main 自己做同一件事，这里只管默认链；--help 是纯文本查询，
    # 已在上面返回，不产生任何库副作用。
    _recover_legacy_db_zero_grace()

    if "--no-slow" in args:
        print("[Linux NVR] 已忽略 --no-slow：默认路径不再启动 SlowWorker；"
              "旧路径请使用 --legacy")

    args = _with_linux_defaults(args)
    own_stop = stop_event if stop_event is not None else threading.Event()
    if stop_event is None:
        _install_stop_signals(own_stop)

    if runtime_factory is not None:
        parsed = _parse_convergence_args(args)
        venue, rc = _load_venue_for_factory(parsed)
        if venue is None:
            return rc
        event_db = os.path.abspath(parsed.db)
        os.makedirs(os.path.dirname(event_db) or ".", exist_ok=True)
        if parsed.analyze or not [c for c in venue.get("cameras", [])
                                  if c.get("enabled", True)
                                  and c.get("file_mode") != "analyze"]:
            return _run_analyze_with_factory(
                parsed, stop_event=own_stop, runtime_factory=runtime_factory,
                venue=venue, event_db=event_db)
        return _run_resident_with_factory(
            parsed, stop_event=own_stop, runtime_factory=runtime_factory,
            venue=venue, event_db=event_db)

    from .nvr_runtime import main as convergence_runtime
    return convergence_runtime(
        args, edition=LINUX_NVR.key, stop_event=own_stop,
        lifecycle_hook=lifecycle_hook)


if __name__ == "__main__":
    sys.exit(main())
