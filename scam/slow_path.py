"""slow_path.py —— 慢系统的 L1 交接层与 L2 结构化摘要（通用，不含场景逻辑）。

架构（用户定下的权威顺序，L1 → L2 → L3 → L4）：

- **快系统**：变化门控 + 检测。无变化不提交新材料；有变化但未检出对象
  仍可交接事件画面，慢系统不以特定类别或检测成功为前置条件。
- **L1（本模块的 L1Handoff）**：快系统推给慢系统的**唯一交接对象**。它把快
  系统已经知道的全部事实规整成一份：事件身份、关键帧（含显式缺帧位）、裁图
  预算、时间、对象框，以及这一轮允许花多少（帧数、裁图数、L2 预算）。
  慢系统只认这个入口：没有它、或者它里面没有可用关键帧，就不开始。
- **L2（本模块的 L2Summary）**：区分"对象"与"关系"，减轻 L3 的看图压力。
  L2 只做粗判，**不冒充结论**：摘要是给 L3 的参考材料，L3 可以否定它。
  L2 不可用/失败/超预算 → `status` 如实写 skipped，L3 直接看全景（降级）。
- **L3**：每次合并调用统一理解画面；执行中的新材料合并为一次跟进。
- **L4**：整理 L1–L3 并推送，只引用证据与录像区间，不复制图片。

纪律：
- 本模块只做**结构规整**，不调模型、不写库、不认任何具体场景；
- 所有"没有/失败/跳过"都落在字段里，绝不靠空值让读的人去猜。
"""

from __future__ import annotations

__all__ = [
    "L1Budget",
    "L1Handoff",
    "L2Summary",
    "L2_STATUSES",
    "SlowLayerTimeout",
    "build_l1_handoff",
    "render_l2_for_prompt",
    "summarize_l2",
]

#: L2 结局（受控取值；"skipped_*" 一律表示 L3 没拿到 L2 材料，直接看全景）。
#:
#: 四类必须互不混用（2026-11-16 收紧）：
#: - ok / empty：**真的推理过**。empty = 推理完成、没有得到关系。
#: - skipped_insufficient_input / skipped_no_boxes：**输入不适用**。
#:   少于两个对象时不存在关系对，模型从未被调用——绝不能记成 empty。
#: - skipped_unavailable / disabled：**能力不可用**（模型缺失/未配置）。
#: - skipped_failed / skipped_budget：**执行失败或超预算**。
L2_STATUSES = ("ok", "empty", "disabled", "skipped_unavailable",
               "skipped_failed", "skipped_budget", "skipped_no_boxes",
               "skipped_insufficient_input", "skipped_unsupported")

#: 唯一表示"本轮真的推理过"的状态集合。
L2_INFERRED_STATUSES = ("ok", "empty")


class SlowLayerTimeout(RuntimeError):
    """某层超出预算。层内调用无法中止（线程已发出），如实标注而不是假装取消。"""


class L1Budget:
    """本轮允许花多少（由快系统按场景/配置给出，L1 只负责带上）。

    默认值刻意保守：慢系统的硬标准是低消耗，宁可少看图也要保证有结论。
    """

    __slots__ = ("max_frames", "max_crops", "crop_max_side", "l2_budget_s",
                 "material_frames", "coverage_compaction",
                 "min_evidence_per_region", "max_change_crops",
                 "degrade_crop_side", "compaction_cfg")

    def __init__(self, max_frames=3, max_crops=2, crop_max_side=512,
                 l2_budget_s=None, material_frames=None, *,
                 coverage_compaction=False, min_evidence_per_region=1,
                 max_change_crops=4, degrade_crop_side=256,
                 compaction_cfg=None):
        self.max_frames = max(1, int(max_frames))
        # 第 59 轮：**材料保留**与**送模型预算**分开。
        # 此前 L1 交接只保留恰好 max_frames 帧，L3 末端重选又按同一个
        # max_frames 再选一次——上游永远不超过预算，重选必然无淘汰，
        # 整段 "连续重选记账" 是死代码（生产库中从未出现 l3_reselect 轮）。
        # 现在交接保留更多材料（默认 2×发送预算），由 L3 末端重选挑出最终
        # 子集；发送张数仍严格等于 max_frames，不增加模型调用与图片数。
        self.material_frames = max(
            self.max_frames,
            int(material_frames) if material_frames else self.max_frames * 2)
        self.max_crops = max(0, int(max_crops))
        self.crop_max_side = max(0, int(crop_max_side))
        # None/0 = 不设预算（同步调用）。设了就给 L2 一个墙钟上限，
        # 超时降级为"L3 直接看全景"，绝不无限等一个关系模型。
        self.l2_budget_s = None if l2_budget_s in (None, 0) else float(l2_budget_s)
        # 覆盖保证压缩（默认关闭以保持既有调用契约；启用后按真实变更区域裁图）
        self.coverage_compaction = bool(coverage_compaction)
        self.min_evidence_per_region = max(1, int(min_evidence_per_region or 1))
        self.max_change_crops = max(1, int(max_change_crops or 4))
        self.degrade_crop_side = max(64, int(degrade_crop_side or 256))
        self.compaction_cfg = dict(compaction_cfg) if isinstance(compaction_cfg, dict) else {}

    def as_dict(self):
        return {"max_frames": self.max_frames, "max_crops": self.max_crops,
                "crop_max_side": self.crop_max_side,
                "l2_budget_s": self.l2_budget_s,
                "material_frames": self.material_frames,
                "coverage_compaction": self.coverage_compaction,
                "min_evidence_per_region": self.min_evidence_per_region,
                "max_change_crops": self.max_change_crops,
                "degrade_crop_side": self.degrade_crop_side}


class L1Handoff:
    """快系统 → 慢系统的交接对象（慢系统唯一入口）。

    字段全部来自快系统已有的事实，L1 不推断、不补全：

    - `frames`：按时间序的关键帧（首个=变化前/开始，末个=最新状态）；
    - `missing_frames`：**显式**缺帧位（如 "pre_frame"），缺失必须标出来；
    - `boxes_px`/`labels`/`confidences`：检测给出的对象框（像素坐标，等长）；
    - `observations`：原始观察行（拆图要 payload 里的归一化框）；
    - `budget`：本轮预算；
    - `frame_records`：逐帧材料记录（第 53 轮）。与 `frames` **等长且同序**，
      每项是对应帧的身份/采样时间/该帧自己的框与事实/匹配状态。
      `frames` 保持裸图以兼容既有消费方，但要追溯来源必须看这里——
      否则末端重选与裁图替换后，请求里只剩"几张图"而没有身份。
    """

    __slots__ = ("event_id", "camera_id", "run_id", "config_version", "frames",
                 "missing_frames", "observed_at", "stage", "observations",
                 "object_facts", "boxes_px", "labels", "confidences",
                 "priority", "budget", "evidence_refs", "frame_records")

    def __init__(self, *, event_id, camera_id, run_id, config_version, frames,
                 missing_frames=(), observed_at=None, stage="onset",
                 observations=(), object_facts=(), boxes_px=(), labels=(),
                 confidences=(), priority=0, budget=None, evidence_refs=(),
                 frame_records=()):
        self.event_id = event_id
        self.camera_id = camera_id
        self.run_id = run_id
        self.config_version = config_version
        self.frames = tuple(frames)
        self.missing_frames = tuple(missing_frames or ())
        self.observed_at = observed_at
        self.stage = stage
        self.observations = tuple(observations or ())
        self.object_facts = tuple(object_facts or ())
        self.boxes_px = tuple(boxes_px or ())
        self.labels = tuple(labels or ())
        self.confidences = tuple(confidences or ())
        self.priority = int(priority or 0)
        self.budget = budget if budget is not None else L1Budget()
        self.evidence_refs = tuple(evidence_refs or ())
        # 第 53 轮：逐帧记录与 frames 等长同序；旧调用方不给时为空，
        # 此时下游如实把来源标未知，不伪造。
        self.frame_records = tuple(frame_records or ())

    def ready(self):
        """能不能进慢系统：必须有关键帧，且身份齐全。"""
        return bool(self.frames and self.event_id and self.camera_id
                    and self.run_id)

    def frame_count(self):
        return len(self.frames)

    def as_dict(self):
        """审计用摘要（不含图像本体）。"""
        return {"event_id": self.event_id, "camera_id": self.camera_id,
                "run_id": self.run_id,
                "config_version": self.config_version,
                "frames": len(self.frames),
                "missing_frames": list(self.missing_frames),
                "observed_at": self.observed_at, "stage": self.stage,
                "observations": len(self.observations),
                "object_facts": list(self.object_facts),
                "boxes": len(self.boxes_px),
                "priority": self.priority,
                "evidence_refs": list(self.evidence_refs),
                "budget": self.budget.as_dict()}


def build_l1_handoff(*, event_id, camera_id, run_id, config_version, frames,
                     **kwargs):
    """把快系统的变化与预算规整成 L1 交接对象。

    返回 None 表示**不该进慢系统**：没有关键帧（快系统这一轮什么都没看到），
    或者身份不全（没有事件/相机/运行，慢系统无法把结论挂回正确的事件）。
    这不是错误，是正常短路——调用方据此跳过而不是造一个空事件去跑模型。
    """
    usable = [frame for frame in (frames or ()) if frame is not None]
    if not usable or not event_id or not camera_id or not run_id:
        return None
    budget = kwargs.pop("budget", None)
    if budget is None:
        budget = L1Budget()
    return L1Handoff(event_id=event_id, camera_id=camera_id, run_id=run_id,
                     config_version=config_version, frames=usable,
                     budget=budget, **kwargs)


class L2Relation:
    """L2 候选关系的只读摘要（对象与关系分开，L3 可以否定）。"""

    __slots__ = ("subject", "relation", "obj", "score_raw", "graph")

    def __init__(self, subject, relation, obj, score_raw=0.0, graph=""):
        self.subject = str(subject)
        self.relation = str(relation)
        self.obj = str(obj)
        self.score_raw = score_raw
        self.graph = str(graph or "")

    def as_dict(self):
        return {"subject": self.subject, "relation": self.relation,
                "object": self.obj, "score_raw": self.score_raw,
                "graph": self.graph}


class L2Summary:
    """L2 的结构化摘要：**对象**（来自 L1 检测）+ **关系**（来自 L2 粗判）。

    `status` 是这一层最要紧的字段：`skipped_*` 表示 L3 没拿到任何 L2 材料，
    是"直接看全景"的降级，必须在记录里写出来，不能让人以为 L2 跑过了。
    """

    __slots__ = ("status", "detail", "objects", "relations", "crop_count",
                 "crop_refs", "elapsed_ms", "scope")

    def __init__(self, status="empty", detail=None, objects=(), relations=(),
                 crop_count=0, crop_refs=(), elapsed_ms=None, scope=None):
        self.status = status
        self.detail = detail
        self.objects = tuple(objects or ())
        self.relations = tuple(relations or ())
        self.crop_count = int(crop_count or 0)
        self.crop_refs = tuple(crop_refs or ())
        self.elapsed_ms = elapsed_ms
        #: 关系支持范围（哪些对象参与过关系推理、哪些没有）。
        #: None 表示适配器没声明能力；dict 时含 supported/unsupported/
        #: unsupported_kinds/partial。
        self.scope = dict(scope) if isinstance(scope, dict) else None

    @property
    def used(self):
        """L3 是否真的拿到了 L2 材料。

        只有 ok/empty —— 也就是**真的推理过** —— 才算。输入不适用（单对象/
        无对象）虽然不会让 L3 失败，但 L3 拿不到任何关系材料，必须按"没跑成"
        如实告知，不能让人以为 L2 判断过"没有关系"。
        """
        return self.status in L2_INFERRED_STATUSES

    def as_dict(self):
        return {"status": self.status, "detail": self.detail,
                "used": self.used, "objects": list(self.objects),
                "relations": [item.as_dict() for item in self.relations],
                "crop_count": self.crop_count,
                "crop_refs": list(self.crop_refs),
                "elapsed_ms": self.elapsed_ms,
                "scope": self.scope}


def summarize_l2(candidates, *, labels=(), status="ok", detail=None,
                 elapsed_ms=None, scope=None):
    """把 L2 候选与 L1 对象规整成结构化摘要（纯函数，不调模型）。

    - 对象优先取 L1 的检测标签（快系统给的确定事实），同类计数；
    - 关系逐条保留原始分与图类型（原始分未校准，摘要里如实标注）；
    - 候选为空但 L2 跑成功 → status="empty"（跑过了、没有关系），
      与"没跑"（skipped_*）严格区分。
    """
    objects = []
    counts = {}
    for label in labels or ():
        name = str(label or "").strip()
        if not name:
            continue
        counts[name] = counts.get(name, 0) + 1
    for name in sorted(counts):
        objects.append({"label": name, "count": counts[name]})
    relations = []
    for candidate in candidates or ():
        relation = _relation_of(candidate)
        if relation is None:
            continue
        relations.append(relation)
    if status == "ok" and not relations and not (
            isinstance(scope, dict) and scope.get("svg_structure")):
        status = "empty"
    return L2Summary(status=status, detail=detail, objects=objects,
                     relations=relations, elapsed_ms=elapsed_ms,
                     scope=scope)


def _relation_of(candidate):
    """候选 → L2Relation；字段取不到就不猜（返回 None）。

    接受三种形状：`L2Relation`、dict、带 subject/relation/obj 属性的对象，
    以及 `(subject, relation, obj[, score])` 元组——后者是既有适配器与
    脚本里流通的简写形式，不认识它会把真实关系静默丢成"没有关系"。
    """
    if isinstance(candidate, L2Relation):
        return candidate
    if isinstance(candidate, dict):
        subject = candidate.get("subject")
        relation = candidate.get("relation") or candidate.get("predicate")
        obj = candidate.get("obj") or candidate.get("object")
        score = candidate.get("score_raw", candidate.get("score", 0.0))
        graph = candidate.get("graph", "")
    elif isinstance(candidate, (tuple, list)):
        if len(candidate) < 3:
            return None
        subject, relation, obj = candidate[0], candidate[1], candidate[2]
        score = candidate[3] if len(candidate) >= 4 else 0.0
        graph = candidate[4] if len(candidate) >= 5 else ""
    else:
        subject = getattr(candidate, "subject", None)
        relation = getattr(candidate, "relation", None)
        obj = getattr(candidate, "obj", None)
        score = getattr(candidate, "score_raw", 0.0)
        graph = getattr(candidate, "graph", "")
    if subject in (None, "") or relation in (None, "") or obj in (None, ""):
        return None
    return L2Relation(subject, relation, obj, score, graph)


#: 关系名 → 给模型看的说明（不直译语义，只提示关系的方向）。
#: 未登记的关系名原样给模型——模型自己能读懂英文关系词，不需要我们编。
def render_l2_for_prompt(summary, *, max_relations=8):
    """L2 摘要 → L3 提示词里的紧凑结构段（2026-11-14 改版）。

    旧版是两段散文：对象计数段与提示词里已注入的检测事实（"已知检测
    到的对象：…"）重复，关系段是逐条长句——都是**追加的散文**。现在只
    给一段紧凑三元组：``标签#编号-关系-标签#编号``，标签来自 L1 检测、
    编号即跟踪身份；"未校准、可否定"的声明保留（L2 是减负材料，不是
    结论）。跑成功但没有关系时返回空串——对象事实由调用方注入，不在
    这里重复，也不给模型塞"没有关系"的空段。

    返回空串同样覆盖"L2 被跳过"（调用方据此在提示词里说明 L2 缺失）。
    """
    if summary is None or not summary.used:
        return ""
    relations = list(summary.relations or ())[:max_relations]
    import json
    parts = []
    if relations:
        triples = [[item.subject, item.relation, item.obj]
                   for item in relations]
        parts.append("关系初判（未校准、可否定）：" + json.dumps(
            {"relations": triples}, ensure_ascii=False,
            separators=(",", ":")))
    # 能力缺口必须交给 L3：这些对象的关系**没算过**，不是"算过且没有"。
    # 不写清楚，L3 会把"没算"当成"无关系"来陈述。
    scope = getattr(summary, "scope", None)
    if isinstance(scope, dict) and scope.get("svg_structure"):
        from .l2_unlimited_svg import summarize_svg_for_prompt
        svg_text = summarize_svg_for_prompt(scope["svg_structure"])
        if svg_text:
            parts.append(svg_text)
    if isinstance(scope, dict) and scope.get("partial"):
        kinds = "、".join(scope.get("unsupported_kinds") or ()) or "其他对象"
        parts.append("注意：%s 的关系未计算（本模型只支持人物关系）" % (kinds,))
    return "；".join(parts)
