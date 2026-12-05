"""soak_camera.py —— 真实摄像头长稳浸泡（设计 P5）。

与合成浸泡的区别：走真实 RTSP 源 + 真实 VUS 观察链，检验
连接稳定性、线程/内存增长与事件库完整性。

不启用理解模型（模型吞吐会掩盖链路问题）；模型长稳另行验证。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _rss_mb():
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss
                     / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001
        return None


def _counts(db_path):
    if not os.path.isfile(db_path):
        return {}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            return {table: conn.execute(
                "SELECT COUNT(*) FROM " + table).fetchone()[0]
                for table in ("observations", "events", "evidence")}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def run_camera_soak(*, camera_cfg, seconds=300.0, sample_s=30.0,
                    work_dir=None):
    _ensure_path()
    import threading
    import tempfile
    from scam.win11_convergence import ConvergenceRuntime

    work = Path(work_dir) if work_dir else Path(
        tempfile.mkdtemp(prefix="scam-camsoak-"))
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    runtime = ConvergenceRuntime([camera_cfg], event_db=str(db),
                                 quiesce_s=30.0)
    samples = []
    started = time.time()
    runtime.start()
    try:
        while time.time() - started < seconds:
            time.sleep(min(sample_s, max(0.2, seconds -
                                         (time.time() - started))))
            samples.append({"t_s": round(time.time() - started, 1),
                            "threads": threading.active_count(),
                            "rss_mb": _rss_mb(),
                            "counts": _counts(str(db)),
                            "errors": len(runtime.status()["errors"])})
    finally:
        alive = runtime.stop()
    threads = [s["threads"] for s in samples]
    rss = [s["rss_mb"] for s in samples if s["rss_mb"] is not None]
    final = _counts(str(db))
    return {
        "schema": "scam.camera-soak/v1",
        "camera": camera_cfg.get("id"),
        "seconds": seconds,
        "samples": samples,
        "threads_start": threads[0] if threads else None,
        "threads_end": threads[-1] if threads else None,
        "rss_start_mb": rss[0] if rss else None,
        "rss_end_mb": rss[-1] if rss else None,
        "rss_growth_mb": (round(rss[-1] - rss[0], 1)
                          if len(rss) >= 2 else None),
        "threads_alive_after_stop": alive,
        "final_counts": final,
        "errors_total": samples[-1]["errors"] if samples else 0,
        "db_path": str(db),
        "ok": bool(not alive and final.get("events", 0) >= 1
                   and (threads[-1] if threads else 0)
                   <= (threads[0] if threads else 0)),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="真实摄像头长稳浸泡")
    parser.add_argument("--config", required=True,
                        help="场所档案（含 RTSP 相机）")
    parser.add_argument("--camera", default=None, help="相机 id；省略取第一个")
    parser.add_argument("--seconds", type=float, default=300.0)
    parser.add_argument("--sample", type=float, default=30.0)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    try:
        payload = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "reason": "config_unreadable",
                          "error": type(exc).__name__}))
        return 2
    cameras = [c for c in payload.get("cameras", []) if c.get("enabled", True)]
    if not cameras:
        print(json.dumps({"ok": False, "reason": "no_camera"}))
        return 2
    camera = cameras[0]
    if args.camera:
        matched = [c for c in cameras if c.get("id") == args.camera]
        if not matched:
            print(json.dumps({"ok": False, "reason": "camera_not_found"}))
            return 2
        camera = matched[0]
    report = run_camera_soak(camera_cfg=camera, seconds=args.seconds,
                             sample_s=args.sample)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
