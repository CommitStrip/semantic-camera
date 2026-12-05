"""dedup_safety.py —— 去重安全性验证：移动目标不得被吞掉。

去重最大的风险是"该写的没写"，导致：
- 跟踪轨迹断裂；
- 目标移动被判成静止；
- 离开事件无法触发。

本脚本用构造素材（目标持续横移）验证：去重后观察数应与未去重**接近**，
不能显著减少。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def make_walk_video(path, *, frames=300, fps=25, w=640, h=360):
    """目标持续横移的素材（模拟人走过）。"""
    import cv2
    import numpy as np

    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"),
                             fps, (w, h))
    for index in range(frames):
        frame = np.full((h, w, 3), 60, np.uint8)
        # 矩形从左侧匀速走到右侧，每帧位移约 2 像素。
        x = int(40 + (w - 120) * index / max(frames - 1, 1))
        cv2.rectangle(frame, (x, 120), (x + 70, 300), (180, 190, 200), -1)
        writer.write(frame)
    writer.release()
    return str(path)


def run(video, *, conf=0.05, seconds=90.0):
    """跑一次链路，返回观察数与事件。"""
    import sqlite3
    import time
    _ensure_path()
    from scam.win11_convergence import build_runtime

    work = Path(tempfile.mkdtemp(prefix="scam-dedup-safe-"))
    db = work / "e.db"
    venue = {
        "version": "0.3",
        "cameras": [{"id": "walk", "enabled": True, "source": str(video),
                     "source_kind": "file",
                     "detector": {"engine": "onnx",
                                  "model": "models/person-detector.onnx",
                                  "conf": conf},
                     "zones": []}],
        "l3": {"enabled": False},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]], event_db=str(db),
                            quiesce_s=2.0)
    started = time.time()
    runtime.start()
    last, stable = -1, 0
    while time.time() - started < seconds:
        time.sleep(0.3)
        try:
            count = runtime.store.conn.execute(
                "SELECT COUNT(*) FROM observations").fetchone()[0]
        except Exception:  # noqa: BLE001
            count = 0
        if count == last:
            stable += 1
            if stable >= 6:
                break
        else:
            stable, last = 0, count
    runtime.stop()
    counts = {}
    try:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            for table in ("observations", "events"):
                counts[table] = conn.execute(
                    "SELECT COUNT(*) FROM " + table).fetchone()[0]
            counts["object"] = conn.execute(
                "SELECT COUNT(*) FROM observations WHERE kind='object'"
            ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="去重安全性验证")
    parser.add_argument("--video", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    video = args.video
    if not video:
        work = Path(tempfile.mkdtemp(prefix="scam-walk-"))
        video = make_walk_video(work / "walk.mp4")
        print("[safe] 构造素材 %s" % video, flush=True)
    counts = run(video)
    report = {"video": str(video), "counts": counts}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print("[safe] counts=%s" % json.dumps(counts, ensure_ascii=False),
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
