"""bench.py —— 性能基准测试（可对实机 RTSP 或真实视频文件）。

测什么：
1. **读帧速率**：单路解码能跑多快（不含任何处理）；
2. **检测吞吐**：每秒能处理多少帧检测；
3. **全链路吞吐**：事件产生速率、理解完成速率、积压情况；
4. **资源占用**：RSS、线程数随时间变化。

纪律：
- 每个指标都给**实测值**，不给"理论值"；
- 失败如实记录（连不上就是连不上，不重试掩盖）；
- 输出结构化 JSON，便于对比不同版本。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def _rss_mb(pid=None):
    try:
        import psutil
        return round(psutil.Process(pid).memory_info().rss / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        return None


def _threads(pid=None):
    try:
        import psutil
        return psutil.Process(pid).num_threads()
    except Exception:  # noqa: BLE001
        return None


def probe_source(source, timeout_s=20.0):
    """能否打开源并读到帧；返回结构化结果。"""
    import cv2
    started = time.time()
    capture = cv2.VideoCapture(source)
    opened = capture.isOpened()
    frame = None
    ok = False
    if opened:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            ok, frame = capture.read()
            if ok:
                break
            time.sleep(0.2)
    shape = list(frame.shape) if ok and frame is not None else None
    capture.release()
    return {"source": source, "opened": opened, "read_ok": ok,
            "frame_shape": shape,
            "elapsed_s": round(time.time() - started, 2)}


def bench_read(source, seconds=10.0):
    """纯解码速率：不含任何处理。"""
    import cv2
    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        return {"ok": False, "error": "open_failed"}
    count = 0
    started = time.time()
    while time.time() - started < seconds:
        ok, _frame = capture.read()
        if not ok:
            break
        count += 1
    elapsed = time.time() - started
    capture.release()
    return {"ok": True, "frames": count,
            "elapsed_s": round(elapsed, 2),
            "fps": round(count / elapsed, 2) if elapsed > 0 else None}


def bench_detect(source, model, seconds=10.0, conf=0.20):
    """检测吞吐：每帧做一次检测。"""
    import cv2
    _ensure_path()
    from scam.detector_factory import load_detector

    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        return {"ok": False, "error": "open_failed"}
    detector = load_detector(model, conf=conf, classes=["person"])
    frames = 0
    boxes_total = 0
    started = time.time()
    while time.time() - started < seconds:
        ok, frame = capture.read()
        if not ok:
            break
        boxes = detector.detect(frame) or []
        boxes_total += len(boxes)
        frames += 1
    elapsed = time.time() - started
    capture.release()
    return {"ok": True, "frames": frames,
            "elapsed_s": round(elapsed, 2),
            "fps": round(frames / elapsed, 2) if elapsed > 0 else None,
            "boxes_total": boxes_total,
            "boxes_per_frame": round(boxes_total / frames, 2) if frames else 0}


def bench_chain(source, *, model_path, seconds=60.0, conf=0.20,
                l3=True, sample_every=5.0):
    """全链路吞吐：事件产生、理解完成、积压与资源占用。"""
    import sqlite3
    import tempfile as _tempfile
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(_tempfile.mkdtemp(prefix="scam-bench-"))
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "bench", "enabled": True, "source": str(source),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": conf},
                     "zones": []}],
        "l3": ({"enabled": True, "provider": "local",
                "model_path": str(model_path)} if l3 else {"enabled": False}),
    }
    started = time.time()
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=3.0)
    runtime.start()
    samples = []
    try:
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(sample_every)
            status = runtime.understanding.status()
            samples.append({
                "t": round(time.time() - started, 1),
                "submitted": status.get("submitted"),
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
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
            counts["evidence"] = {row["kind"]: row["n"] for row in
                                  conn.execute("SELECT kind, COUNT(*) n"
                                               " FROM evidence GROUP BY kind")}
            counts["attempts"] = {row["outcome"]: row["n"] for row in
                                  conn.execute(
                                      "SELECT outcome, COUNT(*) n"
                                      " FROM understanding_attempts"
                                      " GROUP BY outcome")}
        finally:
            conn.close()
    except sqlite3.Error as exc:
        counts["db_error"] = type(exc).__name__
    return {
        "ok": True,
        "elapsed_s": elapsed,
        "counts": counts,
        "worker": runtime.understanding.status(),
        "samples": samples,
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="性能基准测试")
    parser.add_argument("--source", required=True,
                        help="RTSP URL 或视频文件路径")
    parser.add_argument("--model", default=None, help="理解模型目录（可选）")
    parser.add_argument("--detector", default="models/person-detector.onnx")
    parser.add_argument("--conf", type=float, default=0.20)
    parser.add_argument("--read-seconds", type=float, default=10.0)
    parser.add_argument("--detect-seconds", type=float, default=10.0)
    parser.add_argument("--chain-seconds", type=float, default=60.0)
    parser.add_argument("--skip-chain", action="store_true")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    report = {"schema": "scam.bench/v1", "source": args.source}
    report["probe"] = probe_source(args.source)
    print("[bench] probe: %s" % json.dumps(report["probe"], ensure_ascii=False),
          flush=True)
    if not report["probe"]["read_ok"]:
        report["ok"] = False
        report["error"] = "source_unavailable"
        text = json.dumps(report, ensure_ascii=False, indent=2)
        if args.json_out:
            Path(args.json_out).write_text(text, encoding="utf-8")
        print(text)
        return 1
    report["read"] = bench_read(args.source, seconds=args.read_seconds)
    print("[bench] read: %s" % json.dumps(report["read"], ensure_ascii=False),
          flush=True)
    report["detect"] = bench_detect(args.source, args.detector,
                                    seconds=args.detect_seconds,
                                    conf=args.conf)
    print("[bench] detect: %s"
          % json.dumps(report["detect"], ensure_ascii=False), flush=True)
    if not args.skip_chain:
        if not args.model:
            report["chain"] = {"ok": False, "error": "model_required"}
        else:
            report["chain"] = bench_chain(
                args.source, model_path=args.model, seconds=args.chain_seconds,
                conf=args.conf)
            print("[bench] chain: %s"
                  % json.dumps({"elapsed_s": report["chain"]["elapsed_s"],
                                "counts": report["chain"]["counts"],
                                "worker": report["chain"]["worker"]},
                               ensure_ascii=False), flush=True)
    report["ok"] = True
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
