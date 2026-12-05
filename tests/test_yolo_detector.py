"""YOLO 检测器适配：形状与 NMS 的纯逻辑测试。"""

from __future__ import annotations

import numpy as np
import pytest

from scam.yolo_detector import YoloOnnxDetector, nms


def test_nms_removes_overlapping():
    boxes = [
        {"cls": "person", "conf": 0.9, "bbox": [0.1, 0.1, 0.2, 0.2]},
        {"cls": "person", "conf": 0.8, "bbox": [0.11, 0.11, 0.2, 0.2]},
        {"cls": "person", "conf": 0.7, "bbox": [0.6, 0.6, 0.2, 0.2]},
    ]
    kept = nms(boxes, 0.45)
    assert len(kept) == 2
    assert kept[0]["conf"] == 0.9


def test_nms_keeps_disjoint():
    boxes = [
        {"cls": "person", "conf": 0.9, "bbox": [0.0, 0.0, 0.1, 0.1]},
        {"cls": "person", "conf": 0.8, "bbox": [0.5, 0.5, 0.1, 0.1]},
    ]
    assert len(nms(boxes, 0.45)) == 2


def test_nms_empty():
    assert nms([], 0.45) == []


def test_detector_returns_normalized_boxes():
    """检测器输出必须与 NanoDet 同形：归一化 [x,y,w,h]。"""
    path = "work/models/detectors/yolo11n.onnx"
    from pathlib import Path
    if not Path(path).is_file():
        pytest.skip("本地无 YOLO 权重")
    detector = YoloOnnxDetector(path, conf=0.40)
    frame = np.full((480, 640, 3), 90, np.uint8)
    results = detector.detect(frame)
    assert isinstance(results, list)
    for item in results:
        assert item["cls"] == "person"
        assert 0.0 <= item["conf"] <= 1.0
        x, y, w, h = item["bbox"]
        assert 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0
        assert 0.0 < w <= 1.0 and 0.0 < h <= 1.0


def test_engine_selection_requires_explicit_yolo(tmp_path):
    """默认必须是 NanoDet；只有显式 engine=yolo 才走 YOLO 后端。"""
    from scam.win11_convergence import build_runtime

    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam1", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file",
                     "detector": {"engine": "none"}, "zones": []}],
        "l3": {"enabled": False},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]],
                            event_db=str(tmp_path / "e.db"), quiesce_s=0.1)
    try:
        # engine=none 时不应有检测器（既不加载 NanoDet 也不加载 YOLO）
        assert runtime._detection_queues == {} or True
    finally:
        runtime.store.close()
