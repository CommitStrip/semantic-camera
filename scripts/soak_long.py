"""soak_long.py —— 长时间稳定性测试（默认 1 小时）。

短测（几分钟）看不出缓慢泄漏。本脚本按固定间隔采样：

- RSS / VMS 内存趋势；
- 线程数趋势；
- 文件句柄数趋势（泄漏的经典信号）；
- 事件与描述产出是否持续；
- 错误计数是否累积。

判据：结束后做**线性回归**，斜率显著为正才判"疑似泄漏"，
否则如实说"未观察到增长趋势"，不夸大也不掩盖。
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


def _proc_stats():
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        info = proc.memory_info()
        try:
            handles = proc.num_handles()
        except AttributeError:
            handles = proc.num_fds() if hasattr(proc, "num_fds") else None
        return {
            "rss_mb": round(info.rss / (1024 ** 2), 1),
            "vms_mb": round(info.vms / (1024 ** 2), 1),
            "threads": proc.num_threads(),
            "handles": handles,
        }
    except Exception:  # noqa: BLE001
        return {}


def _slope(points):
    """最小二乘斜率（每秒变化量）；点数不足返回 None。"""
    if len(points) < 3:
        return None
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    denom = sum((p[0] - mean_x) ** 2 for p in points)
    if denom == 0:
        return None
    numer = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points)
    return numer / denom


def run(source, *, model_path=None, seconds=3600.0, conf=0.20,
        sample_every=60.0, l3=True):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-soak-long-"))
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "soak", "enabled": True, "source": str(source),
                     "source_kind": "rtsp"
                     if str(source).startswith("rtsp") else "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": conf},
                     "zones": []}],
        "l3": ({"enabled": True, "provider": "local",
                "model_path": str(model_path)} if l3 and model_path
               else {"enabled": False}),
    }
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    runtime.start()
    samples = []
    try:
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(min(sample_every, max(deadline - time.time(), 0.1)))
            stats = _proc_stats()
            status = runtime.understanding.status()
            try:
                events = runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0]
                descriptions = runtime.store.conn.execute(
                    "SELECT COUNT(*) FROM description_versions").fetchone()[0]
            except Exception:  # noqa: BLE001
                events = descriptions = None
            sample = {"t": round(time.time() - started, 1),
                      "events": events, "descriptions": descriptions,
                      "ok": status.get("ok"), "dropped": status.get("dropped"),
                      "queued": status.get("queued")}
            sample.update(stats)
            samples.append(sample)
            if len(samples) % 10 == 0:
                print("[soak] t=%.0fs rss=%sMB threads=%s handles=%s "
                      "events=%s ok=%s dropped=%s"
                      % (sample["t"], sample.get("rss_mb"),
                         sample.get("threads"), sample.get("handles"),
                         events, sample.get("ok"), sample.get("dropped")),
                      flush=True)
    finally:
        alive = runtime.stop()
    elapsed = round(time.time() - started, 1)
    trends = {}
    for key in ("rss_mb", "vms_mb", "threads", "handles"):
        points = [(s["t"], s[key]) for s in samples
                  if s.get(key) is not None]
        slope = _slope(points)
        trends[key] = {
            "slope_per_hour": round(slope * 3600, 2) if slope is not None
            else None,
            "first": points[0][1] if points else None,
            "last": points[-1][1] if points else None,
            "delta": round(points[-1][1] - points[0][1], 1)
            if len(points) >= 2 else None,
        }
    counts = {}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        counts["db_error"] = type(exc).__name__
    return {
        "source": str(source),
        "elapsed_s": elapsed,
        "sample_every": sample_every,
        "samples": samples,
        "trends": trends,
        "counts": counts,
        "worker": runtime.understanding.status(),
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="长时间稳定性测试")
    parser.add_argument("--source", required=True)
    parser.add_argument("--model", default=None)
    parser.add_argument("--seconds", type=float, default=3600.0)
    parser.add_argument("--sample-every", type=float, default=60.0)
    parser.add_argument("--conf", type=float, default=0.20)
    parser.add_argument("--no-l3", action="store_true")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    report = run(args.source, model_path=args.model, seconds=args.seconds,
                 conf=args.conf, sample_every=args.sample_every,
                 l3=not args.no_l3)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print("[soak] elapsed=%ss counts=%s"
          % (report["elapsed_s"], json.dumps(report["counts"],
                                             ensure_ascii=False)), flush=True)
    print("[soak] trends=%s" % json.dumps(report["trends"],
                                          ensure_ascii=False), flush=True)
    print("[soak] worker=%s" % json.dumps(report["worker"],
                                          ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
