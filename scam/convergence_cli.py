"""convergence_cli.py —— Win11 收敛主链 CLI、运行配置加载与离线文件分析。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import threading
import time

from .convergence_factory import (
    L2ConfigError,
    _auto_establish_baselines,
    _cache_reuse_switch,
    _conv_attr,
    _gate_problems_for_venue,
    _local_environment_provider,
    _merge_saved_zones,
    build_runtime,
)
from .event_store import EventStore
from .instance_lock import (
    DuplicatePathArg,
    _active,
    bind_workbench,
    entry_root,
    single_instance,
    single_path_arg,
)


def _supports_async_warmup(factory):
    import inspect
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return False
    return "async_warmup" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _degrade_l2_errors(venue, errors):
    """L2 配置不完整时降级为「L2 不启用」，其余错误原样返回。

    为什么只降级 L2：L2 是视觉结构增强，属于可选能力。用户只勾了开关、
    没填地址/目录时，正确做法是"这一层先不跑"，而不是整个程序打不开——
    后者正是这次实测里"装完没法用"的直接原因。
    相机、事件库、理解链等配置错误仍然阻断启动：那些错了跑起来也是错的。
    """
    if not errors:
        return errors, False
    # 只降级"缺字段"这一种：用户勾了开关却没填地址/目录。
    # **值本身非法**（如 backend=onnx、base_url 指向公网）必须继续报错——
    # 那是配置写错了，静默降级会让用户以为在用、实际没跑。
    missing_field_markers = (
        "必须填写 l2.base_url",
        "必须填写 l2.model_path",
        "必须填写 l2.base_url 或 l2.model_path",
    )
    l2_errors = [e for e in errors
                 if any(m in str(e) for m in missing_field_markers)]
    others = [e for e in errors if e not in l2_errors]
    if not l2_errors or others:
        return errors, False
    l2 = venue.get("l2")
    if isinstance(l2, dict):
        l2["enabled"] = False
    return [], True


def run_from_config(config_path, *, event_db=None, duration_s=None,
                    stop_event=None):
    """从场所档案启动收敛主链。"""
    from .config import validate_venue
    from .convergence_factory import L2ConfigError
    from .editions import WIN11_WORKSTATION
    from .win11_convergence import ConvergenceStartupError, default_event_db

    with open(config_path, encoding="utf-8-sig") as handle:
        venue = json.load(handle)
    errors = validate_venue(venue)
    errors, _degraded = _degrade_l2_errors(venue, errors)
    if _degraded:
        print("[convergence] L2 视觉结构增强配置不完整，本次按「不启用」运行")
    if errors:
        # L2 自身的配置错误用专用类型抛出：调用方/测试要能区分"L2 配错了"
        # 与"整个档案不合法"，否则只能靠字符串匹配，容易误判。
        if all("l2" in str(e).lower() for e in errors):
            raise L2ConfigError("; ".join(errors))
        raise ConvergenceStartupError("场所档案不合法: " + "; ".join(errors))
    cameras = [c for c in venue.get("cameras", [])
               if c.get("enabled", True) and c.get("file_mode") != "analyze"]
    if not cameras:
        raise ConvergenceStartupError("没有已启用相机")
    target = event_db or _conv_attr("default_event_db", default_event_db)(
        WIN11_WORKSTATION.default_db())
    factory = _conv_attr("build_runtime", build_runtime)
    kwargs = {"event_db": target, "stop_event": stop_event}
    if _supports_async_warmup(factory):
        kwargs["async_warmup"] = True
    try:
        runtime = factory(venue, cameras, **kwargs)
    except L2ConfigError as exc:
        raise L2ConfigError(
            "场所档案的 l2 段配置不完整：" + str(exc)) from None
    runtime.start()
    return runtime


def analyze_run_identity(path):
    """同一文件（路径+大小+修改时间）→ 同一运行号与分析相机号。"""
    full = os.path.abspath(str(path))
    info = os.stat(full)
    key = "%s|%d|%d" % (os.path.normcase(full), info.st_size,
                        info.st_mtime_ns)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return {
        "path": full,
        "run_id": "analyze:" + digest[:16],
        "camera_id": "file-" + digest[:8],
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
    }


def resolve_media_anchor(path, *, start_time=None, existing_run=None,
                         clock=time.time):
    """文件分析的时间锚点 → (锚点墙钟, 时间类型, 来源)。"""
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
    """分析一个视频文件，事件按媒体时钟写入同一事件库。"""
    from .win11_convergence import ConvergenceStartupError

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
    result = {"run_id": identity["run_id"], "camera_id": identity["camera_id"]}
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
    factory = runtime_factory or _conv_attr("build_runtime", build_runtime)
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
    """配置里 file_mode="analyze" 的相机。"""
    return [c for c in venue.get("cameras", [])
            if c.get("enabled", True) and c.get("file_mode") == "analyze"]


def analyze_configured(venue, cameras, *, event_db, stop_event=None,
                       merge_gap_s=10.0, quiesce_s=30.0, analyze=None):
    """逐个分析 file_mode="analyze" 的相机文件。"""
    from .win11_convergence import ConvergenceStartupError

    analyze_fn = analyze or _conv_attr("analyze_file", analyze_file)
    results = []
    for camera in cameras:
        if stop_event is not None and stop_event.is_set():
            break
        path = camera.get("source")
        try:
            if not path or not os.path.isfile(path):
                raise ValueError("视频文件不存在")
            result = analyze_fn(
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


@single_instance
def main(argv=None, *, edition=None, stop_event=None, lifecycle_hook=None):
    """收敛主链产品入口（Win11 默认）。"""
    def _lifecycle(event, **fields):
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
    parser.add_argument("--merge-gap", type=float, default=None)
    parser.add_argument("--quiesce", type=float, default=None)
    parser.add_argument("--legacy", action="store_true",
                        help="已移除的旧入口参数")
    parser.add_argument("--analyze", default=None, metavar="视频文件",
                        help="分析一个视频文件（尽快读完一遍，事件写入同一事件库）")
    parser.add_argument("--camera", default=None,
                        help="--analyze 时沿用哪路相机的配置（区域/检测器）")
    parser.add_argument("--start-time", default=None,
                        help="--analyze 时视频开头的真实时间（YYYY-mm-dd HH:MM:SS，本地时间）")
    args, _unknown = parser.parse_known_args(argv)
    try:
        single_path_arg(argv, "--db")
        single_path_arg(argv, "--config")
    except DuplicatePathArg as exc:
        print("[convergence] 拒绝启动：" + str(exc))
        print("[convergence] 同一路径参数只能指定一次；请只保留一个取值后重试。")
        return 5

    if args.legacy:
        print("[convergence] 旧版运行链已移除，请直接使用默认 Win11 收敛入口。")
        return 2

    from .editions import WIN11_WORKSTATION
    from .server import WorkbenchServer, WorkbenchState
    from .win11_convergence import ConvergenceStartupError, default_event_db

    event_db = os.path.abspath(
        args.db or _conv_attr("default_event_db", default_event_db)(
            WIN11_WORKSTATION.default_db()))
    legacy_zone_db = WIN11_WORKSTATION.default_db()
    try:
        data_dir = os.path.dirname(event_db)
        os.makedirs(data_dir, exist_ok=True)
        fd, probe = tempfile.mkstemp(prefix=".write-probe-", dir=data_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("ok")
        finally:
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

    from .config import validate_venue
    try:
        with open(args.config, encoding="utf-8-sig") as handle:
            venue = json.load(handle)
    except (OSError, ValueError) as exc:
        print("[convergence] 无法读取场所档案：" + type(exc).__name__)
        return 1
    errors = validate_venue(venue)
    errors, _degraded = _degrade_l2_errors(venue, errors)
    if _degraded:
        print("[convergence] L2 视觉结构增强配置不完整，本次按「不启用」运行")
    if errors:
        # 命令行入口**不抛异常**：抛出去就是一段未处理堆栈，用户看不懂。
        # 打印可操作的错误并返回非零码；run_from_config（库边界）才抛
        # 专用异常供调用方区分。两处边界语义不同，这是故意的。
        print("[convergence] 场所档案不合法：" + "; ".join(errors))
        return 1

    ev_cfg = venue.get("events") if isinstance(venue.get("events"), dict) else {}
    raw_mg = args.merge_gap if args.merge_gap is not None else ev_cfg.get("merge_gap_s")
    merge_gap_s = float(raw_mg) if raw_mg is not None else 15.0
    raw_qs = args.quiesce if args.quiesce is not None else ev_cfg.get("quiesce_s")
    quiesce_s = float(raw_qs) if raw_qs is not None else max(30.0, merge_gap_s + 15.0)
    quiesce_s = max(quiesce_s, merge_gap_s)

    gate_problems = _conv_attr(
        "_gate_problems_for_venue", _gate_problems_for_venue)(venue)
    for problem in gate_problems:
        print("[convergence] 冻结层未通过收益裁决（发布受限）：" + problem)

    if args.analyze:
        try:
            start_time = _parse_start_time(args.start_time)
            if not os.path.isfile(args.analyze):
                print("[convergence] 视频文件不存在")
                return 1
            result = _conv_attr("analyze_file", analyze_file)(
                venue, args.analyze, event_db=event_db,
                camera_id=args.camera, start_time=start_time,
                stop_event=stop_event, merge_gap_s=merge_gap_s,
                quiesce_s=quiesce_s)
        except (ConvergenceStartupError, ValueError) as exc:
            print("[convergence] 文件分析未启动：" + str(exc))
            return 2
        print("[convergence] 文件分析 %s：运行 %s，相机 %s，时间 %s，帧 %s"
              % (result["state"], result["run_id"], result["camera_id"],
                 result.get("time_kind"), result.get("frames")))
        return 0 if result["state"] in ("completed", "already_completed") else 3

    to_analyze = _conv_attr("analyze_cameras", analyze_cameras)(venue)
    analyze_ids = {c["id"] for c in to_analyze}
    cameras = [c for c in venue.get("cameras", [])
               if c.get("enabled", True) and c["id"] not in analyze_ids]
    analyze_cfg_fn = _conv_attr("analyze_configured", analyze_configured)
    if to_analyze and not cameras:
        results = analyze_cfg_fn(
            venue, to_analyze, event_db=event_db, stop_event=stop_event,
            merge_gap_s=merge_gap_s, quiesce_s=quiesce_s)
        done = ("completed", "already_completed")
        return 0 if all(r.get("state") in done for r in results) else 3
    if not cameras:
        print("[convergence] 没有已启用相机")
        return 1

    _conv_attr("_merge_saved_zones", _merge_saved_zones)(
        cameras, event_db, legacy_db=legacy_zone_db)

    bus = None
    try:
        from .convergence_bus import ConvergenceBus
        bus = ConvergenceBus()
    except Exception:  # noqa: BLE001
        bus = None
    habituation_cache = None
    cache_reuse_enabled = _conv_attr(
        "_cache_reuse_switch", _cache_reuse_switch)(
            venue.get("l3") or {}, venue)
    if cache_reuse_enabled:
        try:
            from .p4_habituation import HabituationCache
            habituation_cache = HabituationCache(event_db=event_db)
        except Exception:  # noqa: BLE001
            habituation_cache = None

    state = None
    server = None
    if not args.no_workbench:
        state = WorkbenchState(event_db, config_path=args.config,
                               legacy_db=legacy_zone_db)
        state.convergence_db = event_db
        state.baseline_db = WIN11_WORKSTATION.default_db()
        try:
            server = bind_workbench(WorkbenchServer, state,
                                    root=_active.get() or entry_root(argv),
                                    host=args.host, port=args.port,
                                    habituation=habituation_cache, bus=bus)
            args.port = server.server_port
        except OSError as exc:
            print("[convergence] 工作台启动失败：" + str(exc))
            return 1

    runtime_factory = _conv_attr("build_runtime", build_runtime)
    runtime_kwargs = {
        "event_db": event_db,
        "merge_gap_s": merge_gap_s,
        "quiesce_s": quiesce_s,
        "habituation": habituation_cache,
        "bus": bus,
        "baseline_db": WIN11_WORKSTATION.default_db(),
    }
    if _supports_async_warmup(runtime_factory):
        runtime_kwargs["async_warmup"] = True
    try:
        runtime = runtime_factory(venue, cameras, **runtime_kwargs).start()
    except L2ConfigError as exc:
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

    runtime_box = {"runtime": runtime}
    restart_lock = threading.Lock()
    restarting = threading.Event()
    tray_quit = threading.Event()

    def _restart_runtime():
        if not restart_lock.acquire(blocking=False):
            return {"ok": False, "reason": "正在重启中，请稍候"}
        try:
            try:
                with open(args.config, encoding="utf-8-sig") as handle:
                    new_venue = json.load(handle)
            except (OSError, ValueError) as exc:
                return {"ok": False, "reason": "无法读取配置：" + type(exc).__name__}
            new_errors = validate_venue(new_venue)
            if new_errors:
                return {"ok": False, "reason": "配置不合法：" + "; ".join(new_errors)}
            new_to_analyze = _conv_attr("analyze_cameras", analyze_cameras)(new_venue)
            new_analyze_ids = {c["id"] for c in new_to_analyze}
            new_cameras = [
                c for c in new_venue.get("cameras", [])
                if c.get("enabled", True) and c["id"] not in new_analyze_ids
            ]
            if not new_cameras:
                return {"ok": False, "reason": "没有已启用相机"}
            new_ev_cfg = new_venue.get("events") if isinstance(new_venue.get("events"), dict) else {}
            new_raw_mg = args.merge_gap if args.merge_gap is not None else new_ev_cfg.get("merge_gap_s")
            new_merge_gap_s = float(new_raw_mg) if new_raw_mg is not None else 15.0
            new_raw_qs = args.quiesce if args.quiesce is not None else new_ev_cfg.get("quiesce_s")
            new_quiesce_s = float(new_raw_qs) if new_raw_qs is not None else max(30.0, new_merge_gap_s + 15.0)
            new_quiesce_s = max(new_quiesce_s, new_merge_gap_s)
            _conv_attr("_merge_saved_zones", _merge_saved_zones)(
                new_cameras, event_db, legacy_db=legacy_zone_db)

            new_habituation = None
            if _conv_attr("_cache_reuse_switch", _cache_reuse_switch)(
                    new_venue.get("l3") or {}, new_venue):
                try:
                    from .p4_habituation import HabituationCache
                    new_habituation = HabituationCache(event_db=event_db)
                except Exception:  # noqa: BLE001
                    new_habituation = None

            new_kwargs = {
                "event_db": event_db,
                "merge_gap_s": new_merge_gap_s,
                "quiesce_s": new_quiesce_s,
                "habituation": new_habituation,
                "bus": bus,
                "baseline_db": WIN11_WORKSTATION.default_db(),
            }
            if _supports_async_warmup(runtime_factory):
                new_kwargs["async_warmup"] = True

            restarting.set()
            try:
                old_rt = runtime_box["runtime"]
                if old_rt is not None:
                    try:
                        old_rt.stop()
                    except Exception:  # noqa: BLE001
                        pass
                new_rt = runtime_factory(new_venue, new_cameras, **new_kwargs).start()
            except (L2ConfigError, ConvergenceStartupError, Exception) as exc:  # noqa: BLE001
                return {"ok": False, "reason": str(exc)[:240] or type(exc).__name__}
            finally:
                restarting.clear()

            runtime_box["runtime"] = new_rt
            if state is not None:
                state.runtime = new_rt
                state.environment_provider = _local_environment_provider(
                    new_venue, getattr(new_rt, "understanding_provider", None))
                state.understanding_enabled = bool((new_venue.get("l3") or {}).get("enabled"))
            if server is not None:
                server.habituation = new_habituation
                _conv_attr("_auto_establish_baselines", _auto_establish_baselines)(
                    server, new_rt, new_cameras)
            print("[convergence] 分析服务已重启；相机 %d 路" % (len(new_cameras),))
            return {"ok": True, "restarted": True, "cameras": len(new_cameras)}
        finally:
            restart_lock.release()

    if state is not None:
        state.runtime = runtime
        state.restart_runtime = _restart_runtime
        state.understanding_enabled = bool((venue.get("l3") or {}).get("enabled"))
        _env_provider = _local_environment_provider(
            venue, getattr(runtime, "understanding_provider", None))
        if _env_provider is not None:
            state.environment_provider = _env_provider
    tray = None
    if server is not None:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        print("[convergence] 工作台: http://%s:%d" % (args.host, args.port))
        _conv_attr("_auto_establish_baselines", _auto_establish_baselines)(
            server, runtime, cameras)
        from .win11_tray import Win11Tray, should_enable_tray
        if should_enable_tray(has_server=True, seconds=args.seconds):
            tray = Win11Tray(
                "http://%s:%d/" % (args.host, args.port),
                on_restart=_restart_runtime,
                on_quit=tray_quit.set,
            )
            tray.start()

    print("[convergence] 已启动 %d 路相机；事件库 %s" % (len(cameras), event_db))
    if to_analyze:
        analyze_thread = threading.Thread(
            target=analyze_cfg_fn, name="convergence-file-analyze",
            args=(venue, to_analyze),
            kwargs={"event_db": event_db, "stop_event": runtime.stop_event,
                    "merge_gap_s": merge_gap_s, "quiesce_s": quiesce_s},
            daemon=True)
        analyze_thread.start()
        try:
            runtime.register_aux_thread(analyze_thread)
        except AttributeError:
            pass

    if server is not None:
        _lifecycle("http_ready", host=args.host, port=args.port,
                   url="http://%s:%d" % (args.host, args.port))
    _lifecycle("ready", host=args.host, port=args.port,
               cameras=len(cameras), db=event_db)

    def _report_state():
        cur_rt = runtime_box["runtime"]
        try:
            rows = (cur_rt.snapshot() or {}).get("cameras") or []
            source = "runtime" if rows else "unavailable"
            online = sum(1 for row in rows if row.get("online"))
        except Exception:  # noqa: BLE001
            source, online = "unavailable", 0
        try:
            provider = getattr(cur_rt, "understanding_provider", None)
            cur_model_note = ("none" if provider is None
                              else (getattr(cur_rt.understanding, "model_ref", None)
                                    or "unknown"))
        except Exception:  # noqa: BLE001
            cur_model_note = "unknown"
        _lifecycle("runtime_state", running=True,
                   cameras=len(getattr(cur_rt, "cameras", cameras)),
                   cameras_online=online, camera_health_source=source,
                   models=cur_model_note, workbench=server is not None,
                   db=event_db)

    _report_state()
    external_stop = stop_event
    state_period_s = 5.0
    next_state_at = time.monotonic() + state_period_s
    try:
        if args.seconds is not None:
            deadline = time.monotonic() + float(args.seconds)
            while time.monotonic() < deadline:
                if tray_quit.is_set() or (
                        external_stop is not None and external_stop.is_set()):
                    break
                time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
                if time.monotonic() >= next_state_at:
                    _report_state()
                    next_state_at = time.monotonic() + state_period_s
        else:
            while True:
                if tray_quit.is_set() or (
                        external_stop is not None and external_stop.is_set()):
                    break
                cur_rt = runtime_box["runtime"]
                if cur_rt.stop_event.wait(0.5):
                    if not restarting.is_set() and runtime_box["runtime"] is cur_rt:
                        break
                if time.monotonic() >= next_state_at:
                    _report_state()
                    next_state_at = time.monotonic() + state_period_s
    except KeyboardInterrupt:
        pass
    finally:
        if tray is not None:
            tray.stop()
        _lifecycle("stopping", reason="requested")
        if server is not None:
            server.shutdown()
            server.server_close()
        cur_rt = runtime_box["runtime"]
        alive = cur_rt.stop() if cur_rt is not None else []
    status = (runtime_box["runtime"].status()
              if runtime_box["runtime"] is not None else {"errors": []})
    _lifecycle("runtime_state", running=False, cameras=0,
               workbench=False, db=event_db)
    _lifecycle("stopped", threads_alive=list(alive or ()),
               errors=len(status["errors"]))
    print("[convergence] 已停止；线程未退出 %s；错误 %s"
          % (alive, status["errors"]))
    return 3 if alive else 0
