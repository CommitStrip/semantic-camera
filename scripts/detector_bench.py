#!/usr/bin/env python3
"""检测模型评估：给定视频与模型，输出检出统计与抽样拼图。

为什么需要：没有标注真值时，模型好坏只能靠人看画面判断。这个工具把
"逐帧看 2000 帧"变成"看一张拼图"，10 分钟就能判断一个模型能不能用。

用法：
  python scripts/detector_bench.py --video <视频> --model <onnx>
  python scripts/detector_bench.py --video <视频> --model <onnx> --conf 0.3 --sample 16

产出（默认写到 work/detector-eval/）：
  - 控制台统计：检出数分布、零检出占比、推理帧率
  - <model>_<video>_sheet.jpg：抽样帧 + 检出框，供人工核对
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
from scam import image_io


def iter_frames(video):
    import cv2

    capture = cv2.VideoCapture(video)
    try:
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            yield frame
    finally:
        capture.release()


def build_sheet(frames, detector, out_path, sample):
    import cv2

    total = len(frames)
    picks = [int(round(i)) for i in np.linspace(0, total - 1, sample)]
    tiles = []
    counts = []
    for index in picks:
        frame = frames[index]
        results = detector.detect(frame)
        counts.append(len(results))
        vis = frame.copy()
        height, width = vis.shape[:2]
        for item in results:
            x, y, w, h = item["bbox"]
            cv2.rectangle(vis, (int(x * width), int(y * height)),
                          (int((x + w) * width), int((y + h) * height)),
                          (0, 255, 0), 2)
        cv2.putText(vis, "#%d n=%d" % (index, len(results)), (6, 20),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        tiles.append(cv2.resize(vis, (320, 240)))
    per_row = 4
    while len(tiles) % per_row:
        tiles.append(np.zeros_like(tiles[0]))
    rows = [np.hstack(tiles[i:i + per_row]) for i in range(0, len(tiles), per_row)]
    image_io.imwrite(out_path, np.vstack(rows))
    return picks, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="检测模型评估")
    parser.add_argument("--video", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--conf", type=float, default=None)
    parser.add_argument("--sample", type=int, default=12,
                        help="拼图抽样帧数（默认 12）")
    parser.add_argument("--max-frames", type=int, default=600,
                        help="统计上限帧数（默认 600，避免长视频跑太久）")
    parser.add_argument("--out-dir", default="work/detector-eval")
    args = parser.parse_args(argv)

    from scam.detector_factory import detect_model_kind, load_detector

    kind = detect_model_kind(args.model)
    if kind is None:
        print("无法识别模型格式：%s" % args.model)
        return 2
    detector = load_detector(args.model, conf=args.conf)
    frames = []
    for frame in iter_frames(args.video):
        frames.append(frame)
        if len(frames) >= args.max_frames:
            break
    if not frames:
        print("视频读不出帧：%s" % args.video)
        return 1
    counts = []
    start = time.time()
    for frame in frames:
        counts.append(len(detector.detect(frame)))
    elapsed = time.time() - start
    os.makedirs(args.out_dir, exist_ok=True)
    stem = "%s_%s" % (os.path.splitext(os.path.basename(args.model))[0],
                      os.path.splitext(os.path.basename(args.video))[0])
    sheet = os.path.join(args.out_dir, stem + "_sheet.jpg")
    picks, pick_counts = build_sheet(frames, detector, sheet, args.sample)
    print("模型格式     %s" % kind)
    print("推理帧率     %.1f fps（%d 帧 / %.1fs）"
          % (len(frames) / elapsed, len(frames), elapsed))
    print("检出数       中位 %.1f，最大 %d，零检出占比 %.1f%%"
          % (float(np.median(counts)), max(counts),
             100.0 * sum(1 for c in counts if c == 0) / len(counts)))
    print("抽样拼图     %s" % sheet)
    print("抽样帧       %s" % ", ".join("#%d n=%d" % (p, c)
                                     for p, c in zip(picks, pick_counts)))
    print("")
    print("注意：这只是检出统计，不是准确率——请打开拼图核对框对不对。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
