"""detect_compare.py —— 多个检测器在同一批真实帧上的精度对比。

输出每档阈值的**框裁图拼图**，供人工逐框核对；
不自动判真假——精度必须人看拼图得出。

纪律：同一批帧、同一批阈值，才能横向比较。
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


def grab_frames(source, count=15, every_s=2.0):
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


def _letterbox(frame, size=640):
    """YOLO 风格 letterbox；返回 (输入张量, 比例, 左填充, 上填充)。"""
    import cv2
    import numpy as np

    height, width = frame.shape[:2]
    ratio = min(size / width, size / height)
    new_w, new_h = int(round(width * ratio)), int(round(height * ratio))
    canvas = np.full((size, size, 3), 114, np.uint8)
    pad_left, pad_top = (size - new_w) // 2, (size - new_h) // 2
    canvas[pad_top:pad_top + new_h, pad_left:pad_left + new_w] = cv2.resize(
        frame, (new_w, new_h))
    blob = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    return blob.transpose(2, 0, 1)[np.newaxis], ratio, pad_left, pad_top


class YoloDetector:
    """YOLO11 ONNX 检测器（输出 4+nc 的候选框，需 NMS）。"""

    def __init__(self, model_path, conf=0.20, size=640):
        import onnxruntime as ort
        self.session = ort.InferenceSession(
            str(model_path), providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        self.conf = float(conf)
        self.size = int(size)

    def detect(self, frame):
        import numpy as np

        blob, ratio, pad_left, pad_top = _letterbox(frame, self.size)
        out = self.session.run(None, {self.input_name: blob})[0]
        # 形状 (1, 4+nc, N) 或 (1, N, 4+nc)
        pred = out[0]
        if pred.shape[0] < pred.shape[1]:
            pred = pred.T
        boxes = []
        for row in pred:
            scores = row[4:]
            if scores.size == 0:
                continue
            class_id = int(scores.argmax())
            confidence = float(scores[class_id])
            if confidence < self.conf:
                continue
            if class_id != 0:          # 只要 person
                continue
            cx, cy, w, h = (float(v) for v in row[:4])
            x1 = (cx - w / 2 - pad_left) / ratio
            y1 = (cy - h / 2 - pad_top) / ratio
            x2 = (cx + w / 2 - pad_left) / ratio
            y2 = (cy + h / 2 - pad_top) / ratio
            height, width = frame.shape[:2]
            x1 = max(0.0, min(x1 / width, 1.0))
            y1 = max(0.0, min(y1 / height, 1.0))
            x2 = max(0.0, min(x2 / width, 1.0))
            y2 = max(0.0, min(y2 / height, 1.0))
            boxes.append({"cls": "person", "conf": confidence,
                          "bbox": [x1, y1, x2 - x1, y2 - y1]})
        return _nms(boxes, 0.45)


def _nms(boxes, iou_threshold):
    """按置信度降序做 NMS（归一化坐标）。"""
    if not boxes:
        return []
    boxes = sorted(boxes, key=lambda b: -b["conf"])
    kept = []
    for candidate in boxes:
        cx, cy, cw, ch = candidate["bbox"]
        cx2, cy2 = cx + cw, cy + ch
        drop = False
        for kept_box in kept:
            kx, ky, kw, kh = kept_box["bbox"]
            kx2, ky2 = kx + kw, ky + kh
            ix1, iy1 = max(cx, kx), max(cy, ky)
            ix2, iy2 = min(cx2, kx2), min(cy2, ky2)
            iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
            inter = iw * ih
            union = cw * ch + kw * kh - inter
            if union > 0 and inter / union > iou_threshold:
                drop = True
                break
        if not drop:
            kept.append(candidate)
    return kept


def build_sheet(frames, detector, threshold, path, *, cell=130, columns=10):
    import cv2
    import numpy as np

    _ensure_path()
    from scam import image_io

    crops = []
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
            crop = cv2.resize(frame[y1:y2, x1:x2], (cell, cell))
            cv2.putText(crop, "%.2f" % conf, (3, 13),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.38, (0, 255, 0), 1)
            crops.append(crop)
    if not crops:
        return 0, None
    rows = (len(crops) + columns - 1) // columns
    sheet = np.zeros((rows * cell, columns * cell, 3), np.uint8)
    for position, crop in enumerate(crops):
        row, col = divmod(position, columns)
        sheet[row * cell:(row + 1) * cell,
              col * cell:(col + 1) * cell] = crop
    image_io.imwrite(str(path), sheet)
    return len(crops), str(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description="检测器精度对比")
    parser.add_argument("--source", required=True)
    parser.add_argument("--frames", type=int, default=15)
    parser.add_argument("--every", type=float, default=2.0)
    parser.add_argument("--thresholds", default="0.20,0.30,0.40")
    parser.add_argument("--out", default="work/convergence-stage0/detect-compare")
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
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]
    models = {}
    default_model = Path("models/rtmdet-n-person.onnx")
    if default_model.is_file():
        models["rtmdet-n-person"] = load_detector(
            default_model, conf=0.0, classes=["person"])
    # 对比用的其它权重：用户自备时才会出现，本仓库不分发。
    for label, path in (("yolo11n", Path("work/models/detectors/yolo11n.onnx")),
                        ("rtmdet-m-person",
                         Path("work/models/detectors/rtmdet-m-person.onnx"))):
        if path.is_file():
            models[label] = load_detector(path, conf=0.0, classes=["person"])
    if not models:
        print(json.dumps({"ok": False, "error": "no_model",
                          "hint": "先用 scripts/fetch_models.py 取默认检测模型"}))
        return 1
    report = {"schema": "scam.detect-compare/v1", "frames": len(frames),
              "models": {}}
    for name, detector in models.items():
        report["models"][name] = {}
        for threshold in thresholds:
            count, sheet = build_sheet(
                frames, detector, threshold,
                out / ("%s_%.2f.jpg" % (name, threshold)))
            report["models"][name]["%.2f" % threshold] = {
                "boxes": count, "sheet": sheet}
            print("[cmp] %-9s conf=%.2f boxes=%-4d %s"
                  % (name, threshold, count, sheet), flush=True)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.json_out:
        Path(args.json_out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
