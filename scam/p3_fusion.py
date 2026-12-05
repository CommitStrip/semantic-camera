"""p3_fusion.py —— 把事件的真实材料装成 L4 融合输入（设计 P3）。

原则：
- 身份四元**只能来自真实事件与观察**，缺字段就不融合，绝不编造；
- L1 对象引用来自 object 观察的 object_ref；没有就传空清单；
- L2 关系来自真实关系候选；没有就传空清单；
- 失败与缺失如实进入 failures/gaps，不静默省略。
"""

from __future__ import annotations


def build_l3_branch(*, event, text, kind, config_version, model_ref=None,
                     uncertainty="low", status="ok"):
    """把 v1 文本包装成真实 L3 分支材料。

    window 四元必须与顶层四元一致，否则 L4 会 identity_rejected——所以这里
    的身份同样只从真实事件取，缺字段返回 None。
    """
    if not isinstance(event, dict):
        return None
    camera_id = event.get("camera_id")
    run_id = event.get("run_id")
    event_id = event.get("event_id")
    if not camera_id or not run_id or not event_id or not config_version:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    from .win11_l3_contract import (L3BranchKind, L3BranchResult,
                                    L3WindowIdentity)
    window = L3WindowIdentity(camera_id, run_id, config_version, event_id)
    branch = (kind if isinstance(kind, (str, L3BranchKind))
              else L3BranchKind.PANORAMA)
    return L3BranchResult(
        branch=branch,
        status=status,
        error_code=None,
        observation=text.strip(),
        inference=None,
        uncertainty=uncertainty,
        sources=(),
        window=window,
        model_ref=model_ref,
    )


def build_fusion_input(*, event, observations, config_version,
                       l2_candidates=(), l3_branches=(), failures=(),
                       gaps=()):
    """构造 FusionInput；身份缺失时返回 None（不伪造）。

    event 需含 camera_id / run_id / event_id；observations 用于收集
    object_ref 与时钟类型。
    """
    if not isinstance(event, dict):
        return None
    camera_id = event.get("camera_id")
    run_id = event.get("run_id")
    event_id = event.get("event_id")
    if not camera_id or not run_id or not event_id or not config_version:
        return None

    refs = []
    clock_kinds = set()
    for observation in observations or ():
        object_ref = observation.get("object_ref")             if isinstance(observation, dict) else None
        if object_ref:
            refs.append(object_ref)
        kind = observation.get("time_kind")             if isinstance(observation, dict) else None
        if kind:
            clock_kinds.add(kind)

    from scam.win11_l4_contract import FusionInput
    return FusionInput(
        camera_id=camera_id,
        run_id=run_id,
        config_version=config_version,
        window_id=event_id,
        l1_object_refs=tuple(dict.fromkeys(refs)),
        l2_candidates=tuple(l2_candidates or ()),
        l3_branches=tuple(l3_branches or ()),
        failures=tuple(failures or ()),
        gaps=tuple(gaps or ()),
        clock_kinds=tuple(sorted(clock_kinds)),
    )


def describe_input(fusion_input):
    """审计用摘要：证明融合输入来自真实材料，而非空壳。"""
    if fusion_input is None:
        return {"built": False}
    return {
        "built": True,
        "camera_id": fusion_input.camera_id,
        "run_id": fusion_input.run_id,
        "config_version": fusion_input.config_version,
        "window_id": fusion_input.window_id,
        "l1_object_refs": len(fusion_input.l1_object_refs),
        "l2_candidates": len(fusion_input.l2_candidates),
        "l3_branches": len(fusion_input.l3_branches),
        "failures": len(fusion_input.failures),
        "gaps": len(fusion_input.gaps),
        "clock_kinds": list(fusion_input.clock_kinds),
    }
