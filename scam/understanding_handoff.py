"""understanding_handoff.py —— L1 选材、目标框匹配与源帧交接辅助。"""

from __future__ import annotations

import json

from .l1_material import (FRAME_TIME_TOL_S, FrameFact, KeyframeSelector,
                          frame_key_label_v2, frame_key_v2, frames_to_facts,
                          group_observations_by_frame, match_source_frame)

#: 本地 InternVL 协议事实：Resize(448,448)=1 patch=256 token/图
_LOCAL_IMAGE_TOKENS = 256


def _estimate_call_cost(prompt, frames, model_ref, *, crops=0,
                        saved_frames=0, compacted=False):
    """单次模型调用的输入规模（估算，不是计量值）。"""
    images = len(frames or ())
    text = str(prompt or "")
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    text_tokens = cjk + (len(text) - cjk + 3) // 4
    local = ("internvl" in str(model_ref or "").lower()
             and not str(model_ref).startswith("cloud"))
    cost = {
        "images": images,
        "crops": int(crops or 0),
        "text_tokens_est": int(text_tokens),
        "image_tokens_est": (_LOCAL_IMAGE_TOKENS * images) if local else None,
        "token_basis": ("internvl-448:256-per-image+cjk-char-heuristic"
                        if local
                        else "text-char-heuristic,image-tokens-unknown"),
    }
    if compacted:
        cost["compacted"] = True
        cost["saved_frames"] = int(saved_frames or 0)
        cost["change_crops"] = int(crops or 0)
    return cost


def _iou_xyxy(a, b):
    """两个像素框的交并比（xyxy）。"""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _match_status_of(match, boxes, observations):
    """把统一匹配结果映射成落库状态词表。"""
    match = match or {}
    if match.get("rule") == "carry_forward_stale" or match.get("carried_forward"):
        return "carried_forward" if boxes else "unknown"
    status = match.get("status")
    if status == "matched":
        return "confirmed" if boxes else "unknown"
    if status == "unmatched":
        return "unmatched"
    return "unknown"


def _row_values(row):
    """sqlite3.Row / dict 统一取值（Row 没有 .get）。"""
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    try:
        return {key: row[key] for key in row.keys()}
    except Exception:  # noqa: BLE001
        return {}


def _render_gaps_for_prompt(ledger):
    """把 L1 账目里的覆盖缺口渲染成给 L3 的明确约束；无缺口返回空串。"""
    if ledger is None:
        return ""
    try:
        gaps = (list(ledger.get("gaps") or ()) if isinstance(ledger, dict)
                else list(getattr(ledger, "gaps", None) or ()))
    except (TypeError, AttributeError):
        return ""
    if not gaps:
        return ""
    kinds = []
    for gap in gaps:
        kind = (gap.get("kind") if isinstance(gap, dict)
                else getattr(gap, "kind", None))
        if kind and kind not in kinds:
            kinds.append(str(kind))
    if not kinds:
        return ""
    detail = "、".join(kinds)
    return ("\n【覆盖缺口，必须遵守】本次材料存在缺口（%s）："
            "这几帧之间可能有未被采集的画面。凡涉及连续性、去向、数量变化的结论，"
            "一律标注为不确定，写明\"因存在覆盖缺口无法确认\"；"
            "不要对\"谁拿走了什么\"这类归因给出确定结论。" % (detail,))


def _scoped_observations(observations, camera_id, run_id, *, kind=None):
    """过滤同相机、同运行批次的观察。"""
    scoped = []
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        if kind is not None and observation.get("kind") != kind:
            continue
        if camera_id is not None and observation.get("camera_id") not in (
                None, camera_id):
            continue
        if run_id is not None and observation.get("run_id") not in (
                None, run_id):
            continue
        scoped.append(observation)
    return scoped


def _boxes_from_newest_frame(observations, frame, event, *, only_at=None):
    """按整帧采样时刻取出同 (camera_id, run_id) 内的全部目标框。"""
    event_values = _row_values(event)
    scoped = _scoped_observations(
        observations, event_values.get("camera_id"), event_values.get("run_id"))
    groups = group_observations_by_frame(scoped)
    if not groups:
        return [], [], []
    if only_at is not None:
        matched = [(k, g) for k, g in groups
                   if abs(k[2] - float(only_at)) <= FRAME_TIME_TOL_S]
        if not matched:
            return [], [], []
        key, group = matched[-1]
    else:
        key, group = groups[-1]
    return _boxes_from_observations(group, frame, observed_at=key[2])


def _attach_boxes_to_records(item, boxes, labels, confidences,
                             source, latest_frame, match_status=None,
                             match_info=None, box_kind=None):
    """把本轮匹配取到的像素框与元信息写回对应的 FrameFact 记录。"""
    if not isinstance(item, dict):
        return
    records = item.get("frame_facts") or ()
    if not records:
        return
    target = None
    _target_ms = (match_info.get("target_ms")
                  if isinstance(match_info, dict) else None)
    if _target_ms is not None:
        for _record in reversed(list(records)):
            _at = getattr(_record, "observed_at", None)
            if _at is None:
                continue
            try:
                if int(round(float(_at) * 1000.0)) == int(_target_ms):
                    target = _record
                    break
            except (TypeError, ValueError):
                continue
        if target is None:
            if (isinstance(match_info, dict)
                    and match_info.get("rule") == "carry_forward_stale"):
                target = records[-1]
                if target is None:
                    return
            else:
                return
    else:
        target = records[-1]
    if getattr(target, "observed_at", None) is None:
        return
    try:
        new_boxes = tuple(boxes or ())
        new_labels = tuple(labels or ())
        new_confs = tuple(confidences or ())
        _existing = tuple(getattr(target, "boxes_px", ()) or ())
        if (not new_boxes and _existing
                and getattr(target, "box_source", None) == "boxed_tail_pixels"):
            return
        _prev_source = getattr(target, "box_source", None)
        _chosen_source = box_kind or source
        if _prev_source and _prev_source != _chosen_source:
            target.box_source_pre = _prev_source
            _new_source = "%s+%s" % (_prev_source, _chosen_source)
        else:
            _new_source = _chosen_source
        target.boxes_px = new_boxes
        target.labels = new_labels
        target.confidences = new_confs
        target.box_source = _new_source
        if match_status is not None:
            target.match_status = match_status
        elif new_boxes:
            target.match_status = "confirmed"
        if isinstance(match_info, dict):
            target.match_delta_ms = match_info.get("delta_ms")
            target.match_rule = match_info.get("rule")
            target.match_n_seen = match_info.get("n_seen")
            target.carry_basis = match_info.get("carry_basis")
            target.carry_match_rule = match_info.get("carry_match_rule")
            target.carry_from_frame_seq = match_info.get("carry_from_frame_seq")
        if new_labels:
            counts = {}
            for label in new_labels:
                counts[label] = counts.get(label, 0) + 1
            target.facts = tuple("%s×%d" % (k, v) for k, v in sorted(counts.items()))
    except Exception:  # noqa: BLE001
        return


def _frame_quality_of(record):
    """透传已知成像质量键，缺失保持缺失。"""
    source = getattr(record, "quality", None)
    if not isinstance(source, dict):
        payload = getattr(record, "payload", None)
        source = payload if isinstance(payload, dict) else None
    if not isinstance(source, dict):
        return {}
    return {k: source[k] for k in ("luma", "brightness", "quality",
                                   "low_light", "ir_mode", "night")
            if k in source}


def _frame_status_of(record):
    """逐帧匹配状态（不得留空）。"""
    status = getattr(record, "match_status", None)
    if isinstance(status, str) and status:
        return status
    if getattr(record, "boxes_px", None):
        return "confirmed"
    return "unknown"


def _complete_source_frame(sf):
    """补全已有源帧字典分支的状态与质量，保留已有值。"""
    if not isinstance(sf, dict):
        return None
    entry = dict(sf)
    status = entry.get("match_status")
    if not (isinstance(status, str) and status):
        boxes = entry.get("boxes") or entry.get("boxes_px") or ()
        entry["match_status"] = "confirmed" if boxes else "unknown"
    quality = entry.get("quality")
    entry["quality"] = dict(quality) if isinstance(quality, dict) else {}
    for _k in ("capture_batch", "frame_seq", "frame_key_v2"):
        if _k in sf and _k not in entry:
            entry[_k] = sf[_k]
    return entry


def _with_observation_frame_id(row):
    """将观察 payload 里的 capture_batch / frame_seq 提升到行上。"""
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except Exception:  # noqa: BLE001
            payload = None
    if isinstance(payload, dict):
        for key in ("capture_batch", "frame_seq"):
            if key in payload and key not in row:
                row[key] = payload[key]
    return row


def serialize_source_frames(records, fallback_sources=None):
    """把 FrameFact 记录或兜底 source_frames 字典序列化为落库结构。"""
    if records:
        return [
            {
                "source_id": getattr(rec, "frame_id", None),
                "observed_at": getattr(rec, "observed_at", None),
                "camera_id": getattr(rec, "camera_id", None),
                "run_id": getattr(rec, "run_id", None),
                "facts": list(getattr(rec, "facts", ()) or ()),
                "n_boxes": len(getattr(rec, "boxes_px", ()) or ()),
                "labels": list(getattr(rec, "labels", ()) or ()),
                "box_source": getattr(rec, "box_source", None),
                "box_source_pre": getattr(rec, "box_source_pre", None),
                "boxes": [list(float(v) for v in box)
                          for box in (getattr(rec, "boxes_px", ()) or ())],
                "confidences_px": [float(c)
                                   for c in (getattr(rec, "confidences", ()) or ())],
                "match_status": _frame_status_of(rec),
                "match_rule": getattr(rec, "match_rule", None),
                "match_delta_ms": getattr(rec, "match_delta_ms", None),
                "quality": _frame_quality_of(rec),
                "capture_batch": getattr(rec, "capture_batch", None),
                "frame_seq": getattr(rec, "frame_seq", None),
                "frame_seq_source": getattr(rec, "frame_seq_source", None),
                "source_id_kind": getattr(rec, "source_id_kind", None),
                "close_at_stream_end": getattr(rec, "close_at_stream_end", None),
                "close_source": getattr(rec, "close_source", None),
                "boxed_frame_objects": getattr(rec, "boxed_frame_objects", None),
                "boxed_source": getattr(rec, "boxed_source", None),
                "carry_basis": getattr(rec, "carry_basis", None),
                "carry_match_rule": getattr(rec, "carry_match_rule", None),
                "carry_from_frame_seq": getattr(rec, "carry_from_frame_seq", None),
                "frame_key_v2": (
                    frame_key_label_v2(frame_key_v2(
                        getattr(rec, "camera_id", None),
                        getattr(rec, "capture_batch", None),
                        getattr(rec, "frame_seq", None)))
                    if getattr(rec, "frame_seq", None) is not None else None
                ),
                "reason": getattr(rec, "reason", None),
            }
            for rec in records
        ]
    if fallback_sources:
        return [
            entry for entry in (_complete_source_frame(sf)
                                for sf in fallback_sources)
            if entry is not None
        ]
    return None


def _selection_payload(item, frames):
    """把累计选材账目、源帧身份与请求清单整理成落库字段。"""
    payload = {}
    if not isinstance(item, dict):
        return payload
    ledger = item.get("selection_ledger")
    if ledger is not None:
        try:
            payload["selection"] = ledger.as_dict()
        except Exception:  # noqa: BLE001
            payload["selection"] = {"error": "ledger_serialize_failed"}
    source_frames = serialize_source_frames(
        item.get("frame_facts"), item.get("source_frames"))
    if source_frames is not None:
        payload["source_frames"] = source_frames
    manifest = item.get("final_request")
    if manifest:
        payload["request"] = manifest
        payload["request_digests"] = [
            entry.get("sha256") for entry in manifest.get("images") or ()]
    return payload


def _query_evidence_value(store, sql, evidence_id, col):
    """从 SQLite 单列查询取标量（支持 dict/sqlite3.Row/tuple）。"""
    if not evidence_id:
        return None
    try:
        row = store.conn.execute(sql, (str(evidence_id),)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        return row[col]
    except (KeyError, IndexError, TypeError):
        try:
            return row[0]
        except (KeyError, IndexError, TypeError):
            return None


def _evidence_meta(store, evidence_id):
    """按 evidence_id 取编码前像素元信息，查不到返回 {}。"""
    raw = _query_evidence_value(
        store, "SELECT meta FROM evidence_meta WHERE evidence_id=?",
        evidence_id, "meta")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _evidence_sha256(store, evidence_id):
    """按 evidence_id 查落盘文件字节的 sha256，查不到返回 None。"""
    return _query_evidence_value(
        store, "SELECT sha256 FROM evidence WHERE evidence_id=?",
        evidence_id, "sha256")


def _nearest_stale_match(match_fn, object_observations, *, camera_id,
                         run_id, before):
    """在同 camera/run 内找早于 before 的最近一次有效对象观察（前向携带）。"""
    if before is None or not object_observations:
        return None
    target_seq = None
    if isinstance(before, tuple):
        try:
            target_seq = int(before[0])
        except (TypeError, ValueError, IndexError):
            target_seq = None
        try:
            before_s = float(before[1])
        except (TypeError, ValueError, IndexError):
            return None
    else:
        try:
            before_s = float(before)
        except (TypeError, ValueError):
            return None

    sequenced = []
    timed = []
    for observation in _scoped_observations(object_observations, camera_id, run_id):
        at = observation.get("observed_at")
        seq = observation.get("frame_seq")
        if seq is not None and target_seq is not None:
            try:
                seq_i = int(seq)
            except (TypeError, ValueError):
                seq_i = None
            if seq_i is not None and seq_i < target_seq:
                skip = False
                if at is not None:
                    try:
                        skip = float(at) >= before_s
                    except (TypeError, ValueError):
                        pass
                if not skip:
                    sequenced.append((seq_i, at, observation))
        if at is None:
            continue
        try:
            at_s = float(at)
        except (TypeError, ValueError):
            continue
        if at_s < before_s:
            timed.append((at_s, observation))

    if sequenced:
        seq_i, at, observation = max(sequenced, key=lambda r: r[0])
        stale_seq, stale_at, basis = seq_i, at, "frame_seq"
    elif timed:
        stale_at, observation = max(timed, key=lambda r: r[0])
        stale_seq, basis = None, "sample_time_only"
    else:
        return None

    rule = "carry_forward_stale"
    _cand_batch = observation.get("capture_batch")
    _cand_seq = observation.get("frame_seq")
    try:
        match = match_fn(object_observations, camera_id=camera_id,
                         run_id=run_id, observed_at=stale_at,
                         capture_batch=_cand_batch, frame_seq=_cand_seq)
    except TypeError:
        match = match_fn(object_observations, camera_id=camera_id,
                         run_id=run_id, observed_at=stale_at)
    if match.get("status") != "matched":
        return None
    match = dict(match or {})
    match["carry_basis"] = basis
    match["carry_match_rule"] = match.get("rule")
    if stale_seq is not None:
        match["carry_from_frame_seq"] = int(stale_seq)
    return stale_at, match, stale_seq, rule, basis


def _boxes_for_handoff(item, observations, frame, event):
    """按源帧身份匹配整帧对象观察，缺失时允许同作用域前向携带并如实标注。"""
    records = item.get("frame_facts") if isinstance(item, dict) else None
    target = records[-1] if records else None
    source_at = getattr(target, "observed_at", None) if target is not None else None
    if source_at is None:
        return [], [], [], "none", None, "unknown"

    event_values = _row_values(event)
    camera_id = event_values.get("camera_id")
    run_id = event_values.get("run_id")
    object_observations = [
        o for o in (observations or ())
        if isinstance(o, dict) and o.get("kind") == "object"]

    _chosen = None
    _chosen_record = None
    for _record in reversed(list(records or ())):
        _at = getattr(_record, "observed_at", None)
        _m = match_source_frame(
            object_observations, camera_id=camera_id, run_id=run_id,
            observed_at=_at,
            capture_batch=getattr(_record, "capture_batch", None),
            frame_seq=getattr(_record, "frame_seq", None))
        if _m["status"] == "matched":
            _chosen, _chosen_record = _at, _record
            break

    if _chosen is None:
        _before = ((getattr(target, "frame_seq", None), source_at)
                   if getattr(target, "frame_seq", None) is not None
                   else source_at)
        _stale = _nearest_stale_match(
            match_source_frame, object_observations,
            camera_id=camera_id, run_id=run_id, before=_before)
        if _stale is None:
            _last = match_source_frame(
                object_observations, camera_id=camera_id, run_id=run_id,
                observed_at=source_at,
                capture_batch=getattr(target, "capture_batch", None),
                frame_seq=getattr(target, "frame_seq", None))
            return [], [], [], "none", _last, "none"
        (_stale_at, _stale_match, _stale_seq,
         _stale_rule, _stale_basis) = _stale
        _stale_boxes, _stale_labels, _stale_confs = _boxes_from_observations(
            _stale_match["observations"], frame)
        if not _stale_boxes:
            return [], [], [], "none", _stale_match, "none"
        _info = dict(_stale_match)
        _info["stale_from_ms"] = int(round(float(_stale_at) * 1000.0))
        if _stale_seq is not None:
            _info["carry_from_frame_seq"] = int(_stale_seq)
        if _stale_at is not None:
            _delta = int(round((float(source_at) - float(_stale_at)) * 1000.0))
            _info["stale_delta_ms"] = _delta
            _info["delta_ms"] = _delta
        _info["rule"] = _stale_rule
        _info["carry_basis"] = _stale_basis
        return (_stale_boxes, _stale_labels, _stale_confs,
                "carried_forward", _info, "carried_forward")

    match = match_source_frame(
        object_observations, camera_id=camera_id, run_id=run_id,
        observed_at=_chosen,
        capture_batch=getattr(_chosen_record, "capture_batch", None),
        frame_seq=getattr(_chosen_record, "frame_seq", None))
    if match["status"] != "matched":
        return [], [], [], "none", match, "none"
    boxes, labels, confs = _boxes_from_observations(match["observations"], frame)
    if not boxes:
        return [], [], [], "source_frame", match, "none"
    return boxes, labels, confs, "source_frame", match, "source_frame"


def _observations_for_frame(observations, frame_id=None, observed_at=None,
                            *, tol_s=0.05):
    """只保留属于目标帧的观察。"""
    if not observations:
        return []
    matched = []
    if observed_at is not None:
        for observation in observations:
            if not isinstance(observation, dict):
                continue
            obs_at = observation.get("observed_at")
            if obs_at is None:
                continue
            try:
                if abs(float(obs_at) - float(observed_at)) <= tol_s:
                    matched.append(observation)
            except (TypeError, ValueError):
                continue
        return matched
    for observation in observations:
        if not isinstance(observation, dict):
            continue
        obs_frame = observation.get("frame_id")
        if frame_id is not None and obs_frame is not None:
            if str(obs_frame) == str(frame_id):
                matched.append(observation)
            continue
        obs_at = observation.get("observed_at")
        if observed_at is not None and obs_at is not None:
            try:
                if abs(float(obs_at) - float(observed_at)) <= tol_s:
                    matched.append(observation)
            except (TypeError, ValueError):
                continue
    return matched


def _boxes_from_observations(observations, frame, *, iou_threshold=0.45,
                             frame_id=None, observed_at=None):
    """从观察取像素框/标签/置信度；无帧或无观察返回空。"""
    boxes, labels, confidences = [], [], []
    if frame is None:
        return boxes, labels, confidences
    if frame_id is not None or observed_at is not None:
        observations = _observations_for_frame(observations, frame_id, observed_at)
    try:
        height, width = frame.shape[:2]
    except (AttributeError, TypeError, ValueError):
        return boxes, labels, confidences

    detections = {}
    motions = []
    anonymous = []
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        raw = observation.get("payload")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        if not isinstance(raw, dict):
            continue
        ref = observation.get("object_ref")
        box = raw.get("bbox")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                x, y, w, h = (float(v) for v in box)
            except (TypeError, ValueError):
                continue
            pixel_box = [x * width, y * height,
                         (x + w) * width, (y + h) * height]
            label = str(raw.get("cls") or "object")
            try:
                confidence = float(raw.get("conf") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if ref:
                previous = detections.get(ref)
                if previous is None or confidence > previous[2]:
                    detections[ref] = (pixel_box, label, confidence)
            else:
                anonymous.append((pixel_box, label, confidence))
            continue
        motion_boxes = raw.get("boxes")
        fast_size = raw.get("fast_size")
        if not isinstance(motion_boxes, (list, tuple)) or not fast_size:
            continue
        try:
            small_w, small_h = float(fast_size[0]), float(fast_size[1])
        except (TypeError, ValueError, IndexError):
            continue
        if small_w <= 0 or small_h <= 0:
            continue
        scale_x, scale_y = width / small_w, height / small_h
        for entry in motion_boxes:
            if not isinstance(entry, (list, tuple)) or len(entry) != 4:
                continue
            try:
                bx, by, bw, bh = (float(v) for v in entry)
            except (TypeError, ValueError):
                continue
            motions.append([bx * scale_x, by * scale_y,
                            (bx + bw) * scale_x, (by + bh) * scale_y])

    kept = sorted(list(detections.values()) + anonymous, key=lambda item: -item[2])
    for pixel_box, label, confidence in kept:
        merged = False
        for index, (kept_box, kept_label, kept_conf) in enumerate(
                zip(boxes, labels, confidences)):
            if _iou_xyxy(pixel_box, kept_box) >= iou_threshold:
                merged = True
                if kept_label == "unknown" and label != "unknown":
                    labels[index] = label
                    confidences[index] = max(kept_conf, confidence)
                break
        if not merged:
            boxes.append(pixel_box)
            labels.append(label)
            confidences.append(confidence)

    for motion_box in motions:
        if any(_iou_xyxy(motion_box, kept_box) >= iou_threshold
               for kept_box in boxes):
            continue
        boxes.append(motion_box)
        labels.append("unknown")
        confidences.append(0.0)
    return boxes, labels, confidences


def select_frame_facts(existing, incoming, limit=3, stage="onset",
                       keep_report=False):
    """按转折合并逐帧记录，全程保留身份与兜底有框帧。"""
    def _coerce(item):
        if isinstance(item, FrameFact):
            return item
        return None if item is None else FrameFact(item)

    merged = []
    for group in (existing, incoming):
        for item in (group or ()):
            coerced = _coerce(item)
            if coerced is not None:
                merged.append(coerced)
    if not merged:
        return ([], {}) if keep_report else []
    if len(merged) <= limit:
        report = {"budget": limit, "n_seen": len(merged),
                  "n_kept": len(merged),
                  "kept": [f.as_record() for f in merged],
                  "dropped": [], "complete": True}
        return (merged, report) if keep_report else merged

    selector = KeyframeSelector(budget=limit)
    for index, item in enumerate(merged):
        selector.offer(item, is_end=(index == len(merged) - 1 and stage == "close"))
    kept = selector.selected()
    if not kept:
        fallback = ([merged[0]] + merged[-(limit - 1):]
                    if limit > 1 else [merged[-1]])
        report = {"budget": limit, "n_seen": len(merged),
                  "n_kept": len(fallback),
                  "kept": [f.as_record() for f in fallback],
                  "dropped": [{"reason": "selector_returned_empty"}],
                  "complete": False}
        return (fallback, report) if keep_report else fallback

    report = None
    _boxed_kept = [f for f in kept
                   if getattr(f, "box_source", None) == "boxed_tail_pixels"]
    _boxed_all = [f for f in merged
                  if getattr(f, "box_source", None) == "boxed_tail_pixels"]
    if _boxed_all and not _boxed_kept:
        for _index in range(len(kept) - 1, -1, -1):
            if getattr(kept[_index], "box_source", None) != "boxed_tail_pixels":
                _evicted = kept[_index]
                kept[_index] = _boxed_all[-1]
                report = {
                    "dropped": [{"frame": _evicted.as_record(),
                                 "reason": "made_room_for_boxed_tail",
                                 "replaced_by": _boxed_all[-1].as_record()}],
                    "boxed_tail_forced": True,
                }
                break
    if report is None:
        report = selector.report()
    return (kept, report) if keep_report else kept


def build_frame_facts(frames, *, limit=3, facts=(), motions=None,
                      stage="onset", event_id=None, observed_at=None,
                      camera_id=None, run_id=None, source_frames=None):
    """裸帧 → 逐帧记录 → 按转折选材，返回 (记录列表, 本轮账目)。"""
    records = frames_to_facts(
        frames, camera_id=camera_id, run_id=run_id,
        event_id=event_id, observed_at=observed_at,
        facts=facts, motions=motions, source_frames=source_frames)
    if not records:
        return [], None
    return select_frame_facts(records, [], limit=limit, stage=stage,
                              keep_report=True)


def select_frames(existing, incoming, limit=3, facts=(),
                  motions=None, stage="onset"):
    """兼容入口：返回裸帧列表。"""
    merged_raw = [f for group in (existing, incoming)
                  for f in (group or ()) if f is not None]
    records = frames_to_facts(merged_raw, facts=tuple(facts or ()),
                              motions=list(motions or ()))
    kept = select_frame_facts(records, [], limit=limit, stage=stage)
    return [item.frame for item in kept]


def merge_frames(existing, incoming, limit=3):
    """合并多帧：保留首尾，总数不超过 limit。"""
    frames = [f for group in (existing, incoming)
              for f in (group or ()) if f is not None]
    if len(frames) <= limit:
        return frames
    if limit <= 1:
        return [frames[-1]]
    return [frames[0]] + frames[-(limit - 1):]


def _handoff_material(item, frames, facts, budget, event_id, event):
    """取 handoff 材料：返回 (frames, records, report)。"""
    records = list(item.get("frame_facts") or ())
    _material_limit = max(1, int(getattr(budget, "material_frames",
                                         budget.max_frames) or budget.max_frames))
    if records:
        kept, report = select_frame_facts(
            records, [], limit=_material_limit,
            stage=item.get("stage", "onset"), keep_report=True)
        return ([record.frame for record in kept], list(kept), report)
    picked = select_frames(
        list(frames), [], limit=_material_limit,
        facts=tuple(facts or ()),
        motions=(list(item.get("motions") or ()) or None),
        stage=item.get("stage", "onset"))
    fallback_records = [FrameFact(frame) for frame in picked]
    return (picked, fallback_records,
            {"budget": _material_limit, "n_seen": len(picked),
             "n_kept": len(picked), "dropped": [], "complete": None,
             "source": "no_frame_records"})
