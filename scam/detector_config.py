"""相机检测权重/类别配置的校验与提示（第 46 轮新增）。

为什么不内联在 build_initial_venue 里：新增与编辑两条路径都要用同一套校验
（否则"新增时拒绝、编辑时放行"就是新的静默错配来源），且提示文案要能被
界面复用，避免两处各写一遍。

设计边界：
  - 只做**校验与提示**：不替用户选类别、不自动换权重、不自动下载。
  - 类别留空 = 沿用该权重的全部支持类别（由 detector_weights 决定）；
    显式给出时必须是该权重支持集内的类别。
"""

from __future__ import annotations

from .detector_weights import (resolve_weight_profile,
                               validate_detector_classes)


def is_generic_weight(model_path):
    """该权重是否支持多类别（即"通用检测"候选）。

    未知名/无法解析时返回 False —— 不认识的权重不能宣称通用。
    """
    try:
        profile = resolve_weight_profile(model_path)
    except ValueError:
        return False
    return len(profile.get("classes") or ()) > 1


def supported_classes(model_path):
    """该权重支持的全部类别；未知名返回空列表。"""
    try:
        profile = resolve_weight_profile(model_path)
    except ValueError:
        return []
    return list(profile.get("classes") or ())


def is_known_weight(model_path):
    """该路径是否对应一个**已建档**的权重（能解析出能力声明）。"""
    try:
        resolve_weight_profile(model_path)
    except ValueError:
        return False
    return True


def normalize_classes(model_path, classes):
    """把用户给的选择规整为最终类别列表；非法则抛 ValueError。

    规则：
      - classes 为 None/空 → 返回该权重的**全部**支持类别；
      - 显式给出 → 必须非空、去重、都在支持集内，保留用户顺序。
      - **未建档的权重不做类别校验**：向导只负责清洗与保存，
        运行时由 detector_factory.load_detector 明确拒绝（不猜、
        不在向导阶段把"路径写对但文件还没放"误报成类别错）。
    """
    supported = supported_classes(model_path)
    if not supported:
        # 未建档：原样保留用户给出的类别（或出厂默认 person），不校验。
        values = list(classes) if classes else ["person"]
        normalized = []
        for item in values:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("检测类别必须是非空字符串")
            name = item.strip().lower()
            if name not in normalized:
                normalized.append(name)
        return normalized
    values = list(classes) if classes else list(supported)
    normalized = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("检测类别必须是非空字符串")
        name = item.strip().lower()
        if name not in normalized:
            normalized.append(name)
    problems = validate_detector_classes(model_path=model_path,
                                         classes=normalized)
    if problems:
        raise ValueError("；".join(problems))
    return normalized


def describe_scope(model_path, classes):
    """能力说明：如实区分"仅检测人物"与"通用检测"。

    关键：**不能仅凭权重名称宣称已启用通用检测**。通用权重只选 person 时，
    实际能力就是只检测人物。这里按最终类别判定，不看权重名。
    """
    try:
        profile = resolve_weight_profile(model_path)
    except ValueError:
        return {"known": False,
                "message": "模型尚未验证：无法确定它能检测什么；"                           "放置/确认模型并重启值守后再确认。"}
    weight_classes = list(profile.get("classes") or ())
    chosen = list(classes or weight_classes)
    generic_weight = len(weight_classes) > 1
    only_person = len(chosen) == 1 and str(chosen[0]).lower() == "person"
    if only_person:
        message = "仅检测人物：当前类别只有 person。"
        if generic_weight:
            message += ("该权重本身支持 %d 类，但本次只选了 person，"
                        "因此不会检测其他对象。" % len(weight_classes))
    else:
        shown = "、".join(str(c) for c in chosen[:6])
        if len(chosen) > 6:
            shown += "…"
        message = "通用检测：检测 %d 类（%s）。" % (len(chosen), shown)
    return {"known": True, "generic_weight": generic_weight,
            "only_person": only_person, "classes": chosen,
            "weight_classes": weight_classes, "message": message}


#: L2 能力边界提示（与 relsgg 适配器能力声明一致，供界面复用）。
L2_SCOPE_NOTICE = (
    "对象之间的关系目前只分析人物：非人物对象仍会被识别并写进描述，"
    "但它们之间的关系不会被判断。"
)



def verify_after_save(model_path, classes):
    """保存后的运行可用性判定：返回 {ready, state, message, issue}。

    为什么要和"保存成功"分开：用户可以先填路径、后放模型（这是允许的），
    但界面**不能**因此显示"检测已就绪"。这里给出三态：
      ready      —— 现在就能加载并检测
      unverified —— 配置已保存，模型尚未验证（文件不在/未建档）
      invalid    —— 已知权重与类别不兼容（这种应在保存前就被拒绝）
    """
    from .detector_factory import plan_detector
    plan = plan_detector(model_path, classes=classes)
    if plan.ok:
        return {"ready": True, "state": "ready",
                "message": "检测已就绪：模型可加载，将按所选类别检测。",
                "issue": None}
    if plan.issue in ("detector_missing", "detector_unknown_weight"):
        return {"ready": False, "state": "unverified",
                "message": ("配置已保存，模型尚未验证：%s。"
                            "放入模型并重启值守后才会开始检测。"
                            % (plan.detail or "模型未就绪")),
                "issue": plan.issue}
    return {"ready": False, "state": "invalid",
            "message": "配置不可用：%s" % (plan.detail or "模型加载失败"),
            "issue": plan.issue}


def render_scope_for_ui(model_path, classes):
    """给界面的一段能力说明（范围 + 关系分析限制），不含内部术语。

    与 describe_scope 同源，但拼成用户能直接读的一整段：
      - 只选 person（哪怕用的是通用权重）→ 明确"仍只检测人物"；
      - 选了非人物类别 → 说明关系分析目前只覆盖人物，非人物检测事实仍保留。
    """
    info = describe_scope(model_path, classes)
    parts = [info["message"]]
    chosen = [str(c).lower() for c in (info.get("classes") or ())]
    if chosen and chosen != ["person"]:
        parts.append(L2_SCOPE_NOTICE)
    return " ".join(parts)
