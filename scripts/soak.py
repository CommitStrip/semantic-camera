"""soak.py —— 收敛主链长稳浸泡（设计 P5）。

只测事实，不测“感觉”：
- 线程数是否随运行增长（泄漏）；
- 进程 RSS 是否单调增长（内存泄漏）；
- 事件库是否始终可读、schema 是否完好；
- 停止后是否还有存活线程；
- 错误计数是否累积。

不连接真实摄像头：用合成适配器持续产生事件，压力可控可复现。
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


def _rss_mb():
    """当前进程 RSS（MB）；取不到返回 None。"""
    try:
        import psutil
        return round(psutil.Process(os.getpid()).memory_info().rss
                     / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001
        return None


def _thread_count():
    import threading
    return threading.active_count()


def _db_ok(db_path):
    if not os.path.isfile(db_path):
        return {"ok": False, "reason": "db_missing"}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            counts = {}
            for table in ("observations", "events", "evidence",
                          "description_versions"):
                try:
                    counts[table] = conn.execute(
                        "SELECT COUNT(*) FROM " + table).fetchone()[0]
                except sqlite3.Error:
                    counts[table] = None
            return {"ok": integrity == "ok", "user_version": version,
                    "integrity": integrity, "counts": counts}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "reason": type(exc).__name__}


def _synthetic_adapter(interval_s=0.05):
    """持续产出观察的适配器：每帧一条 motion，压力可控。"""
    import numpy as np
    from scam.observation import Observation

    class Adapter:
        run_id = "soak"

        def __init__(self):
            self.n = 0

        def read_frame(self):
            time.sleep(interval_s)
            self.n += 1
            observation = Observation.build(
                camera_id="soak-cam", run_id="soak", kind="motion",
                observed_at=1000.0 + self.n * interval_s,
                frame_id="f%d" % self.n)
            return (True, np.zeros((360, 640, 3), np.uint8),
                    [observation], 1000.0 + self.n * interval_s)

        def close(self):
            return None

    return Adapter()


def _ensure_repo_on_path():
    """直接运行脚本时仓库根不在 sys.path，必须显式补上。"""
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def run_soak(*, seconds=60.0, sample_s=5.0, interval_s=0.05,
             merge_gap_s=0.5, quiesce_s=1.0, work_dir=None):
    _ensure_repo_on_path()
    from scam.win11_convergence import ConvergenceRuntime

    work = Path(work_dir) if work_dir else Path(
        __import__("tempfile").mkdtemp(prefix="scam-soak-"))
    work.mkdir(parents=True, exist_ok=True)
    db = work / "events.db"
    runtime = ConvergenceRuntime(
        [{"id": "soak-cam", "source": "synthetic"}],
        event_db=str(db),
        adapter_factory=lambda camera: _synthetic_adapter(interval_s),
        merge_gap_s=merge_gap_s, quiesce_s=quiesce_s)
    samples = []
    started = time.time()
    runtime.start()
    try:
        while time.time() - started < seconds:
            time.sleep(min(sample_s, max(0.1, seconds -
                                         (time.time() - started))))
            samples.append({"t_s": round(time.time() - started, 1),
                            "threads": _thread_count(),
                            "rss_mb": _rss_mb(),
                            "errors": len(runtime.status()["errors"])})
    finally:
        alive = runtime.stop()
    db_state = _db_ok(str(db))
    threads_after = _thread_count()
    rss_values = [s["rss_mb"] for s in samples if s["rss_mb"] is not None]
    thread_values = [s["threads"] for s in samples]
    return {
        "schema": "scam.soak/v1",
        "seconds": seconds,
        "samples": samples,
        "threads_start": thread_values[0] if thread_values else None,
        "threads_end": thread_values[-1] if thread_values else None,
        "threads_after_stop": threads_after,
        "rss_start_mb": rss_values[0] if rss_values else None,
        "rss_end_mb": rss_values[-1] if rss_values else None,
        "rss_growth_mb": (round(rss_values[-1] - rss_values[0], 1)
                          if len(rss_values) >= 2 else None),
        "threads_alive_after_stop": alive,
        "db": db_state,
        "db_path": str(db),
        "ok": bool(db_state.get("ok") and not alive
                   and (thread_values[-1] if thread_values else 0)
                   <= (thread_values[0] if thread_values else 0)),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="收敛主链长稳浸泡")
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--sample", type=float, default=5.0)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run_soak(seconds=args.seconds, sample_s=args.sample,
                      interval_s=args.interval)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
