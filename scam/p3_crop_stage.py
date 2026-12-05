"""p3_crop_stage.py —— 拆图接入增强流水线（设计 P3）。

把「L2 关系候选 + 观察里的对象框」变成裁图证据：
- 框来自真实 object 观察的 payload.bbox（归一化）；
- 无候选或无框 → 不拆图，不伪造；
- 裁图登记为 EventStore 证据（kind="crop"）。
"""

from __future__ import annotations

import json


def boxes_from_observations(observations):
    """object 观察 → {key: 归一化 bbox}；非法项跳过。

    同时登记两套键：
    - `object_ref`（`ucf:run:...:1`）——拆图精确匹配用；
    - `类别名` 与 `类别名#序号`——L2 三元组用 box_labels 作标识时
      仍能命中（否则同类多框全部落空，已实测）。
    """
    boxes = {}
    label_seen = {}
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        object_ref = observation.get("object_ref")
        if not object_ref:
            continue
        raw = observation.get("payload")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        if not isinstance(raw, dict):
            continue
        bbox = raw.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        try:
            values = [float(v) for v in bbox]
        except (TypeError, ValueError):
            continue
        boxes[str(object_ref)] = values
        raw_payload = observation.get("payload")
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload)
            except ValueError:
                raw_payload = None
        label = None
        if isinstance(raw_payload, dict):
            label = raw_payload.get("cls")
        if isinstance(label, str) and label:
            count = label_seen.get(label, 0)
            label_seen[label] = count + 1
            boxes.setdefault(label, values)
            boxes["%s#%d" % (label, count)] = values
    return boxes


def crop_stage(*, store, event_id, camera_id, frame_bgr, identity,
               candidates, observations, budget, max_records=2,
               model_inputs=None):
    """执行拆图并登记证据；返回摘要（绝不抛异常给调用方）。

    model_inputs：可选列表，需要增强的裁图把增强图（只给模型，不落盘）
    追加进去，见 record_crop_evidence。
    """
    from .p3_crops import build_requests, make_crops, record_crop_evidence

    summary = {"requests": 0, "skipped": [], "recorded": [], "failed": [],
               "error": None}
    if frame_bgr is None or not candidates:
        return summary
    boxes = boxes_from_observations(observations)
    if not boxes:
        summary["error"] = "no_object_boxes"
        return summary
    try:
        import traceback as _tb_diag
        try:
            requests, skipped = build_requests(candidates, boxes)
        except Exception:
            summary["error"] = "build_requests_failed"
            summary["error_detail"] = _tb_diag.format_exc()[-400:]
            return summary
        summary["requests"] = len(requests)
        summary["skipped"] = skipped
        if not requests:
            return summary
        try:
            records, images, dropped, notes = make_crops(
                frame_bgr, identity, requests, budget,
                max_records=max_records)
        except Exception:
            summary["error"] = "make_crops_failed"
            summary["error_detail"] = _tb_diag.format_exc()[-400:]
            return summary
        # 契约要求返回可迭代的 records/images；None 会让后续 zip 抛
        # TypeError（已实测），这里显式归一化并如实记录。
        if records is None or images is None:
            summary["error"] = "crop_result_none"
            summary["error_detail"] = ("records=%r images=%r"
                                       % (type(records).__name__,
                                          type(images).__name__))
            return summary
        records = tuple(records)
        images = tuple(images)
        summary["dropped"] = dropped
        summary["notes"] = len(notes or ())
        # t_capture_ms 可能为 None（事件 t_start 缺失）：
        # 直接除法会抛 TypeError，把正常拆图变成失败（已实测）。
        try:
            capture_ms = (identity.get("t_capture_ms")
                          if isinstance(identity, dict) else None)
            observed_at = (float(capture_ms) / 1000.0
                           if capture_ms is not None else 0.0)
        except (TypeError, ValueError):
            observed_at = 0.0
        try:
            recorded, failed = record_crop_evidence(
                store, camera_id, event_id, records, images,
                observed_at=observed_at, model_inputs=model_inputs)
        except Exception:
            summary["error"] = "record_failed"
            summary["error_detail"] = _tb_diag.format_exc()[-400:]
            return summary
        summary["recorded"] = recorded
        summary["failed"] = failed
        if model_inputs is not None:
            summary["model_inputs"] = len(model_inputs)
    except Exception as exc:  # noqa: BLE001
        # 只记类名会让 TypeError 这类错误无从定位（已实测）。
        import traceback as _tb
        summary["error"] = type(exc).__name__
        summary["error_detail"] = (str(exc)[:200] or "") + " | " + (
            _tb.format_exc().strip().splitlines()[-1][:200]
            if _tb.format_exc() else "")
    return summary
