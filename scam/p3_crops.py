"""p3_crops.py —— L2 关系候选 → 拆图并登记证据（设计 P3）。

纯几何：不调用模型、不依赖 L2 权重。因此**可以真实验证**。

纪律：
- 只有候选双方框都合法才请求裁图；非法项记录原因后跳过；
- 预算由 L2Budget 控制（总数、面积比、像素、字节四判据）；
- 裁图登记为 EventStore 证据（kind="crop"），与帧证据同等可查。
"""

from __future__ import annotations


def build_requests(candidates, boxes_by_ref, *, fallback_labels=None):
    """关系候选 → CropRequest 列表 + 被跳过项（含原因）。

    boxes_by_ref：{object_ref 或标签: 归一化框 [x,y,w,h]}。

    L2 的三元组可能用**类别名**（如 person）而不是 object_ref 作标识，
    这时同一个 label 会命中多个框。因此匹配顺序是：
    1) 精确匹配 object_ref；
    2) 若唯一命中一个标签，用它；
    3) 若命中多个同类框，记录原因跳过（**不猜是哪一张**）。
    """
    from .win11_l2_crops import CropRequest, is_valid_box

    def _resolve(ref):
        box = boxes_by_ref.get(ref)
        if box is not None:
            return box, None
        matches = [value for key, value in boxes_by_ref.items()
                   if isinstance(key, str) and key.split("#")[0] == str(ref)]
        if len(matches) == 1:
            return matches[0], None
        if len(matches) > 1:
            return None, "ambiguous_ref:" + str(ref)
        return None, "no_box_for_ref:" + str(ref)

    requests = []
    skipped = []
    for index, candidate in enumerate(candidates or ()):
        subject = getattr(candidate, "subject", None)
        obj = getattr(candidate, "obj", None)
        if not subject or not obj:
            skipped.append({"index": index, "reason": "candidate_ref_missing"})
            continue
        subject_box, subject_reason = _resolve(subject)
        if subject_reason is not None or not is_valid_box(subject_box):
            skipped.append({"index": index,
                            "reason": subject_reason
                            or ("subject_box_invalid:" + str(subject))})
            continue
        object_box, object_reason = _resolve(obj)
        if object_reason is not None or not is_valid_box(object_box):
            skipped.append({"index": index,
                            "reason": object_reason
                            or ("object_box_invalid:" + str(obj))})
            continue
        requests.append(CropRequest(candidate, subject_box, object_box))
    return requests, skipped


def _coerce_identity(identity):
    """接受 dict 或已是 FrameIdentity；dict 转成契约对象，字段缺失即报错。

    build_candidate_crops 需要的是**帧身份**（含 frame_id），不是窗口身份。
    """
    if identity is None:
        return None
    if hasattr(identity, "frame_id"):
        return identity
    if not isinstance(identity, dict):
        raise ValueError("identity 必须是 FrameIdentity 或 dict")
    from .win11_l2_contract import FrameIdentity
    # t_capture_ms 允许缺失：事件 t_start 可能为 None（真实数据里常见），
    # 此时回退到 0.0，而不是让整次拆图失败（已实测）。
    missing = [key for key in ("camera_id", "run_id", "config_version",
                               "frame_id", "timestamp_kind")
               if identity.get(key) in (None, "")]
    if missing:
        raise ValueError("identity 缺字段: " + ",".join(missing))
    try:
        capture_ms = float(identity.get("t_capture_ms") or 0.0)
    except (TypeError, ValueError):
        capture_ms = 0.0
    return FrameIdentity(identity["camera_id"], identity["run_id"],
                         identity["config_version"], identity["frame_id"],
                         identity.get("material_id"), capture_ms,
                         identity["timestamp_kind"])


def make_crops(frame_bgr, identity, requests, budget, *, max_records=None):
    """执行裁图；返回 (records, images, dropped, notes)。"""
    from .win11_l2_crops import build_candidate_crops

    identity = _coerce_identity(identity)
    height, width = frame_bgr.shape[:2]
    return build_candidate_crops(frame_bgr, width, height, identity, requests,
                                 budget, max_records=max_records)


#: 进程内缓存的超分模型（惰性加载；失败后不再重试，避免每张裁图都等一次）。
_SR_MODEL_CACHE = {"model": None, "tried": False, "reason": None}


def _default_sr_models_dir():
    """默认超分权重目录：仓库内 work/models/superres（本地资源）。"""
    import os
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(os.path.dirname(here), "work", "models", "superres")


def get_sr_model(models_dir=None, name="espcn_x2"):
    """取超分模型；不可用返回 None（原因记在缓存里，供审计）。"""
    cache = _SR_MODEL_CACHE
    if cache["tried"]:
        return cache["model"]
    cache["tried"] = True
    try:
        from .p4_sr_models import load_sr_model
        cache["model"] = load_sr_model(
            name, models_dir=models_dir or _default_sr_models_dir())
    except Exception as exc:  # noqa: BLE001
        cache["model"] = None
        cache["reason"] = type(exc).__name__ + ":" + str(exc)[:120]
    return cache["model"]


def _enhance_for_model(image):
    """给模型用的 2× 增强图；优先真实卷积超分（ESPCN），不可用时退回显示
    增强并如实标注。返回 (图像或 None, 说明)。"""
    enhanced, info = None, None
    try:
        from .p4_sr_models import SRUnavailable, upscale_sr
        sr_model = get_sr_model()
        if sr_model is not None:
            enhanced, info = upscale_sr(image, sr_model, factor=2)
    except SRUnavailable as exc:
        enhanced, info = None, {"method": "unavailable",
                                "reason": str(exc)[:120]}
    except Exception:  # noqa: BLE001
        enhanced, info = None, None
    if enhanced is None:
        from .p4_superres import upscale_sharpened
        enhanced, info = upscale_sharpened(image, factor=2.0, amount=1.0)
    return enhanced, info


def record_crop_evidence(store, camera_id, event_id, records, images,
                         *, observed_at, model_inputs=None):
    """把裁图登记进事件库（kind="crop"），返回已登记 id 列表与失败项。

    只落盘原始裁图（内容哈希去重）。超分/增强图不是证据——它是模型输入，
    不落盘：调用方传入 model_inputs 列表时，每张已登记的裁图都追加一项
    {"crop_id", "evidence_id", "image", "enhanced", "info", "recovers_detail"}，
    需要增强的给增强图、其余给原图，只在内存里供 L3 使用，用完即弃。
    不传 model_inputs 时只做门控判断、不做增强计算。
    """
    from .convergence_evidence import save_crop_image

    recorded = []
    failed = []
    for record, image in zip(records, images):
        # 超分门控：只判断是否需要增强，结论随原图证据记录，便于审计。
        try:
            from .p4_superres import evaluate
            decision = evaluate(image)
        except Exception as exc:  # noqa: BLE001
            decision = {"should_upscale": False,
                        "reason": "gate_error:" + type(exc).__name__}
        crop_id = getattr(record, "crop_id", None)
        try:
            # 第 76 轮：把**送进模型的那张图的像素散列**随证据一起落库。
            # 为什么必须：请求清单里的 sha256 是像素散列，evidence 表里的
            # sha256 是**落盘 JPEG 文件字节**散列，JPEG 有损——两者事后无法
            # 互相推导（实测重新编码也不等）。没有这个字段，「请求哈希与证据
            # 哈希不一致」就永远只能解释、不能核对。
            try:
                import hashlib as _hl
                import numpy as _np
                _pixel_sha = _hl.sha256(
                    _np.asarray(image).tobytes()).hexdigest()
                _pixel_shape = [int(v) for v in _np.asarray(image).shape]
            except Exception:  # noqa: BLE001
                _pixel_sha = None
                _pixel_shape = None
            evidence_id, error = save_crop_image(
                store.path, camera_id, event_id, image,
                crop_id=crop_id,
                payload={"participants": getattr(record, "participants", ()),
                         "reason_candidates": getattr(
                             record, "reason_candidates", ()),
                         "upscale_decision": decision,
                         "pixel_sha256": _pixel_sha,
                         "pixel_sha256_basis": "pre_encode_array_bgr8",
                         "pixel_shape": _pixel_shape},
                observed_at=observed_at, store=store)
        except Exception as exc:  # noqa: BLE001
            evidence_id, error = None, type(exc).__name__
        if error is not None or evidence_id is None:
            failed.append({"crop_id": crop_id, "error": str(error)})
            continue
        recorded.append(evidence_id)
        if model_inputs is None:
            continue
        enhanced, info = None, None
        if decision.get("should_upscale"):
            try:
                enhanced, info = _enhance_for_model(image)
            except Exception as exc:  # noqa: BLE001
                enhanced, info = None, {"method": "error",
                                        "reason": type(exc).__name__}
        # 第 53 轮：把**区域**一并带出去。裁图进请求清单时要能说清
        # 它是从父帧哪块区域裁的；没有区域就如实 None，不编造。
        transform = getattr(record, "transform", None)
        model_inputs.append({"crop_id": crop_id,
                             "evidence_id": evidence_id,
                             "image": enhanced if enhanced is not None
                             else image,
                             "enhanced": enhanced is not None,
                             "info": info,
                             "region_px": (list(getattr(transform, "bbox_px", ()) or ())
                                           or None),
                             "region_norm": (list(getattr(transform, "bbox_norm", ()) or ())
                                             or None),
                             "recovers_detail": False})
    return recorded, failed
