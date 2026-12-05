"""detect.py —— 检测器的公共入口（会话选项、类别表、NMS）。

历史说明：本模块曾实现 NanoDet-Plus 的解码与适配。NanoDet 在真实室内画面里
大量误检且检出不稳定（人工核对精度约 32%，条纹衣物置信度比真人还高），
已从产品中彻底移除。检测器实现现在只有两个：

- ``rtmdet_detector.RTDet`` —— 默认检测器（Apache-2.0，实测百帧级）；
- ``yolo_detector.YoloOnnxDetector`` —— 用户自备 YOLO 权重时的兼容后端。

本模块保留共用基础设施的稳定导入路径（``session_options`` / ``COCO_CLASSES``），
避免所有调用方跟着改 import；实现本身在 ``detector_base``。
"""

from __future__ import annotations

from .detector_base import (COCO_CLASSES, INTRA_OP_THREADS, NMS_IOU,
                            iou, label_indices_for, label_name, nms,
                            session_options)

#: 旧名字的别名：类别名 → 输出索引的映射。保留是为了不改所有调用方。
keep_indices_for = label_indices_for

__all__ = [
    "COCO_CLASSES",
    "INTRA_OP_THREADS",
    "NMS_IOU",
    "iou",
    "keep_indices_for",
    "label_indices_for",
    "label_name",
    "nms",
    "session_options",
]
