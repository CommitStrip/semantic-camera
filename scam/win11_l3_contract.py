"""win11_l3_contract.py —— L3 多帧视觉理解精简合同。"""

import enum

__all__ = [
    "L3AdapterIsolated",
    "L3BranchKind",
    "L3BranchResult",
    "L3ModelUnavailable",
    "L3SourceRef",
    "L3Uncertainty",
    "L3VisionModel",
    "L3WindowIdentity",
]


class L3BranchKind(enum.Enum):
    PANORAMA = "panorama"
    RELATION_CROP = "relation_crop"
    CHANGE_REGION = "change_region"


class L3ModelUnavailable(Exception):
    """L3 模型不可用：依赖或本地权重缺失。"""

    def __init__(self, reason, details=None):
        super().__init__(reason)
        self.reason = reason
        self.details = details


class L3AdapterIsolated(Exception):
    """L3 adapter 已关闭或拒绝接单。"""

    def __init__(self, reason, details=None):
        super().__init__(reason)
        self.reason = reason
        self.details = details


class L3WindowIdentity:
    """窗口身份四元（含可选 material_id）。"""

    __slots__ = ("camera_id", "run_id", "config_version", "window_id",
                 "material_id")

    def __init__(self, camera_id, run_id, config_version, window_id,
                 material_id=None):
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self.window_id = window_id
        self.material_id = material_id


class L3Uncertainty:
    """逐分支不确定性标注。"""

    __slots__ = ("frame_missing", "frames_truncated", "pixels_downscaled",
                 "unenhanced")

    def __init__(self, frame_missing=False, frames_truncated=False,
                 pixels_downscaled=False, unenhanced=False):
        self.frame_missing = frame_missing
        self.frames_truncated = frames_truncated
        self.pixels_downscaled = pixels_downscaled
        self.unenhanced = unenhanced


class L3SourceRef:
    """来源帧引用。"""

    __slots__ = ("position", "frame_id", "present", "t_capture_ms",
                 "timestamp_kind")

    def __init__(self, position, frame_id, present, t_capture_ms,
                 timestamp_kind):
        self.position = position
        self.frame_id = frame_id
        self.present = present
        self.t_capture_ms = t_capture_ms
        self.timestamp_kind = timestamp_kind


class L3BranchResult:
    """逐分支结构化理解结果。"""

    __slots__ = ("branch", "status", "error_code", "observation", "inference",
                 "uncertainty", "sources", "window", "crop_id", "model_ref",
                 "region_only", "unstructured", "frame_gaps_ms", "model_unknown")

    def __init__(self, branch, status, error_code, observation, inference,
                 uncertainty, sources, window=None, crop_id=None,
                 model_ref=None, region_only=False, unstructured=False,
                 frame_gaps_ms=(), model_unknown=None):
        self.branch = branch
        self.status = status
        self.error_code = error_code
        self.observation = observation
        self.inference = inference
        self.uncertainty = uncertainty
        self.sources = sources
        self.window = window
        self.crop_id = crop_id
        self.model_ref = model_ref
        self.region_only = region_only
        self.unstructured = unstructured
        self.frame_gaps_ms = tuple(frame_gaps_ms)
        self.model_unknown = model_unknown


class L3VisionModel:
    """L3 多帧视觉模型协议。"""

    model_ref = "unspecified"

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        raise NotImplementedError("L3VisionModel 是协议；请注入具体实现")
