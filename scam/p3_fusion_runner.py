"""p3_fusion_runner.py —— 真实 L4 融合接入（把 FusionVersion 装成 L4Result）。

职责：把 pipeline 的 context（事件 + L1–L3 材料）装成 FusionInput，调用真实
L4Stage.fuse，把 FusionVersion 转成**完整事件记录**（正文 + 结构化条目 +
证据/录像引用），交给上层推送与落库。

纪律：
- 身份不完整 → 不融合（返回 None），不伪造；
- 身份不符 → L4 抛 FusionIdentityRejected，由 pipeline 记录为失败；
- 只引用 event_evidence 与 recording_refs，绝不复制图片、绝不新建文件。
"""

from __future__ import annotations

from .p3_fusion import build_fusion_input, build_l3_branch
from .p3_pipeline import L4Result


def make_l4_fuser(stage, *, config_version):
    """构造可注入 EnhancementPipeline 的 L4 融合函数。"""

    def fuse(context, relations=None, summary=None):
        event = context.get("event") or {}
        observations = context.get("observations") or ()
        branches = list(context.get("l3_branches") or ())
        # L3 只调用了一次：结果可能是"全景 + L2 裁图"的合并描述，也可能
        # 完全没有（本层没参与）。两者都要如实成为 L4 的 L3 材料。
        l3_text = context.get("l3_text")
        if not branches and l3_text:
            branch = build_l3_branch(
                event=event, text=l3_text, kind="panorama",
                config_version=config_version,
                model_ref=context.get("model_ref"))
            if branch is not None:
                branches.append(branch)
        fusion_input = build_fusion_input(
            event=event, observations=observations,
            config_version=config_version,
            l2_candidates=tuple(relations or ()),
            l3_branches=tuple(branches),
            failures=tuple(context.get("failures") or ()),
            gaps=tuple(context.get("gaps") or ()))
        if fusion_input is None:
            return None
        version = stage.fuse(fusion_input)
        text = render_version(version)
        if not text:
            return None
        return L4Result(
            text=text,
            summary=_summary_payload(context, summary),
            version_id=getattr(version, "version_id", None),
            status=str(getattr(version, "status", "") or "") or None,
            items=tuple(getattr(version, "items", ()) or ()),
            evidence_refs=tuple(context.get("evidence_refs") or ()),
            recording_refs=tuple(context.get("recording_refs") or ()))

    return fuse


def _summary_payload(context, summary):
    """L4 记录里带一句人读的摘要（哪几层真的参与了、有没有降级）。"""
    parts = ["L1 交接 %d 帧" % (len(context.get("frames") or ()),)]
    if summary is not None:
        if summary.used:
            parts.append("L2 %d 条关系" % (len(summary.relations),)
                         + ("、%d 张裁图" % (summary.crop_count,)
                            if summary.crop_count else ""))
        else:
            parts.append("L2 已跳过（%s）" % (summary.status,))
    if context.get("l3_text"):
        parts.append("L3 单次理解")
    return "；".join(parts)


#: 只描述"看到了什么/推断出什么"的条目类型。gap/conflict 是**缺料说明**，
#: 不是画面内容——它们解释为什么结论不完整，不能当成描述正文。
_CONTENT_KINDS = ("observation", "inference")

#: 确定性等级 → 面向用户的话。枚举名（observed/model_inferred/unknown）是
#: 契约术语，不该出现在给场所管理员看的描述里。
_CERTAINTY_TEXT = {
    "observed": "",                     # 检出的对象事实，不必额外声明
    "model_inferred": "（模型推断）",
    "unknown": "（推不出来）",
}


def render_version(version):
    """FusionVersion → 简洁文本；没有可读内容时返回 None。

    两类条目必须分开处理（这是实测踩到的坑）：
    - observation/inference 是**内容**，进正文；
    - gap/conflict 是**缺料说明**（如"时钟类型不可比""对齐不确定"），
      它们解释为什么状态是 partial，不是画面里发生了什么。
    """
    if version is None:
        return None
    items = getattr(version, "items", ()) or ()
    parts = []
    for item in items:
        kind = getattr(item, "kind", None)
        if kind is not None and str(kind) not in _CONTENT_KINDS:
            continue                      # gap/conflict：不进正文
        text = getattr(item, "text", None)
        if not isinstance(text, str) or not text.strip():
            continue
        certainty = getattr(item, "certainty", None)
        # 标注放句尾并说人话；未登记的取值按"不确定"处理，不把枚举名漏出去。
        suffix = ""
        if certainty is not None:
            key = str(certainty)
            suffix = _CERTAINTY_TEXT.get(key)
            if suffix is None:
                suffix = _CERTAINTY_TEXT["unknown"]
        parts.append(text.strip() + suffix)
    if not parts:
        return None
    joined = "；".join(dict.fromkeys(parts))
    status = getattr(version, "status", None)
    if status and str(status) not in ("ok", "complete"):
        joined = "（材料不全）" + joined
    return joined
