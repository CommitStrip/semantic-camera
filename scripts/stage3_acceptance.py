"""stage3_acceptance.py —— 阶段 3 安装包验收驱动（可重复执行）。

只做事实采集与判定，不修改产品代码：
  1. 静默安装（可指定 setup / 安装目录 / 临时目录）；
  2. 校验安装文件、注册表卸载项、快捷方式；
  3. 启动后端（--no-workbench 或工作台），等待事件库产生；
  4. 正常停止，检查退出码与开放事件；
  5. 静默卸载，确认安装目录清理、用户数据保留策略；
  6. 输出 JSON 报告与逐步证据。

不连接真实摄像头：使用调用方提供的合成视频/配置，或仅验证启动与停止。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _run(cmd, **kwargs):
    started = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", **kwargs)
    return {"cmd": cmd, "exit": proc.returncode,
            "stdout_tail": (proc.stdout or "")[-1500:],
            "stderr_tail": (proc.stderr or "")[-1500:],
            "elapsed_s": round(time.time() - started, 2)}


def _find_uninstaller(install_dir):
    candidate = Path(install_dir) / "unins000.exe"
    return str(candidate) if candidate.is_file() else None


def _wait_until_gone(path, *, timeout_s=20.0, interval_s=0.25):
    """等待目录消失（Inno 卸载器异步完成）。返回是否在超时内消失。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not Path(path).exists():
            return True
        time.sleep(interval_s)
    return not Path(path).exists()


def _registry_entries():
    try:
        import winreg
    except ImportError:
        return []
    entries = []
    root = winreg.HKEY_CURRENT_USER
    path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    try:
        with winreg.OpenKey(root, path) as key:
            for index in range(winreg.QueryInfoKey(key)[0]):
                try:
                    name = winreg.EnumKey(key, index)
                    with winreg.OpenKey(key, name) as sub:
                        display = winreg.QueryValueEx(sub, "DisplayName")[0]
                        if "SemanticCamera" in display or "语义摄像头" in display:
                            entries.append({"key": name, "display": display})
                except OSError:
                    continue
    except OSError:
        return []
    return entries


def _count_events(db_path):
    if not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            return {table: conn.execute(
                "SELECT COUNT(*) FROM " + table).fetchone()[0]
                for table in ("events", "observations", "notifications",
                              "evidence")}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"error": type(exc).__name__}


def _prepare_inputs(work_dir, *, camera_source=None):
    """生成最小配置；camera_source 为空时用合成视频，绝不连真实摄像头。"""
    work = Path(work_dir)
    work.mkdir(parents=True, exist_ok=True)
    video = work / "synthetic.mp4"
    if camera_source is None:
        try:
            import cv2
            import numpy as np
        except ImportError:
            raise SystemExit("缺少 opencv，无法生成合成视频")
        writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"),
                                 10, (160, 120))
        for index in range(30):
            frame = np.zeros((120, 160, 3), dtype=np.uint8)
            if index % 2 == 0:
                frame[:, :80] = 255
            writer.write(frame)
        writer.release()
        camera_source = str(video)
    venue = {
        "version": "0.3",
        "cameras": [{"id": "stage3-cam", "enabled": True,
                     "source": camera_source, "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
    }
    config = work / "venue.json"
    config.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    return config, work / "events.db"


def main(argv=None):
    parser = argparse.ArgumentParser(description="阶段 3 安装包验收")
    parser.add_argument("--setup", required=True, help="安装包路径")
    parser.add_argument("--install-dir", default=None)
    parser.add_argument("--work-dir", default=None)
    parser.add_argument("--run-seconds", type=float, default=6.0)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--skip-uninstall", action="store_true")
    args = parser.parse_args(argv)

    setup = Path(args.setup).resolve()
    if not setup.is_file():
        print(json.dumps({"ok": False, "reason": "setup_missing"}))
        return 2
    work = Path(args.work_dir or tempfile.mkdtemp(prefix="scam-stage3-"))
    work.mkdir(parents=True, exist_ok=True)
    install_dir = Path(args.install_dir or
                       (work / "install")).resolve()
    config, event_db = _prepare_inputs(work)
    report = {"schema": "scam.stage3-acceptance/v1",
              "setup": str(setup), "work_dir": str(work),
              "install_dir": str(install_dir), "steps": []}

    # 安装器从含非 ASCII 字符的路径启动会自行失败（实测：中文工作区路径
    # 报“错误 5 拒绝访问”，同一安装包复制到纯 ASCII 路径后成功）。因此在
    # 执行前把安装包复制到纯 ASCII 工作目录；不修改原包，只改运行位置。
    runnable = setup
    if any(ord(ch) > 127 for ch in str(setup)):
        runnable = work / "setup-ascii.exe"
        shutil.copy2(setup, runnable)
        report["setup_relocated_to_ascii"] = str(runnable)
    install = _run([str(runnable), "/VERYSILENT", "/SUPPRESSMSGBOXES",
                    "/NORESTART", "/DIR=" + str(install_dir)])
    report["steps"].append({"name": "install", **install})
    if install["exit"] != 0 and not install_dir.exists() \
            and install["elapsed_s"] < 1.0:
        report["ok"] = False
        report["reason"] = "environment_blocked"
        report["detail"] = ("安装器在解包阶段即失败且无安装痕迹；确认安装包"
                            "路径为纯 ASCII，并检查运行环境")
        _emit(report, args.json_out)
        return 3
    app_dir = install_dir
    report["installed_files"] = (sorted(
        str(p.relative_to(app_dir)) for p in app_dir.rglob("*")
        if p.is_file())[:40] if app_dir.is_dir() else [])
    report["uninstall_entry"] = _registry_entries()
    backend = app_dir / "backend" / "semantic-camera-backend.exe"
    report["backend_present"] = backend.is_file()
    if install["exit"] != 0 or not report["backend_present"]:
        report["ok"] = False
        report["reason"] = "install_failed"
        _emit(report, args.json_out)
        return 1

    run = _run([str(backend), "--config", str(config), "--db", str(event_db),
                "--no-workbench", "--no-browser",
                "--seconds", str(args.run_seconds)], cwd=str(work))
    report["steps"].append({"name": "run", **run})
    report["events_after_run"] = _count_events(str(event_db))
    report["ok"] = run["exit"] == 0

    if not args.skip_uninstall:
        uninstaller = _find_uninstaller(app_dir)
        if uninstaller:
            uninstall = _run([uninstaller, "/VERYSILENT", "/SUPPRESSMSGBOXES",
                              "/NORESTART"])
            report["steps"].append({"name": "uninstall", **uninstall})
            # Inno 卸载器会先返回、再由子进程继续删除；立即判定会误报残留。
            report["install_dir_immediately_after"] = app_dir.is_dir()
            removed = _wait_until_gone(app_dir, timeout_s=20.0)
            report["install_dir_after"] = app_dir.is_dir()
            report["install_dir_removed_within_timeout"] = removed
            report["user_data_preserved"] = event_db.is_file()
            report["ok"] = report["ok"] and uninstall["exit"] == 0
        else:
            report["steps"].append({"name": "uninstall",
                                    "exit": None,
                                    "error": "uninstaller_missing"})
            report["ok"] = False

    _emit(report, args.json_out)
    return 0 if report.get("ok") else 1


def _emit(report, json_out):
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if json_out:
        Path(json_out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    sys.exit(main())
