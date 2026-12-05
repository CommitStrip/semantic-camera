"""bench_multi.py —— 多路并发性能测试。

单路基准已经做过，但方案 P0 要求工作台支持多相机。本轮测：

- N 路同时接入时，总读帧速率是否线性；
- 检测是否成为瓶颈（单路已接近 25fps）；
- 内存与线程随路数的增长；
- 每路事件是否都正常落库。

纪律：跑不动就如实说跑不动，不给"理论可扩展"的结论。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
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
                     / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        return None


def _threads():
    try:
        import psutil
        return psutil.Process(os.getpid()).num_threads()
    except Exception:  # noqa: BLE001
        return None


def run(sources, *, model_path=None, seconds=60.0, conf=0.20,
        l3=True, sample_every=10.0):
    """多路并发：每路一个相机，共用一个理解队列。"""
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-multi-"))
    db = work / "events.db"
    cameras = []
    for index, source in enumerate(sources):
        cameras.append({
            "id": "cam%d" % index, "enabled": True, "source": str(source),
            "source_kind": "file" if not str(source).startswith("rtsp")
            else "rtsp",
            "detector": {"engine": "onnx",
                         "model": "models/person-detector.onnx",
                         "conf": conf},
            "zones": [],
        })
    venue = {"version": "0.3", "cameras": cameras,
             "l3": ({"enabled": True, "provider": "local",
                     "model_path": str(model_path)} if l3 and model_path
                    else {"enabled": False})}
    baseline_rss = _rss_mb()
    baseline_threads = _threads()
    started = time.time()
    runtime = build_runtime(venue, cameras, event_db=str(db), quiesce_s=3.0)
    runtime.start()
    samples = []
    try:
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(sample_every)
            status = runtime.understanding.status()
            try:
                events = runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0]
                observations = runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM observations").fetchone()[0]
            except Exception:  # noqa: BLE001
                events = observations = None
            samples.append({
                "t": round(time.time() - started, 1),
                "events": events,
                "observations": observations,
                "ok": status.get("ok"),
                "dropped": status.get("dropped"),
                "queued": status.get("queued"),
                "rss_mb": _rss_mb(),
                "threads": _threads(),
            })
    finally:
        alive = runtime.stop()
    elapsed = round(time.time() - started, 1)
    counts = {}
    per_camera = {}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
            for row in conn.execute(
                    "SELECT camera_id, COUNT(*) n FROM observations"
                    " GROUP BY camera_id"):
                per_camera[row["camera_id"]] = row["n"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        counts["db_error"] = type(exc).__name__
    return {
        "cameras": len(sources),
        "elapsed_s": elapsed,
        "counts": counts,
        "per_camera_observations": per_camera,
        "worker": runtime.understanding.status(),
        "samples": samples,
        "baseline": {"rss_mb": baseline_rss, "threads": baseline_threads},
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="多路并发性能测试")
    parser.add_argument("--source", action="append", required=True,
                        help="可重复指定，每个是一条流/文件")
    parser.add_argument("--model", default=None)
    parser.add_argument("--seconds", type=float, default=60.0)
    parser.add_argument("--conf", type=float, default=0.20)
    parser.add_argument("--no-l3", action="store_true")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run(args.source, model_path=args.model, seconds=args.seconds,
                 conf=args.conf, l3=not args.no_l3)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print("[multi] cameras=%s elapsed=%ss counts=%s"
          % (report["cameras"], report["elapsed_s"],
             json.dumps(report["counts"], ensure_ascii=False)), flush=True)
    print("[multi] per_camera=%s"
          % json.dumps(report["per_camera_observations"],
                       ensure_ascii=False), flush=True)
    s = report["samples"]
    if s:
        print("[multi] rss %s -> %s MB, threads %s -> %s"
              % (report["baseline"]["rss_mb"], s[-1].get("rss_mb"),
                 report["baseline"]["threads"], s[-1].get("threads")),
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
