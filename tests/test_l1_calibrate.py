"""跨视频阈值校准：单视频结论不能外推。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.l1_calibrate as cal


def test_detect_filters_by_threshold():
    """低于阈值的框必须被过滤掉。"""
    class _Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.15,
                     "bbox": [0.1, 0.1, 0.2, 0.2]},
                    {"cls": "person", "conf": 0.45,
                     "bbox": [0.5, 0.5, 0.2, 0.2]}]

    import numpy as np
    frame = np.zeros((100, 100, 3), np.uint8)
    boxes = cal.detect(_Detector(), frame, 0.20)
    assert len(boxes) == 1
    assert boxes[0][4] == 0.45


def test_detect_converts_normalized_to_pixels():
    class _Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.5,
                     "bbox": [0.25, 0.5, 0.5, 0.25]}]

    import numpy as np
    frame = np.zeros((200, 400, 3), np.uint8)
    (x1, y1, x2, y2, _conf) = cal.detect(_Detector(), frame, 0.1)[0]
    assert (x1, y1, x2, y2) == (100.0, 100.0, 300.0, 150.0)


def test_detect_ignores_malformed_entries():
    """缺少 bbox 的条目按零面积处理，不产生框。"""
    import numpy as np

    class _Detector:
        def detect(self, frame):
            return [{"cls": "person", "conf": 0.9},
                    {"cls": "person", "conf": 0.8, "bbox": None}]

    frame = np.zeros((100, 100, 3), np.uint8)
    assert cal.detect(_Detector(), frame, 0.1) == []


def test_scan_video_uses_stride(tmp_path):
    """扫描按步长抽样：只检测被选中的帧。"""
    import numpy as np
    import cv2

    video = tmp_path / "clip.mp4"
    writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"),
                             10, (64, 64))
    for _ in range(20):
        writer.write(np.full((64, 64, 3), 90, np.uint8))
    writer.release()

    class _Counter:
        def __init__(self):
            self.calls = 0

        def detect(self, frame):
            self.calls += 1
            return []

    detector = _Counter()
    cal.scan_video(str(video), detector, stride=5)
    # 20 帧、步长 5 → 只检测第 5、10、15、20 帧
    assert detector.calls == 4, detector.calls
