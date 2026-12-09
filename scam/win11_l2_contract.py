"""win11_l2_contract.py —— L2 关系层精简数据形状与预算合同。"""

import enum

__all__ = [
    "IDENTITY_FIELDS",
    "AdapterIsolated",
    "CropRecord",
    "CropTransform",
    "FrameIdentity",
    "L2Budget",
    "L2RelationModel",
    "ModelUnavailable",
    "RelationCandidate",
    "Uncertainty",
    "identity_matches",
]

IDENTITY_FIELDS = ("camera_id", "run_id", "config_version", "frame_id",
                   "material_id")
_UNSET = object()


class ModelUnavailable(Exception):
    """关系模型不可用：依赖/权重缺失等结构性原因。"""

    def __init__(self, reason, details=None, *, code="model_unavailable", missing=()):
        super().__init__(reason)
        self.reason = reason
        self.details = details
        self.code = code
        self.missing = list(missing)


class AdapterIsolated(Exception):
    """adapter 已关闭或拒绝接收新任务。"""

    def __init__(self, reason, details=None, *, code="backend_isolated"):
        super().__init__(reason)
        self.reason = reason
        self.details = details
        self.code = code


class FrameIdentity:
    """材料包帧身份：四元 + material_id + 观察钟时间。"""

    __slots__ = ("camera_id", "run_id", "config_version", "frame_id",
                 "material_id", "t_capture_ms", "timestamp_kind")

    def __init__(self, camera_id, run_id, config_version, frame_id,
                 material_id, t_capture_ms, timestamp_kind):
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self.frame_id = frame_id
        self.material_id = material_id
        self.t_capture_ms = t_capture_ms
        self.timestamp_kind = timestamp_kind


class L2Budget:
    """L2 裁图与候选预算档位（含 max_crops / max_crop_pixels 兼容别名）。"""

    __slots__ = ("max_candidates", "max_crops_total", "max_crop_area_ratio",
                 "max_crop_pixels_fixed", "max_crop_bytes", "relation_floor",
                 "low_conf_floor", "whole_frame_fallback",
                 "change_region_fallback")

    def __init__(self, max_candidates=8, max_crops_total=_UNSET,
                 max_crop_area_ratio=0.5, max_crop_pixels_fixed=_UNSET,
                 max_crop_bytes=256 * 1024, relation_floor=0.20,
                 low_conf_floor=0.10, whole_frame_fallback=True,
                 change_region_fallback=True, max_crops=None,
                 max_crop_pixels=None):
        self.max_candidates = max_candidates
        if max_crops_total is _UNSET:
            max_crops_total = 4 if max_crops is None else int(max_crops)
        self.max_crops_total = max_crops_total
        self.max_crop_area_ratio = max_crop_area_ratio
        if max_crop_pixels_fixed is _UNSET:
            max_crop_pixels_fixed = (640 * 640 if max_crop_pixels is None
                                     else int(max_crop_pixels))
        self.max_crop_pixels_fixed = max_crop_pixels_fixed
        self.max_crop_bytes = max_crop_bytes
        self.relation_floor = relation_floor
        self.low_conf_floor = low_conf_floor
        self.whole_frame_fallback = whole_frame_fallback
        self.change_region_fallback = change_region_fallback

    @property
    def max_crops(self):
        return self.max_crops_total

    @property
    def max_crop_pixels(self):
        return self.max_crop_pixels_fixed


class Uncertainty:
    """候选不确定性标注集。"""

    __slots__ = ("frame_missing_prev", "frame_missing_next",
                 "identity_uncertain", "drift", "pair_overlap_high",
                 "low_confidence")

    def __init__(self, frame_missing_prev=False, frame_missing_next=False,
                 identity_uncertain=False, drift=False, pair_overlap_high=False,
                 low_confidence=False):
        self.frame_missing_prev = frame_missing_prev
        self.frame_missing_next = frame_missing_next
        self.identity_uncertain = identity_uncertain
        self.drift = drift
        self.pair_overlap_high = pair_overlap_high
        self.low_confidence = low_confidence


class RelationCandidate:
    """关系候选三元组。"""

    __slots__ = ("subject", "obj", "relation", "graph", "score_raw",
                 "vocabulary_id", "uncertainty")

    def __init__(self, subject, obj, relation, graph, score_raw,
                 vocabulary_id, uncertainty):
        self.subject = subject
        self.obj = obj
        self.relation = relation
        self.graph = graph
        self.score_raw = score_raw
        self.vocabulary_id = vocabulary_id
        self.uncertainty = uncertainty


class CropTransform:
    """裁图坐标变换记录：归一化与像素坐标对应关系。"""

    __slots__ = ("union_norm", "margin_ratio", "bbox_norm", "bbox_px",
                 "clamped", "whole_frame_fallback", "context_capped")

    def __init__(self, union_norm, margin_ratio, bbox_norm, bbox_px, clamped,
                 whole_frame_fallback, context_capped):
        self.union_norm = union_norm
        self.margin_ratio = margin_ratio
        self.bbox_norm = bbox_norm
        self.bbox_px = bbox_px
        self.clamped = clamped
        self.whole_frame_fallback = whole_frame_fallback
        self.context_capped = context_capped


class CropRecord:
    """裁图元数据记录。"""

    __slots__ = ("crop_id", "identity", "transform", "participants",
                 "reason_candidates", "merged_count", "omitted",
                 "same_region_as")

    def __init__(self, crop_id, identity, transform, participants,
                 reason_candidates, merged_count, omitted, same_region_as):
        self.crop_id = crop_id
        self.identity = identity
        self.transform = transform
        self.participants = participants
        self.reason_candidates = reason_candidates
        self.merged_count = merged_count
        self.omitted = omitted
        self.same_region_as = same_region_as


def identity_matches(a, b):
    """五字段全等校验（四元 + material_id）。"""
    return all(getattr(a, field) == getattr(b, field)
               for field in IDENTITY_FIELDS)


class L2RelationModel:
    """关系模型协议：infer(frame_bgr, boxes_px, labels, vocabulary) -> list[dict]。"""

    model_ref = "unspecified"

    def infer(self, frame_bgr, boxes_px, labels, vocabulary):
        raise NotImplementedError("L2RelationModel 是协议；请注入具体实现")
