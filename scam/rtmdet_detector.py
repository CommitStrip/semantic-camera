"""rtmdet_detector.py —— RTMDet ONNX 检测器（Apache-2.0，项目默认检测器）。

为什么是它：在真实室内/夜间画面的人工真值对照里（1259 帧，前 400 帧有人、
437 帧后为空场景），RTMDet-n-person 在 0.30 阈值下 96–105 fps、有人帧漏检
11%、空场景误报 2.9%；同场景的旧 NanoDet 大量误检且检出不稳定。
精度相当的前提下，它是唯一能在 CPU 上跑到百帧级的方案。

**已知局限（必须写进使用说明）**：人紧贴画面边缘、身体被裁掉一半时容易漏检；
躺倒/跪伏的人也有漏检。安防最关心倒地，所以本检测器只能算"可用"，
不得据此宣称具备跌倒检测能力。

接口契约：detect(frame_bgr) → [{cls, conf, bbox:[x,y,w,h], cx, cy}]（全部归一化）。
"""

from __future__ import annotations


from .detector_base import (DEFAULT_SURVEILLANCE_CLASSES, NMS_IOU,
                            create_ort_session, label_indices_for, label_name,
                            nms, session_options)

#: 默认置信度阈值。实测取舍（同一段真实画面，人工真值对照）：
#: 0.20 → 漏检 0% 但空场景误报 99%；0.25 → 漏检 1% 误报 31%；
#: 0.30 → 漏检 11% 误报 2.9%；0.40 → 漏检 20% 误报 0%。
#: 取 0.30：误报会让用户关掉告警，比偶发漏检更伤可用性；0.25 的 31% 误报
#: 等于空场景里每三帧就报一次，不可接受。
DEFAULT_CONF = 0.30


class RTMDet:
    """RTMDet ONNX 适配器；懒加载会话，输出与检测链其余部分同契约。"""

    def __init__(self, model_path, classes=None, conf=DEFAULT_CONF,
                 input_size=None, providers=None):
        self.classes = list(classes or DEFAULT_SURVEILLANCE_CLASSES)
        self.conf = float(conf)
        self._model_path = model_path
        self._allow_cpu_fallback = providers is None
        self.sess = create_ort_session(
            model_path, providers=providers, options=session_options()
        )
        self.input_name = self.sess.get_inputs()[0].name
        shape = self.sess.get_inputs()[0].shape
        declared = (shape[2] if len(shape) >= 3
                    and isinstance(shape[2], int) else None)
        self.input_size = int(input_size or declared or 640)
        # 模型输出的标签索引：person 模型只有 0；COCO 模型按名称映射。
        self.keep_indices = label_indices_for(self.classes)

    # -- 预处理 ---------------------------------------------------------
    def _letterbox(self, frame):
        from .onnx_prep import letterbox_bgr, to_blob

        canvas, scale, left, top = letterbox_bgr(frame, self.input_size)
        blob = to_blob(canvas, rgb=True, normalize="imagenet")
        return blob, scale, left, top

    # -- 推理 -----------------------------------------------------------
    def detect(self, frame_bgr):
        """返回归一化检测框；坐标契约与检测链其余部分一致（0..1）。"""
        from .onnx_prep import clip_normalise, unletterbox

        if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
            return []
        blob, scale, left, top = self._letterbox(frame_bgr)
        try:
            outputs = self.sess.run(None, {self.input_name: blob})
        except Exception as exc:  # noqa: BLE001
            if not self._allow_cpu_fallback:
                raise
            active = getattr(self.sess, "get_providers", lambda: [])()
            if active == ["CPUExecutionProvider"]:
                raise
            import logging
            logging.getLogger(__name__).warning(
                "ORT 硬件推理失败（%s），自动回退 CPUExecutionProvider",
                type(exc).__name__,
            )
            self._allow_cpu_fallback = False
            self.sess = create_ort_session(
                self._model_path,
                providers=["CPUExecutionProvider"],
                options=session_options(),
            )
            outputs = self.sess.run(None, {self.input_name: blob})
        dets = outputs[0][0]
        labels = outputs[1][0] if len(outputs) > 1 else None
        height, width = frame_bgr.shape[:2]
        keep = set(self.keep_indices)
        results = []
        for index in range(int(dets.shape[0])):
            row = dets[index]
            score = float(row[4])
            if score < self.conf:
                continue
            if labels is not None:
                try:
                    label = int(labels[index])
                except (TypeError, ValueError, IndexError):
                    continue
                if label not in keep:
                    continue
            else:
                # 模型没有类别通道：只有在**单类**配置下才能确定类别。
                # 多类配置到这里说明加载期校验没拦住——宁可报错，也不要把
                # 车辆当成第一个类别（默认是 person）写进事件。
                if len(self.keep_indices) != 1:
                    raise ValueError(
                        "模型无类别通道，但配置了 %d 个类别；无法确定类别，"
                        "拒绝默认成第一个类别" % (len(self.keep_indices),))
                label = self.keep_indices[0]
            box = unletterbox((row[0], row[1], row[2], row[3]),
                              scale, left, top)
            normalised = clip_normalise(box, width, height)
            if normalised is None:
                continue
            results.append({"cls": label_name(label),
                            "conf": round(score, 4),
                            "bbox": normalised})
        return nms(results, NMS_IOU)
