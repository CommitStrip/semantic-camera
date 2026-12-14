"""Win11 发布前自动预检。

本模块只证明“本机入口具备启动条件”，不会把配置检查冒充真实 RTSP、
真实模型、进程重启或原生安装端到端证据。报告不保存摄像头地址或凭据。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import platform
import shutil
import sys

from .config import load_venue, validate_venue
from .editions import MACOS_WORKSTATION, WIN11_WORKSTATION
from .model_registry import (BUNDLED_DETECTOR_REF, MACOS_BACKEND_LAYOUT,
                             bundled_detector_path)
from .platform import app_data_dir, find_ffmpeg
from .win11_launcher import resolve_detector_model_path


SCHEMA = "scam.win11-preflight/v1"
DEPENDENCIES = ("numpy", "cv2", "onnxruntime", "PIL")


def _check(name, passed, detail, *, blocking=True):
    return {
        "name": name,
        "passed": bool(passed),
        "blocking": bool(blocking),
        "detail": str(detail),
    }


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _dependency_checks(find_spec=importlib.util.find_spec):
    checks = []
    for module in DEPENDENCIES:
        available = find_spec(module) is not None
        checks.append(_check(
            f"dependency:{module}", available,
            "available" if available else "missing"))
    return checks


def _macos_backend_dir(app_bundle):
    app = Path(app_bundle).expanduser()
    backend = app.joinpath(*MACOS_BACKEND_LAYOUT)
    if app.suffix == ".app" and (backend / "semantic-camera-backend").is_file():
        return backend
    return None


def _default_macos_backend_dir():
    candidates = (Path("/Applications"), Path.home() / "Applications")
    backends = [
        backend for parent in candidates
        if (backend := _macos_backend_dir(parent / "SemanticCamera.app"))
        is not None
    ]
    return backends[0] if len(backends) == 1 else None


def collect_preflight(config_path=None, *, current_platform=None,
                      find_spec=importlib.util.find_spec, ffmpeg_path=None,
                      edition=None, app_bundle=None):
    """收集可重复的自动预检结果；不打开摄像头、不加载模型。"""
    target_edition = edition or WIN11_WORKSTATION
    expected_config = Path(target_edition.default_config())
    config = Path(config_path or expected_config)
    current_platform = current_platform or sys.platform
    if target_edition.platform == "darwin":
        platform_check = _check("native_macos", current_platform == "darwin",
                                current_platform)
        dir_label = "app data directory"
    else:
        platform_check = _check("native_windows", current_platform == "win32",
                                current_platform)
        dir_label = "LOCALAPPDATA app directory"
    checks = [
        platform_check,
        _check("per_user_config", _under(config, Path(app_data_dir())),
               f"inside {dir_label}" if _under(
                   config, Path(app_data_dir())) else
               f"outside {dir_label}"),
        _check("config_exists", config.is_file(),
               "present" if config.is_file() else "missing"),
    ]
    macos_target = target_edition.platform == "darwin"
    explicit_bundle = macos_target and app_bundle is not None
    backend_dir = None
    if macos_target:
        if explicit_bundle:
            backend_dir = _macos_backend_dir(app_bundle)
            checks.append(_check(
                "app_bundle", backend_dir is not None,
                "packaged backend present" if backend_dir is not None else
                "--app-bundle must name a .app with the packaged backend"))
        else:
            backend_dir = _default_macos_backend_dir()

    def packaged_detector():
        if backend_dir is None:
            return None
        path = bundled_detector_path(backend_dir / "_internal")
        return str(path) if path.is_file() else None

    bundled_lookup = (packaged_detector
                      if backend_dir is not None or explicit_bundle else None)
    checks.extend(_dependency_checks(find_spec))
    if ffmpeg_path is None:
        ffmpeg = find_ffmpeg() if target_edition.platform == "darwin" else shutil.which("ffmpeg")
    else:
        ffmpeg = ffmpeg_path
    checks.append(_check("ffmpeg", bool(ffmpeg),
                         "available" if ffmpeg else "missing"))

    cameras = []
    camera_checks = []
    config_errors = []
    if config.is_file():
        try:
            venue = load_venue(config)
            config_errors = validate_venue(venue)
            for camera in venue.get("cameras", []) if isinstance(
                    venue, dict) else []:
                detector = camera.get("detector") or {}
                engine = detector.get("engine")
                configured_model = detector.get("model")
                model = None
                if engine == "onnx" and isinstance(configured_model, str):
                    model = resolve_detector_model_path(
                        configured_model, bundled_lookup=bundled_lookup)
                present = bool(model and Path(model).is_file())
                cameras.append({
                    "id": camera.get("id"),
                    "source_kind": camera.get("source_kind", "unspecified"),
                    "mode": "alerting" if engine == "onnx" else "monitor_only",
                    "model_present": present,
                    "recording_enabled": camera.get("record_enabled", False)
                    is True,
                })
                cid = camera.get("id") or "unknown"
                if engine != "onnx":
                    camera_checks.append(_check(
                        f"camera:{cid}:honest_mode", True,
                        "monitor_only; alerts are disabled", blocking=False))
                    continue
                detail = "model present" if present else "configured model missing"
                if (not present and configured_model == BUNDLED_DETECTOR_REF
                        and macos_target and backend_dir is None):
                    detail = "bundled model not verified; specify --app-bundle"
                camera_checks.append(_check(f"camera:{cid}:model", present, detail))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            config_errors = [f"配置读取失败: {type(exc).__name__}"]
    checks.append(_check("config_valid", not config_errors,
                         "; ".join(config_errors) if config_errors else "valid"))

    checks.extend(camera_checks)

    blocking_passed = all(item["passed"] for item in checks
                          if item["blocking"])
    alerting_ready = bool(cameras) and all(
        camera["mode"] == "alerting" and camera["model_present"]
        for camera in cameras)
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "evidence_level": "automated_preflight",
        "host": {
            "platform": current_platform,
            "windows_release": platform.release() if current_platform == "win32"
            else None,
        },
        "config": {
            "path": str(config.resolve()),
            "expected_path": str(expected_config.resolve()),
            "camera_count": len(cameras),
        },
        "cameras": cameras,
        "checks": checks,
        "summary": {
            "launch_ready": blocking_passed,
            "alerting_ready": alerting_ready,
            "monitor_only": blocking_passed and bool(cameras) and
            not alerting_ready,
        },
        "not_verified": [
            "real_rtsp_stream",
            "real_detector_quality",
            "process_restart_persistence",
            "clean_non_admin_install",
            "installer_end_to_end",
            "long_running_stability",
        ],
    }


def write_report(path, report):
    """原子写入UTF-8报告；不覆盖时不会留下半文件。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)


def default_report_path(edition=None):
    filename = "macos-preflight.json" if (edition and edition.platform == "darwin") else "win11-preflight.json"
    return os.path.join(app_data_dir(), "evidence", filename)


def _run_preflight_cli(argv, *, edition, description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", default=edition.default_config())
    parser.add_argument("--report", default=default_report_path(edition))
    if edition.platform == "darwin":
        parser.add_argument("--app-bundle", help="指定用于检查内置权重的 .app 路径")
    args = parser.parse_args(argv)
    if edition is WIN11_WORKSTATION:
        report = collect_preflight(args.config)
    else:
        report = collect_preflight(args.config, edition=edition,
                                   app_bundle=args.app_bundle)
    write_report(args.report, report)
    summary = report["summary"]
    print("[OK] 自动预检通过" if summary["launch_ready"] else
          "[FAIL] 自动预检未通过")
    if summary["monitor_only"]:
        print("[提示] 当前为只预览不告警模式")
    print(f"[证据] {Path(args.report).resolve()}")
    print("[边界] 未验证真实RTSP、真实模型质量、进程重启、干净安装和长稳")
    return 0 if summary["launch_ready"] else 1


def main(argv=None):
    return _run_preflight_cli(
        argv,
        edition=WIN11_WORKSTATION,
        description="Win11发布前自动预检（不替代真实摄像头/安装验收）",
    )


def macos_main(argv=None):
    return _run_preflight_cli(
        argv,
        edition=MACOS_WORKSTATION,
        description="macOS发布前自动预检（不替代真实摄像头/安装验收）",
    )


if __name__ == "__main__":
    raise SystemExit(main())
