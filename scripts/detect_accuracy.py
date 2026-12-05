"""detect_accuracy.py —— 多帧检测精度统计。

单帧结论不可靠。本脚本从实机流按间隔抽 N 帧，用指定阈值检测，
把**每个框裁出来拼成一张图**，供人眼逐框标注真假。

输出：
- 每档阈值的框数；
- 拼图（每格标置信度与帧号），供人工核对；
- 标注结果回填后即可算精度。

纪律：脚本**不自动判真假**——精度必须人看拼图得出。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _ensure_path():
    root = str(REPO)
    if root not in sys.path:
        sys.path.insert(0, root)


def grab_frames(source, count=20, every_s=1.0):
    """按时间间隔抓帧；返回 [(序号, 秒, 帧)]。"""
    import cv2
    capture = cv2.VideoCapture(source)
    if not capture.isOpened():
        return []
    fps = capture.get(cv2.CAP_PROP_FPS) or 25.0
    step = max(int(fps * every_s), 1)
    frames = []
    index = 0
    while len(frames) < count:
        ok, frame = capture.read()
        if not ok:
            break
        if index % step == 0:
            frames.append((index, round(index / fps, 1), frame))
        index += 1
    capture.release()
    return frames


def collect(frames, detector, threshold):
    """收集所有框及其裁剪图。"""
    collected = []
    for index, seconds, frame in frames:
        height, width = frame.shape[:2]
        for det in detector.detect(frame) or []:
            conf = float(det.get("conf") or 0.0)
            if conf < threshold:
                continue
            bx, by, bw, bh = (float(v) for v in det["bbox"])
            x1, y1 = int(bx * width), int(by * height)
            x2, y2 = int((bx + bw) * width), int((by + bh) * height)
            x1, y1 = max(x1, 0), max(y1, 0)
            x2, y2 = min(x2, width), min(y2, height)
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue
            collected.append({
                "frame_index": index, "seconds": seconds,
                "conf": round(conf, 3),
                "crop": frame[y1:y2, x1:x2].copy(),
            })
    return collected


def build_sheet(collected, path, *, cell=140, columns=10):
    """把框裁图拼成一张图，每格标置信度与帧号。"""
    import cv2
    import numpy as np

    _ensure_path()
    from scam import image_io

    if not collected:
        return None
    rows = (len(collected) + columns - 1) // columns
    sheet = np.zeros((rows * cell, columns * cell, 3), np.uint8)
    for position, item in enumerate(collected):
        crop = cv2.resize(item["crop"], (cell, cell))
        cv2.putText(crop, "%.2f" % item["conf"], (3, 14),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 0), 1)
        cv2.putText(crop, "#%d" % position, (3, cell - 5),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 255, 255), 1)
        row, col = divmod(position, columns)
        sheet[row * cell:(row + 1) * cell,
              col * cell:(col + 1) * cell] = crop
    image_io.imwrite(str(path), sheet)
    return str(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="多帧检测精度统计")
    parser.add_argument("--source", required=True)
    parser.add_argument("--model", default="models/person-detector.onnx")
    parser.add_argument("--frames", type=int, default=20)
    parser.add_argument("--every", type=float, default=1.0)
    parser.add_argument("--thresholds", default="0.20,0.25,0.30,0.35")
    parser.add_argument("--out", default="work/convergence-stage0/detect-accuracy")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    from scam.detector_factory import load_detector

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    frames = grab_frames(args.source, count=args.frames, every_s=args.every)
    if not frames:
        print(json.dumps({"ok": False, "error": "no_frames"}))
        return 1
    detector = load_detector(args.model, conf=0.0, classes=["person"])
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    report = {"schema": "scam.detect-accuracy/v1",
              "source": args.source, "frames": len(frames),
              "thresholds": {}}
    for threshold in thresholds:
        collected = collect(frames, detector, threshold)
        sheet = build_sheet(collected, out / ("conf_%.2f.jpg" % threshold))
        report["thresholds"]["%.2f" % threshold] = {
            "boxes": len(collected),
            "sheet": sheet,
            "conf_range": ([min(c["conf"] for c in collected),
                            max(c["conf"] for c in collected)]
                           if collected else None),
        }
        print("[det] conf=%.2f boxes=%d sheet=%s"
              % (threshold, len(collected), sheet), flush=True)
    report["labeled"] = False
    report["note"] = "精度需人看拼图逐框标注；脚本不自动判真假。"
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
