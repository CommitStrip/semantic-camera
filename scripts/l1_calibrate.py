"""l1_calibrate.py —— L1 检测阈值的真实校准（设计 P5）。

做法：
1. 从真实监控视频**密集抽帧**（稀疏抽帧会完全错过短暂出现的目标）；
2. 用最低阈值扫全片，记录所有检出及其置信度分布；
3. 把检出框裁出来拼成对照图，供人眼判断真/假阳性。

纪律：
- 不自动宣称"最优阈值"——精度必须由人看图标注；
- 未标注时报告明确写 labeled: false，不伪造精度。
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


def scan_video(video, detector, *, stride=10, limit_frames=None):
    """按固定步长扫全片；返回 [(帧号, 秒, 帧, [框])]。"""
    import cv2
    capture = cv2.VideoCapture(str(video))
    fps = capture.get(cv2.CAP_PROP_FPS) or 25.0
    hits = []
    index = 0
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        index += 1
        if limit_frames and index > limit_frames:
            break
        if index % stride:
            continue
        boxes = detect(detector, frame, 0.0)
        if boxes:
            hits.append((index, round(index / fps, 2), frame, boxes))
    capture.release()
    return hits


def detect(detector, frame, threshold):
    """单帧检测；返回 [(x1,y1,x2,y2,conf)]（像素，已按该阈值过滤）。

    检测器返回归一化框，且阈值在构造时确定；这里自行换算并过滤，
    避免为每档阈值重复加载模型。
    """
    results = detector.detect(frame) or []
    height, width = frame.shape[:2]
    boxes = []
    for item in results:
        confidence = float(item.get("conf") or 0.0)
        if confidence < threshold:
            continue
        raw = item.get("bbox")
        # 缺 bbox 或长度不对的条目必须**丢弃**：按零面积补出来会得到
        # 一堆原点垃圾框（已实测）。
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            continue
        try:
            x, y, w, h = (float(v) for v in raw)
        except (TypeError, ValueError):
            continue
        if w <= 0.0 or h <= 0.0:
            continue
        boxes.append((x * width, y * height, (x + w) * width,
                      (y + h) * height, confidence))
    return boxes


def build_sheet(hits, thresholds, out_dir, *, cell=160):
    """每档阈值一张拼图；同时返回各档数量与置信度分布。"""
    import cv2
    import numpy as np

    _ensure_path()
    from scam import image_io

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    confidences = [box[4] for _i, _s, _f, boxes in hits for box in boxes]
    stats = {}
    for threshold in thresholds:
        crops = []
        for index, seconds, frame, boxes in hits:
            for box in boxes:
                if box[4] < threshold:
                    continue
                x1, y1, x2, y2 = [int(round(v)) for v in box[:4]]
                x1, y1 = max(x1, 0), max(y1, 0)
                x2 = min(x2, frame.shape[1])
                y2 = min(y2, frame.shape[0])
                if x2 - x1 < 4 or y2 - y1 < 4:
                    continue
                crop = frame[y1:y2, x1:x2]
                crop = cv2.resize(crop, (cell, cell))
                cv2.putText(crop, "%.2f" % box[4], (4, 16),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1)
                cv2.putText(crop, "#%d" % index, (4, cell - 6),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, (0, 255, 255), 1)
                crops.append(crop)
        stats["%.2f" % threshold] = len(crops)
        if not crops:
            continue
        columns = min(len(crops), 8)
        rows = (len(crops) + columns - 1) // columns
        sheet = np.zeros((rows * cell, columns * cell, 3), np.uint8)
        for position, crop in enumerate(crops):
            row, col = divmod(position, columns)
            sheet[row * cell:(row + 1) * cell,
                  col * cell:(col + 1) * cell] = crop
        image_io.imwrite(str(out / ("conf_%.2f.jpg" % threshold)), sheet)
    return stats, confidences


def main(argv=None):
    parser = argparse.ArgumentParser(description="L1 检测阈值校准")
    parser.add_argument("--video", required=True)
    parser.add_argument("--model", default="models/person-detector.onnx")
    parser.add_argument("--stride", type=int, default=10,
                        help="每隔多少帧检测一次")
    parser.add_argument("--limit-frames", type=int, default=None)
    parser.add_argument("--thresholds", default="0.10,0.20,0.25,0.30,0.35,0.45")
    parser.add_argument("--out", default="work/convergence-stage0/l1-calibration")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)
    _ensure_path()
    from scam.detector_factory import load_detector

    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    detector = load_detector(args.model, conf=0.0, classes=["person"])
    hits = scan_video(args.video, detector, stride=args.stride,
                      limit_frames=args.limit_frames)
    stats, confidences = build_sheet(hits, thresholds, args.out)
    report = {
        "schema": "scam.l1-calibration/v1",
        "video": str(args.video),
        "stride": args.stride,
        "frames_with_detection": len(hits),
        "total_boxes": len(confidences),
        "confidence_min": round(min(confidences), 3) if confidences else None,
        "confidence_max": round(max(confidences), 3) if confidences else None,
        "counts_by_threshold": stats,
        "labeled": False,
        "note": ("精度必须由人看拼图标注；本报告只给各档检出数量，"
                 "未标注前不宣称最优阈值。"),
        "sheets": str(args.out),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
