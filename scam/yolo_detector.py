"""yolo_detector.py —— YOLO 系列 ONNX 检测器适配（可选后端）。

为什么需要它：项目默认检测器是 RTMDet（Apache-2.0，可随包/可分发）。
但用户可能已有自己训练或购买的 YOLO 权重，禁止使用只是给他们添堵。
本模块让"指一个 YOLO ONNX 文件"就能用。

**许可证必须说清**：Ultralytics YOLO 系列是 AGPL-3.0，本项目**不分发**它的
权重，也不把 YOLO 作为默认；用户自备时由用户自行承担其许可义务。
"""

from __future__ import annotations

import numpy as np

#: YOLO 的 person 类别下标（COCO 80 类中 person=0）。
PERSON_CLASS_ID = 0


def _letterbox(frame_bgr, size=640):
    """YOLO 风格 letterbox；返回 (输入张量, 缩放比, 左填充, 上填充)。

    几何与归一化都走共用实现（onnx_prep），避免三个检测器各写一遍。
    """
    from .onnx_prep import letterbox_bgr, to_blob

    canvas, ratio, pad_left, pad_top = letterbox_bgr(frame_bgr, size)
    return to_blob(canvas, rgb=True, normalize="unit"), ratio, pad_left, pad_top


def nms(boxes, iou_threshold=0.45):
    """按置信度降序做 NMS（归一化坐标）；返回保留的框。"""
    if not boxes:
        return []
    ordered = sorted(boxes, key=lambda item: -item["conf"])
    kept = []
    for candidate in ordered:
        cx, cy, cw, ch = candidate["bbox"]
        cx2, cy2 = cx + cw, cy + ch
        duplicate = False
        for kept_box in kept:
            kx, ky, kw, kh = kept_box["bbox"]
            ix1, iy1 = max(cx, kx), max(cy, ky)
            ix2, iy2 = min(cx2, kx + kw), min(cy2, ky + kh)
            inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
            union = cw * ch + kw * kh - inter
            if union > 0 and inter / union > iou_threshold:
                duplicate = True
                break
        if not duplicate:
            kept.append(candidate)
    return kept


class YoloOnnxDetector:
    """YOLO11/8 系列 ONNX 检测器；只输出 person。"""

    def __init__(self, model_path, conf=0.40, size=640,
                 providers=("CPUExecutionProvider",)):
        import onnxruntime as ort
        options = ort.SessionOptions()
        # 与其余检测器同口径：模型加载时的 initializer 警告不影响推理结果，
        # 却会在每次启动写掉数百 KB 日志。
        options.log_severity_level = 3          # 3 = ERROR
        self.session = ort.InferenceSession(
            str(model_path), sess_options=options,
            providers=list(providers))
        self.input_name = self.session.get_inputs()[0].name
        self.conf = float(conf)
        self.size = int(size)

    def detect(self, frame_bgr):
        """返回归一化 [{cls, conf, bbox:[x,y,w,h]}]，与检测链契约同形。"""
        blob, ratio, pad_left, pad_top = _letterbox(frame_bgr, self.size)
        output = self.session.run(None, {self.input_name: blob})[0]
        prediction = output[0]
        # 兼容 (4+nc, N) 与 (N, 4+nc) 两种输出布局。
        if prediction.shape[0] < prediction.shape[1]:
            prediction = prediction.T
        height, width = frame_bgr.shape[:2]
        boxes = []
        for row in prediction:
            scores = row[4:]
            if scores.size <= PERSON_CLASS_ID:
                continue
            confidence = float(scores[PERSON_CLASS_ID])
            if confidence < self.conf:
                continue
            cx, cy, w, h = (float(v) for v in row[:4])
            x1 = (cx - w / 2 - pad_left) / ratio / width
            y1 = (cy - h / 2 - pad_top) / ratio / height
            x2 = (cx + w / 2 - pad_left) / ratio / width
            y2 = (cy + h / 2 - pad_top) / ratio / height
            x1 = max(0.0, min(x1, 1.0))
            y1 = max(0.0, min(y1, 1.0))
            x2 = max(0.0, min(x2, 1.0))
            y2 = max(0.0, min(y2, 1.0))
            if x2 - x1 <= 0.0 or y2 - y1 <= 0.0:
                continue
            boxes.append({"cls": "person", "conf": confidence,
                          "bbox": [x1, y1, x2 - x1, y2 - y1]})
        return nms(boxes)
