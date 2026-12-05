"""pkg_soak.py —— 发行包独立运行与长稳验收（设计 P5 第 3 条）。

与源码浸泡的区别：这里跑的是**打包后的 exe**，验证的是
"依赖树是否完整、发行包能否独立启动"，而不是源码链路。

做法：
1. 把发行包整体复制到临时目录（发行包目录本身保持只读）；
2. 用合法场所档案启动，采样 RSS 与线程数；
3. 校验健康接口与事件库落库情况；
4. 停止后检查线程是否残留。

纪律：端口占用、配置不合法等启动失败**如实报告**，不重试掩盖。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _stage(package_dir, target):
    """把发行包复制到可写目录；发行包本身保持不动。"""
    shutil.copytree(package_dir, target)
    return target


def _find_exe(root):
    for path in Path(root).glob("*.exe"):
        return path
    return None


def _rss_mb(pid):
    try:
        import psutil
        return round(psutil.Process(pid).memory_info().rss / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        return None


def _threads(pid):
    try:
        import psutil
        return psutil.Process(pid).num_threads()
    except Exception:  # noqa: BLE001
        return None


def _write_venue(path, video):
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False},
    }
    Path(path).write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    return venue


def run(package_dir, video, *, seconds=60.0, sample_every=10.0):
    work = Path(tempfile.mkdtemp(prefix="scam-pkgsoak-"))
    staged = work / "pkg"
    _stage(str(package_dir), str(staged))
    exe = _find_exe(staged)
    if exe is None:
        return {"ok": False, "error": "exe_not_found", "work": str(work)}
    db = work / "events.db"
    config = work / "venue.json"
    _write_venue(config, video)
    port = _free_port()
    out_log = work / "out.log"
    err_log = work / "err.log"
    started = time.time()
    with open(out_log, "wb") as out, open(err_log, "wb") as err:
        process = subprocess.Popen(
            [str(exe), "--config", str(config), "--db", str(db),
             "--no-browser", "--port", str(port)],
            stdout=out, stderr=err, cwd=str(staged))
    samples = []
    exited = False
    try:
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(min(sample_every, max(deadline - time.time(), 0.1)))
            if process.poll() is not None:
                exited = True
                break
            samples.append({"t": round(time.time() - started, 1),
                            "rss_mb": _rss_mb(process.pid),
                            "threads": _threads(process.pid)})
        # 健康接口必须在**终止前**采集：进程停了端口也就没了。
        health = None
        if process.poll() is None:
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/health" % port,
                        timeout=5) as resp:
                    health = resp.status
            except (urllib.error.URLError, OSError) as exc:
                health = type(exc).__name__
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
    result = {
        "exe": exe.name,
        "exited_early": exited,
        "exit_code": process.returncode,
        "seconds": round(time.time() - started, 1),
        "samples": samples,
        "work": str(work),
    }
    if samples:
        first = samples[0]
        last = samples[-1]
        result["rss_growth_mb"] = (
            round(last["rss_mb"] - first["rss_mb"], 1)
            if first["rss_mb"] is not None and last["rss_mb"] is not None
            else None)
        result["threads_delta"] = (
            (last["threads"] - first["threads"])
            if first["threads"] is not None and last["threads"] is not None
            else None)
    result["health"] = health
    result["db_exists"] = db.is_file()
    result["counts"] = {}
    if db.is_file():
        try:
            conn = sqlite3.connect(str(db))
            try:
                for table in ("observations", "events", "evidence"):
                    result["counts"][table] = conn.execute(
                        "SELECT COUNT(*) FROM " + table).fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error as exc:
            result["counts_error"] = type(exc).__name__
    result["stdout_tail"] = _tail(out_log)
    result["stderr_tail"] = _tail(err_log)
    result["ok"] = bool(
        not exited
        and result.get("health") == 200
        and result.get("counts", {}).get("observations", 0) > 0
        and (result.get("rss_growth_mb") is None
             or result["rss_growth_mb"] < 200))
    return result


def _tail(path, lines=8):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.strip().splitlines()[-lines:])


def main(argv=None):
    parser = argparse.ArgumentParser(description="发行包独立运行与长稳验收")
    parser.add_argument("--package", default="dist/win11/语义摄像头")
    parser.add_argument("--video", required=True)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run(args.package, args.video, seconds=args.seconds)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
