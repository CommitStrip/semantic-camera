"""bench_stress.py —— 高事件率压力测试。

上一轮基准里事件只有 1–2 个，没触发队列积压，"零丢弃"说明不了问题。
本轮用**快速变化素材**逼出高事件率，观察：

- 事件产生速率 vs 理解完成速率；
- 队列是否积压、是否按价值淘汰；
- 丢弃是否被如实记录；
- 内存与线程在压力下的变化。

纪律：压力下的丢弃是**预期行为**（算力有限），
关键看是否**丢得合理、记得清楚**，而不是假装不丢。
"""

from __future__ import annotations

import argparse
import json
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


def make_stress_video(path, *, frames=1500, change_every=8):
    """构造高事件率素材：每隔若干帧发生一次**整屏级**变化。

    变化幅度必须足够大：小幅移动只产生少数事件，逼不出队列积压。
    """
    import cv2
    import numpy as np

    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"),
                             25, (640, 480))
    for index in range(frames):
        frame = np.zeros((480, 640, 3), np.uint8)
        frame[60:420, 100:540] = 70
        phase = index // change_every
        # 整屏交替明暗 + 大块位移：单次变化幅度足够大才会开新事件。
        if phase % 2 == 0:
            frame[60:420, 100:540] = 180
        else:
            frame[60:420, 100:540] = 40
        x = 120 + (phase * 91) % 300
        y = 90 + (phase * 67) % 220
        frame[y:y + 160, x:x + 160] = 250 if phase % 3 else 10
        writer.write(frame)
    writer.release()
    return str(path)


def run(source, *, model_path, seconds=120.0, conf=0.20, sample_every=5.0):
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-stress-"))
    db = work / "events.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "stress", "enabled": True, "source": str(source),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": conf},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "local",
               "model_path": str(model_path)},
    }
    started = time.time()
    # 归并窗口压到最小：否则连续变化会被合并进同一事件，
    # 事件数上不去，也就压不出队列积压（实测多次都只有 3–4 个事件）。
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=0.5, merge_gap_s=0.2)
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
            except Exception:  # noqa: BLE001
                events = None
            samples.append({
                "t": round(time.time() - started, 1),
                "events": events,
                "submitted": status.get("submitted"),
                "ok": status.get("ok"),
                "dropped": status.get("dropped"),
                "evicted": status.get("evicted"),
                "abandoned": status.get("abandoned"),
                "queued": status.get("queued"),
            })
    finally:
        alive = runtime.stop()
    elapsed = round(time.time() - started, 1)
    counts = {}
    outcomes = {}
    described = 0
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events", "description_versions"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
            counts["described_events"] = conn.execute(
                "SELECT COUNT(DISTINCT event_id) FROM description_versions"
            ).fetchone()[0]
            for row in conn.execute(
                    "SELECT outcome, COUNT(*) n FROM understanding_attempts"
                    " GROUP BY outcome"):
                outcomes[row["outcome"]] = row["n"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        counts["db_error"] = type(exc).__name__
    return {
        "elapsed_s": elapsed,
        "counts": counts,
        "outcomes": outcomes,
        "worker": runtime.understanding.status(),
        "samples": samples,
        "threads_alive_after_stop": alive,
        "db": str(db),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="高事件率压力测试")
    parser.add_argument("--model", required=True)
    parser.add_argument("--source", default=None,
                        help="指定源；省略则自动构造高变化素材")
    parser.add_argument("--seconds", type=float, default=120.0)
    parser.add_argument("--conf", type=float, default=0.20)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    source = args.source
    if not source:
        work = Path(tempfile.mkdtemp(prefix="scam-stresssrc-"))
        source = make_stress_video(work / "stress.mp4")
        print("[stress] 构造素材 %s" % source, flush=True)
    report = run(source, model_path=args.model, seconds=args.seconds,
                 conf=args.conf)
    report["source"] = str(source)
    report["ok"] = True
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print("[stress] counts=%s" % json.dumps(report["counts"],
                                            ensure_ascii=False), flush=True)
    print("[stress] outcomes=%s" % json.dumps(report["outcomes"],
                                              ensure_ascii=False), flush=True)
    print("[stress] worker=%s" % json.dumps(report["worker"],
                                            ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
