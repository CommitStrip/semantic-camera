"""detector_base.py —— 检测器共用的基础设施（会话选项、类别表、NMS）。

为什么单独一层：检测器有三个实现（RTMDet 主用、YOLO 兼容、嵌入器共用会话），
它们都需要同一套「有界线程的 onnxruntime 会话」和「COCO 类别名 ↔ 输出索引」
映射。各写一遍就会出现三处不一致——改一处漏两处只是时间问题。
"""

from __future__ import annotations

#: COCO 80 类：类别名 ↔ 模型输出索引的唯一事实源。
#: 配置里的 classes 是「保留哪些类别」的名称列表，不是按位置对齐的标签表。
COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard",
    "sports ball", "kite", "baseball bat", "baseball glove", "skateboard",
    "surfboard", "tennis racket", "bottle", "wine glass", "cup", "fork",
    "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv",
    "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave",
    "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
)

#: 会"产生行动"的主体类别：监控里任何会动、会进出、会改变场景的东西都
#: 是值得描述的片段，不只是人。默认开启这一组，而不是只开 person——
#: 只开 person 时车、动物、自行车在画面上经过会被完全丢弃，记录里只剩
#: "画面发生变化"，用户拿不到任何语义。
#:
#: 明确的静止物（椅子、杯子、床…）不在默认组：它们不自己行动，纳入会
#: 让每条记录都被家具刷屏。需要时按相机在配置里加。
ACTION_SUBJECT_CLASSES = (
    "person",
    "bicycle", "car", "motorcycle", "bus", "train", "truck", "boat",
    "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe",
)

#: 可能被人携带/搬运、或自身会移动的物件（推车、行李、伞等）。
#: 单独一组：它们常是"谁带了什么东西"这类语义的关键，但置信度偏低。
#: 注意：只收 COCO 80 类里存在的名称——不在表里的名字会被 label_indices_for
#: fail-closed 拒绝（例如 stroller 不在 COCO 中，写进来会直接报错）。
PORTABLE_CLASSES = (
    "backpack", "umbrella", "handbag", "suitcase", "skateboard",
)

#: 监控场景的推荐默认：行动主体 + 可携带物。
DEFAULT_SURVEILLANCE_CLASSES = ACTION_SUBJECT_CLASSES + PORTABLE_CLASSES

#: 出厂**窄**默认：只检测人物。
#:
#: 与上面的宽类别并存，不替换它：旧共享入口 scam.nvr 仍按宽
#: 类别跑（车、动物经过也要留下记录），Win11 收敛链改用这一组，让新装机
#: 默认只出人物事件；要车/动物时按相机在配置里加类别即可。
DEFAULT_PERSON_CLASSES = ("person",)

#: onnxruntime 默认按逻辑核数开 intra-op 线程。对 320×320 / 640×640 这类输入，
#: 线程调度开销会吃掉并行收益；限到 2 线程后墙钟更快、CPU 占用降到 1/9。
#: 需要调优的宿主直接改这个常量即可（有界小值是刻意的，不是保守）。
INTRA_OP_THREADS = 2

#: NMS 的 IoU 阈值：同一目标被重复框住时保留置信度最高的那个。
NMS_IOU = 0.45


def default_ort_providers(available=None, *, platform=None):
    """按当前平台选择 ONNX Runtime Execution Providers。

    优先级：CUDA（Linux/Windows GPU）> CoreML（macOS Apple Silicon）> CPU。
    设置 `SCAM_DISABLE_COREML=1` 可显式禁用 CoreML。
    """
    import os
    import sys

    plat = platform or sys.platform
    if available is None:
        import onnxruntime as ort
        available = ort.get_available_providers()
    avail = list(available)
    if "CUDAExecutionProvider" in avail:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    if (
        plat == "darwin"
        and "CoreMLExecutionProvider" in avail
        and os.environ.get("SCAM_DISABLE_COREML") != "1"
    ):
        return ["CoreMLExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def create_ort_session(model_path, *, providers=None, options=None):
    """创建受控 onnxruntime 会话；自动选择的硬件 EP 初始化失败时回退 CPU。"""
    import onnxruntime as ort

    opts = options if options is not None else session_options()
    explicit = providers is not None
    chosen = list(providers) if explicit else default_ort_providers()
    try:
        return ort.InferenceSession(str(model_path), opts, providers=chosen)
    except Exception:
        if explicit or chosen == ["CPUExecutionProvider"]:
            raise
        return ort.InferenceSession(
            str(model_path), opts, providers=["CPUExecutionProvider"]
        )


def session_options():
    """受控的 onnxruntime 会话选项：线程数有界，避免小模型线程超订。

    日志级别降到 ERROR：实测模型加载时 ONNX Runtime 会为数百个 initializer
    各打一条 WARNING，单次启动就往 stderr 写掉约 480KB。这些警告（导出工具
    把权重同时列进 graph inputs）不影响推理结果，却会让维护者以为出了问题。
    真正的错误仍然会输出。
    """
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = INTRA_OP_THREADS
    options.log_severity_level = 3          # 3 = ERROR，屏蔽 WARNING
    return options


def label_indices_for(classes, *, num_classes=80):
    """把类别名称列表映射为模型输出通道索引；未知名称 fail-closed。

    大小写与首尾空白不敏感；重复名称去重；空列表视为配置错误——
    绝不静默解释为"全开"或"全关"。
    """
    lookup = {name.lower(): idx
              for idx, name in enumerate(COCO_CLASSES[:num_classes])}
    indices = []
    for name in classes:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"检测类别名必须是非空字符串: {name!r}")
        idx = lookup.get(name.strip().lower())
        if idx is None:
            raise ValueError(
                f"未知检测类别名: {name!r}"
                f"（应为 COCO 英文类别名，如 person/bottle/car，"
                f"共 {num_classes} 类）")
        if idx not in indices:
            indices.append(idx)
    if not indices:
        raise ValueError("检测类别列表为空（至少配置一个类别名称）")
    return tuple(sorted(indices))


def label_name(index, *, num_classes=80):
    """按模型输出索引取规范类名；越界索引如实回退为数字字符串。"""
    if isinstance(index, int) and 0 <= index < min(num_classes, len(COCO_CLASSES)):
        return COCO_CLASSES[index]
    return str(index)


def iou(a, b):
    """归一化 [x, y, w, h] 两框的 IoU。"""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[0] + a[2], b[0] + b[2])
    y2 = min(a[1] + a[3], b[1] + b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def nms(boxes, threshold=NMS_IOU):
    """按置信度降序做贪心 NMS；返回保留的框（就地补 cx/cy）。

    跟踪器与网格判定都要吃归一化中心点，所以在这里一次补好，
    避免每个调用方各自算一遍、算错一个就整条链偏移。
    """
    ordered = sorted(boxes, key=lambda item: -item["conf"])
    kept = []
    for candidate in ordered:
        if any(iou(candidate["bbox"], item["bbox"]) >= threshold
               for item in kept):
            continue
        box = candidate["bbox"]
        candidate["cx"] = box[0] + box[2] / 2.0
        candidate["cy"] = box[1] + box[3] / 2.0
        kept.append(candidate)
    return kept
