"""p3_l2.py —— L2 关系候选适配（设计 P3）。

职责：把 RelateAnythingAdapter 的 dict 输出严格转成 RelationCandidate。

纪律：
- 字段缺失/非法 → 该条**记录原因并丢弃**，不修补、不猜；
- 模型不可用 → 返回空候选 + 明确原因，由上层退回 v1；
- 绝不在没有 L2 模型时伪造关系。
"""

from __future__ import annotations

GRAPH_VALUES = ("spatial", "semantic")
UNCERTAINTY_FLAGS = ("frame_missing_prev", "frame_missing_next",
                     "identity_uncertain", "drift", "pair_overlap_high",
                     "low_confidence")


class L2Unavailable(RuntimeError):
    """没有可用的 L2 模型：明确拒绝，不退回猜测。"""


def adapt_candidates(raw_candidates, *, vocabulary_id):
    """dict 列表 → (candidates, rejected)。

    rejected 逐条携带 index 与 reason，便于审计，不静默丢弃。
    """
    from .win11_l2_contract import RelationCandidate, Uncertainty

    candidates = []
    rejected = []
    for index, raw in enumerate(raw_candidates or ()):
        if not isinstance(raw, dict):
            rejected.append({"index": index, "reason": "not_a_dict"})
            continue
        subject = raw.get("subject")
        obj = raw.get("obj")
        relation = raw.get("relation")
        graph = raw.get("graph")
        score = raw.get("score_raw", raw.get("score"))
        if not isinstance(subject, str) or not subject.strip():
            rejected.append({"index": index, "reason": "subject_missing"})
            continue
        if not isinstance(obj, str) or not obj.strip():
            rejected.append({"index": index, "reason": "obj_missing"})
            continue
        if not isinstance(relation, str) or not relation.strip():
            rejected.append({"index": index, "reason": "relation_missing"})
            continue
        if graph not in GRAPH_VALUES:
            rejected.append({"index": index,
                             "reason": "graph_invalid:%r" % (graph,)})
            continue
        if not isinstance(score, (int, float)) or isinstance(score, bool):
            rejected.append({"index": index, "reason": "score_invalid"})
            continue
        flags = raw.get("uncertainty") or {}
        if not isinstance(flags, dict):
            rejected.append({"index": index, "reason": "uncertainty_invalid"})
            continue
        unknown = [key for key in flags if key not in UNCERTAINTY_FLAGS]
        if unknown:
            rejected.append({"index": index,
                             "reason": "uncertainty_unknown:" + ",".join(
                                 sorted(unknown))})
            continue
        candidates.append(RelationCandidate(
            subject=subject.strip(), obj=obj.strip(),
            relation=relation.strip(), graph=graph,
            score_raw=float(score), vocabulary_id=vocabulary_id,
            uncertainty=Uncertainty(**{key: bool(value)
                                       for key, value in flags.items()})))
    return candidates, rejected


def _relation_scope_for(adapter, labels):
    """取适配器的关系支持范围；不支持声明则返回 None（不过滤）。

    返回 None 表示"这个适配器没有能力声明"，此时保持既有行为不做过滤——
    不假装它支持全部，也不擅自缩小输入。
    """
    getter = getattr(adapter, "relation_scope", None)
    if not callable(getter):
        return None
    try:
        scope = getter(labels)
    except Exception:  # noqa: BLE001
        return None
    return scope if isinstance(scope, dict) else None


def run_l2(adapter, frame_bgr, boxes_px, labels, vocabulary,
           *, vocabulary_id, confidences=None, with_scope=False):
    """调用真实 L2 推理并适配；模型不可用或推理失败抛 L2Unavailable。

    confidences 可选：传给支持置信度门槛的适配器（如 relsgg），
    用于丢弃「参与方本身是误检」的关系。
    """
    if adapter is None:
        raise L2Unavailable("l2_adapter_missing")
    # 支持范围过滤（第 13 轮）：人物专用关系模型不能接收车辆/包裹的框。
    # 关键在**实际调用**这层做，而不只是提供一个辅助函数——
    # 否则"声明了范围"与"真的按范围推理"是两件事。
    scope = _relation_scope_for(adapter, labels)
    boxes_in = list(boxes_px or ())
    labels_in = list(labels or ())
    confidences_in = (None if confidences is None else list(confidences))
    if scope is not None:
        supported = scope["supported"]
        if not supported:
            # 一个受支持对象都没有：不调用模型，明确报"能力不支持"。
            raise L2Unavailable(
                "l2_unsupported:no_supported_objects:%s"
                % (",".join(scope["unsupported_kinds"]) or "none",))
        if len(supported) < 2:
            # 只有一个受支持对象：不存在关系对。报"输入不足"，
            # 不能记成"推理后无关系"。
            raise L2Unavailable(
                "l2_insufficient:fewer_than_two_supported_objects")
        # 只把受支持对象送给模型，并记录局部->原始的位置映射。
        boxes_in = [boxes_in[i] for i in supported if i < len(boxes_in)]
        labels_in = [labels_in[i] for i in supported
                     if i < len(labels_in)]
        if confidences_in is not None:
            confidences_in = [confidences_in[i] for i in supported
                              if i < len(confidences_in)]
        scope["original_index"] = {local: original
                                   for local, original in enumerate(supported)}
    try:
        if confidences_in is None:
            raw = adapter.infer(frame_bgr, boxes_in, labels_in, vocabulary)
        else:
            raw = adapter.infer(frame_bgr, boxes_in, labels_in, vocabulary,
                                confidences=confidences_in)
    except L2Unavailable:
        raise
    except TypeError:
        # 适配器不支持 confidences：退回基本调用（不静默改变语义）。
        raw = adapter.infer(frame_bgr, boxes_in, labels_in, vocabulary)
    except Exception as exc:  # noqa: BLE001
        raise L2Unavailable("l2_infer_failed:" + type(exc).__name__) from None
    candidates, rejected = adapt_candidates(raw, vocabulary_id=vocabulary_id)
    if with_scope:
        return candidates, rejected, scope
    return candidates, rejected
