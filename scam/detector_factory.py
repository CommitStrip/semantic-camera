"""detector_factory.py —— 按模型文件自动选择检测适配器。

为什么要自动识别：用户可能拿到 RTMDet 或 YOLO 任一格式的 ONNX 模型，
要求他们先查文档、再手填 engine 字段是多余的门槛——填错就静默跑不动。
这里直接读模型结构判断，指哪个都能用。

识别依据（实测两种模型的 I/O 差异）：
- RTMDet（MMDeploy 导出）：双输出，第一个是 [1, N, 5]（框 + 分数），
  第二个是整型标签；
- YOLO：单输出 [1, 4+类数, anchors]，第二维固定 84（4 坐标 + 80 类）。

**NanoDet 已不再支持**：它在真实室内画面里大量误检、检出不稳定，
已从产品中移除。旧权重会被识别为「无法识别」并明确报错，
不会静默退化成零检测。
"""

from __future__ import annotations

from .detector_base import DEFAULT_SURVEILLANCE_CLASSES
from .rtmdet_detector import DEFAULT_CONF as RTMDET_DEFAULT_CONF


def _is_yolo_output(shape):
    """输出形状是否像 YOLO 检测头（[1, 84, anchors]）。"""
    if not shape or len(shape) < 3:
        return False
    channels = shape[1]
    return isinstance(channels, int) and channels == 84


def _is_rtmdet_output(outputs):
    """是否 MMDeploy 风格 RTMDet：双输出（框+分数、整型标签）。"""
    if not outputs or len(outputs) < 2:
        return False
    first, second = outputs[0], outputs[1]
    if not first.shape or len(first.shape) != 3:
        return False
    if isinstance(first.shape[2], int) and first.shape[2] not in (5, 6, 7):
        return False
    return "int" in str(getattr(second, "type", "")).lower()


def detect_model_kind(model_path):
    """返回 'rtmdet' / 'yolo' / None（无法判断）。"""
    try:
        import onnxruntime as ort

        # 探测类型也要带会话选项：这里会真的加载一遍图，
        # 不带选项就会为数百个权重各打一条警告，而这次加载只为了读一眼形状。
        from .detect import session_options

        session = ort.InferenceSession(
            str(model_path), sess_options=session_options(),
            providers=["CPUExecutionProvider"])
    except Exception:  # noqa: BLE001
        return None
    try:
        outputs = session.get_outputs()
        if not outputs:
            return None
        if _is_rtmdet_output(list(outputs)):
            return "rtmdet"
        if _is_yolo_output(list(outputs[0].shape)):
            return "yolo"
        return None
    finally:
        del session


def load_detector(model_path, *, conf=None, classes=None, input_size=None):
    """按模型格式返回适配器；识别失败抛 ValueError（不静默降级）。"""
    kind = detect_model_kind(model_path)
    if kind == "rtmdet":
        from .detector_weights import (assert_label_channel_consistent,
                                       resolve_weight_profile)
        from .rtmdet_detector import RTMDet

        # 权重能力声明：先按档案确认"这个权重认识哪些类别"，再决定类别列表。
        # 未知权重直接拒绝（不猜）；单类权重配多类必须报错，绝不默认成 person。
        profile = resolve_weight_profile(model_path)
        resolved = list(classes) if classes else list(profile["classes"])
        assert_label_channel_consistent(
            has_label_output=profile["has_label_output"], classes=resolved)
        # 第 46 轮补：类别必须在该权重**支持集**内。
        # 此前只有"无标签通道+多类"这一道拦截；把 person 权重的
        # has_label_output 按真实结构更正为 True 之后，那道拦截不再生效，
        # 于是「person 权重 + 配置 car」会被放行，运行时按 labels 通
        # 道解释、永不产出 car —— 静默错配。这里显式拒绝，
        # 并提示该权重实际认识的类别，由用户决定，不替用户换权重。
        supported = {str(n).strip().lower()
                     for n in (profile.get("classes") or ())}
        unknown = [c for c in resolved
                   if str(c).strip().lower() not in supported]
        if unknown:
            raise ValueError(
                "权重 %s 只认识这些类别：%s；配置里出现了不支持的：%s"
                % (profile.get("name"),
                   "/".join(sorted(supported)),
                   "/".join(str(c) for c in unknown)))
        return RTMDet(
            model_path, resolved,
            conf=RTMDET_DEFAULT_CONF if conf is None else conf,
            input_size=input_size)
    if kind == "yolo":
        from .yolo_detector import YoloOnnxDetector

        # 320 在实机画面上 115fps 且精度与 640 一致（人工核对），
        # 720p 以下源用 320 足够；高分辨率源仍可显式调大。
        size = int(input_size or 320)
        return YoloOnnxDetector(
            model_path, conf=0.40 if conf is None else conf, size=size)
    raise ValueError(
        "无法识别检测模型格式：%s\n"
        "当前支持 RTMDet（双输出 + 整型标签）与 YOLO（输出第二维 84）。\n"
        "如果你用的是 NanoDet，它已从产品中移除（真实画面误检严重、"
        "检出不稳定）；请改用 RTMDet 模型，或自备 YOLO 权重。"
        % (model_path,))


#: 装配失败时的固定 issue code 词表。
#: 词表固定，不把异常正文回显到工作台（异常里可能带用户目录路径）。
DETECTOR_ISSUE_CODES = (
    "detector_missing",         # 配置了模型路径但文件不存在
    "detector_unknown_weight",  # 文件在，但没有类别能力声明（未建档权重）
    "detector_class_mismatch",  # 类别与该权重支持集不兼容
    "detector_load_failed",     # 其它加载失败（格式无法识别/依赖缺失等）
)


class DetectorPlan:
    """一次检测器装配的结果：成功或失败都带原因，绝不静默。"""

    __slots__ = ("detector", "capability", "issue", "detail", "model_path")

    def __init__(self, detector=None, capability="monitor_only",
                 issue=None, detail=None, model_path=None):
        self.detector = detector
        self.capability = capability
        self.issue = issue
        self.detail = detail
        self.model_path = model_path

    @property
    def ok(self):
        return self.capability == "alerting" and self.detector is not None

    def as_dict(self):
        return {"ok": self.ok, "capability": self.capability,
                "issue": self.issue, "detail": self.detail}


def _short_path(path):
    """只保留文件名：日志里不出现用户目录结构。"""
    import os as _os
    return _os.path.basename(str(path or "")) or "(空路径)"


def _onnx_session_loadable(model_path):
    """该文件能否作为 ONNX 图加载（**仅判完整性**，不判适配器是否支持）。

    为什么不用 detect_model_kind：它还要求输出形状符合我们两个适配器
    的约定，未建档的合法权重（其它导出格式）会被它判成"不认识"，
    与本轮要区分的"文件损坏"混为一谈。
    """
    try:
        import onnxruntime as ort
        from .detect import session_options
        session = ort.InferenceSession(
            str(model_path), sess_options=session_options(),
            providers=["CPUExecutionProvider"])
    except Exception:  # noqa: BLE001
        return False
    try:
        return bool(session.get_outputs())
    finally:
        del session


def plan_detector(model_path, *, conf=None, classes=None, input_size=None):
    """装配检测器并始终返回 DetectorPlan（成功或带原因的失败）。

    与 load_detector 的分工：
      - load_detector：严格抛异常，供必须成功否则就报错的场景使用；
      - plan_detector：把同一套判定收敛成结果对象，供值守入口上报状态。

    两者共用同一套校验，不会出现向导一套、运行另一套。
    """
    import os as _os

    if not model_path:
        return DetectorPlan(capability="monitor_only", model_path=model_path)

    from .win11_launcher import resolve_detector_model_path
    configured_model = model_path
    model_path = resolve_detector_model_path(configured_model)
    if not model_path or not _os.path.isfile(model_path):
        return DetectorPlan(
            capability="detector_unavailable", issue="detector_missing",
            detail=("随包模型缺失：请重新安装完整应用后重启值守"
                    if model_path is None else
                    "模型文件不存在：%s（放置后重启值守）" % _short_path(model_path)),
            model_path=model_path or configured_model)

    # 未建档权重：先确认它**是不是一个可识别的检测模型**。
    #
    # 为什么不能直接判 unknown：文件损坏时也没有能力声明，但那是
    # "加载失败"而不是"我们不认识这个权重"——两者给用户的动作不同
    # （换权重 vs 重新导出/复制模型）。这里用 detect_model_kind 区分：
    # 能识别出 rtmdet/yolo → 合法但未建档；识别不出 → 实际加载失败。
    from .detector_weights import resolve_weight_profile
    try:
        resolve_weight_profile(model_path)
        known = True
    except ValueError:
        known = False
    if not known:
        # 判据用"onnx 能否建会话"，而不是"适配器能否识别格式"：
        # 后者对未建档权重会返回 None（例如输出 112 通道的 YOLO 变体），
        # 那是适配器不认识，不是文件坏了。
        try:
            _loadable = _onnx_session_loadable(model_path)
        except Exception:  # noqa: BLE001
            _loadable = False
        if _loadable:
            return DetectorPlan(
                capability="detector_unavailable",
                issue="detector_unknown_weight",
                detail=("未建档的检测权重：%s（无法确定它能检测哪些类别，"
                        "已拒绝加载，未回退其他权重）" % _short_path(model_path)),
                model_path=model_path)
        return DetectorPlan(
            capability="detector_unavailable",
            issue="detector_load_failed",
            detail=("模型文件无法识别：%s（文件可能损坏或不是 ONNX 检测模型）"
                    % _short_path(model_path)),
            model_path=model_path)

    try:
        detector = load_detector(model_path, conf=conf, classes=classes,
                                 input_size=input_size)
    except ValueError as exc:
        message = str(exc)
        # 区分类别不兼容与其它失败：前者是配置错，用户能自己改。
        if "只认识这些类别" in message or "不支持类别" in message:
            return DetectorPlan(
                capability="detector_unavailable",
                issue="detector_class_mismatch", detail=message,
                model_path=model_path)
        return DetectorPlan(
            capability="detector_unavailable",
            issue="detector_load_failed",
            detail="模型加载失败：%s（%s）" % (_short_path(model_path),
                                              message[:160]),
            model_path=model_path)
    except Exception as exc:  # noqa: BLE001
        return DetectorPlan(
            capability="detector_unavailable",
            issue="detector_load_failed",
            detail="模型加载失败：%s（%s: %s）"
                   % (_short_path(model_path), type(exc).__name__,
                      str(exc)[:120]),
            model_path=model_path)

    return DetectorPlan(detector=detector, capability="alerting",
                        model_path=model_path)


def default_hybrid_detector_path():
    """按优先序解析本机默认轻量化人体检测权重；找不到返回 None。"""
    import os
    from pathlib import Path
    from . import model_registry
    from .win11_launcher import bundled_model_path

    candidates = []
    bundled = bundled_model_path()
    if bundled:
        candidates.append(Path(bundled))
    try:
        candidates.append(
            model_registry.install_dir("rtmdet-n-person") / "rtmdet-n-person.onnx"
        )
    except Exception:  # noqa: BLE001
        pass
    pkg_models = Path(__file__).resolve().parent.parent / "models"
    candidates.append(pkg_models / "rtmdet-n-person.onnx")
    candidates.append(pkg_models / "person-detector.onnx")
    for candidate in candidates:
        try:
            if candidate and os.path.isfile(str(candidate)):
                return str(candidate)
        except OSError:
            continue
    return None


def default_hybrid_detector_config():
    """返回默认混合模式检测器配置（找不到可用权重时诚实退回 none）。"""
    import sys
    from .model_registry import BUNDLED_DETECTOR_REF
    from .win11_launcher import bundled_model_path

    bundled = bundled_model_path() if getattr(sys, "frozen", False) else None
    path = BUNDLED_DETECTOR_REF if bundled else default_hybrid_detector_path()
    if not path:
        return {"engine": "none"}
    return {
        "engine": "onnx",
        "model": path,
        "classes": ["person"],
        "conf": float(RTMDET_DEFAULT_CONF),
    }