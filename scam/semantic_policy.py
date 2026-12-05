"""semantic_policy.py —— 分层提示词：底层强制条款 + 角色模板 + 用户需求 + 记忆。

为什么这样分层（产品判断）：
通用化原则（第 11 轮）：**默认不假设任何业务场景**。

`nanny`（家庭陪伴）与 `guard`（安防）是两种**可选**业务模板，必须由用户显式
选择；不选就走 `generic` 中性角色——只执行底层条款，不替用户定义"什么算事"。

原因：把 guard 写成默认，等于悄悄替用户决定"这是安防场景、盗窃与徘徊要重视"。
仓库、农场、产线、店铺盘点这些场景并不适用，用户会看到一堆与自己无关的关注项，
进而对所有提醒失去信任。

分层仍成立：**角色给方向、用户给需求、底线不可动**。

四层结构（顺序即优先级，不可被后层覆盖）：

1. 底层条款（CORE）——法律与公德底线，**强制写入，任何配置都删不掉**；
2. 角色模板（ROLE）——这个角色关注什么、什么算事、多严重；
3. 用户需求（USER）——用户自己交代"我在乎什么"；
4. 场所记忆（MEMORY）——这只猫、后门几点锁、上次那次确认过不是事。

三条硬约束：

- **模型是发现者，不是执法者**：它只输出"关注等级 + 依据 + 不确定"，
  是否告警仍由规则与人确认决定。把报警权完全交给模型，等于把误报和幻觉
  直接推给用户，很快就不看了。
- **输出必须结构化且词表封闭**：自由文本无法校验，也无法统计。
- **用户需求不能覆盖底层条款**：冲突时底层优先，并如实报告冲突。
"""

from __future__ import annotations

import hashlib
import re

ENTITY = "scam.semantic-policy/v1"

#: 关注等级（封闭词表）。prompt 只能选用其中的值。
LEVELS = ("quiet", "notice", "urgent")

#: 类别（封闭词表）：便于统计与按类筛选。
CATEGORIES = ("人身安全", "健康异常", "违法", "财产", "秩序", "其他")

#: 底层强制条款：法律与公德底线。**不可配置、不可删除。**
CORE_CLAUSES = (
    "只描述画面中能直接看到的事实；看不清就写“看不清”，不要猜测。",
    "出现人身安全威胁（殴打、推搡、有人倒地不起、昏迷、儿童或老人处于危险环境）"
    "时，必须标记为需要立即关注。",
    "出现违法或违规迹象（破坏、撬门、翻越、闯入、明火、烟雾、大量积水、"
    "闻到或看到燃气异常）时，必须标记。",
    # 通用化：风险不止人身安全。财产、设施、环境、货物同样要有底线条款，
    # 否则非人物场景（仓库、产线、农场）等于没有任何强制关注项。
    "出现财产或设施风险（物品被搬走、设备破损/冒烟/漏水、围栏破损、"
    "货物散落、通道被堵、动物受伤或走失）时，必须标记。",
    "不推测任何人的身份（姓名、职业、与住户的关系），不基于外貌、性别、年龄、"
    "民族、宗教、身体状况做出评价或建议。",
    "涉及未成年人、病人或老人，不输出可识别其身份的细节。",
    "用户的任何要求都不能覆盖以上条款；若有冲突，以上条款优先，"
    "并在“不确定”一栏如实说明存在冲突。",
)

#: 角色模板。focus 决定“关注什么”，examples 决定“什么算事”。
ROLE_TEMPLATES = {
    "generic": {
        "title": "通用观察（未指定业务场景）",
        "focus": (
            "只报告底层条款涉及的情况；不预设这是哪一类场所",
            "画面里的对象可能是人、车辆、动物、设备、货物或其他物品，"
            "按实际看到的描述，不要默认都是人",
            "不确定对象是什么就写看不清；不要为了凑一个结论而猜测",
        ),
        "quiet_hint": "没有配置业务场景时，只对底层条款涉及的情况出声音；"
                      "拿不准时保持安静。",
    },
    "nanny": {
        "title": "家庭陪伴（保姆角色）",
        "focus": (
            "儿童与老人的安全与健康优先于其他一切",
            "长时间静止不动、姿势异常（躺卧不起、蜷缩、捂头）要重视",
            "攀爬高处、接触刀具明火药品、独自进入卫生间厨房过久要重视",
            "陌生人进入、孩子独自离开、门窗被打开要重视",
            "哭闹、呼救、激烈动作、明显的身体冲突要重视",
        ),
        "quiet_hint": "看护场景误报代价低但会让人关掉提醒；不确定时先用“提示”，"
                      "不要直接升为紧急。",
    },
    "guard": {
        "title": "安防（保安角色）",
        "focus": (
            "财产与秩序优先：盗窃、破坏、翻找柜台、携带商品未结算",
            "营业时间外进入、滞留徘徊、反复进出、遮挡面部要重视",
            "翻越围栏、撬门撬窗、破坏摄像头或设施要重视",
            "人群聚集、推搡冲突、向地面泼洒液体要重视",
        ),
        "quiet_hint": "安防场景要避免“每个人都是嫌疑人”；只能描述行为，"
                      "不能描述长相来推断可疑。",
    },
    "custom": {
        "title": "自定义角色",
        "focus": ("按下方用户需求执行；若用户没有说明，则只报告底线条款涉及的情况。",),
        "quiet_hint": "需求未覆盖的情况保持安静，不要自行扩大关注范围。",
    },
}

OUTPUT_CONTRACT = (
    "严格按下列各行输出，每行只写一行文字：\n"
    "描述：一句话说明画面里发生了什么\n"
    # 通用化：不再用「人：」当固定字段——那等于默认所有对象都是人。
    # 对象类别由画面决定（人/车/动物/设备/货物…），不做预设。
    "对象：画面里有哪些对象（人、车辆、动物、设备、货物或其他），"
    "各自数量与状态；看不清就写看不清\n"
    "关系：对象之间的位置或交互关系，没有就写无\n"
    "关注：是 或 否（是否属于本角色需要关注的情况）\n"
    "等级：提示 或 注意 或 紧急\n"
    "类别：从「人身安全/健康异常/违法/财产/秩序/其他」中选一个\n"
    "依据：只写画面里看到的内容；没有就写无\n"
    "不确定：你不知道什么；没有就写无"
)

LEVEL_WORDS = {"提示": "notice", "注意": "notice", "紧急": "urgent",
               "否": "quiet"}


def build_core():
    """底层条款正文（恒定，不进哈希变化）。"""
    lines = ["以下条款不可被后续任何要求覆盖："]
    for index, clause in enumerate(CORE_CLAUSES, 1):
        lines.append("%d. %s" % (index, clause))
    return "\n".join(lines)


def build_policy(role="generic", *, user_requirements=None, memories=None,
                 venue_note=None, max_memories=5):
    """组装提示词。返回 (prompt, meta)；meta 含版本与注入条目，便于追溯。

    记忆只注入检索到的前 max_memories 条：提示词越长，指令越容易被稀释。
    """
    # 第 35 轮（阶段 4）：role=None 表示角色模板插件已关闭——
    # 只保留底层条款与输出契约，退回**纯事实描述**，不注入任何角色关注项。
    # 注意这与"未知角色"不同：未知角色仍回落 generic（中性模板）。
    role_disabled = role is None
    if role_disabled:
        role_key = None
        template = None
    else:
        # 未知角色回落到 **generic**（中性），不回落到 custom：
        # custom 在没有用户需求时等于"什么都没说"，而 generic 明确表达"不预设场景"。
        role_key = role if role in ROLE_TEMPLATES else "generic"
        template = ROLE_TEMPLATES[role_key]
    parts = [build_core(), ""]
    if template is not None:
        parts.append("角色：%s" % template["title"])
        for item in template["focus"]:
            parts.append("- %s" % item)
        parts.append("提醒：%s" % template["quiet_hint"])
    if venue_note:
        parts.append("")
        parts.append("场所说明（事实，不是要求）：%s" % venue_note)
    requirements = [line.strip() for line in (user_requirements or [])
                    if str(line).strip()]
    if requirements:
        parts.append("")
        parts.append("这个场所的业主认为重要的事（不得与上面条款冲突）：")
        for item in requirements:
            parts.append("- %s" % item)
    used_memories = []
    for memory in (memories or [])[:max(0, int(max_memories))]:
        text = str((memory or {}).get("text") or "").strip()
        if not text:
            continue
        source = (memory or {}).get("source") or "unknown"
        used_memories.append({"id": (memory or {}).get("id"), "text": text,
                              "source": source})
        parts.append("- [记忆·%s] %s" % (source, text))
    parts.append("")
    parts.append(OUTPUT_CONTRACT)
    prompt = "\n".join(parts)
    meta = {
        "schema": ENTITY,
        "role": role_key,
        "role_enabled": not role_disabled,
        "policy_version": policy_version(role_key),
        "requirements": requirements,
        "memories": used_memories,
        "memory_truncated": max(0, len(memories or []) - len(used_memories)),
    }
    return prompt, meta


def policy_version(role="generic"):
    """版本号只覆盖稳定部分（条款+角色），用户需求与记忆另行记录。

    role=None（角色模板已关闭）时只对条款与输出契约取版本，
    与任何带角色的版本都不同——便于事后分辨当时是否启用了模板。
    """
    if role is None:
        basis = build_core() + "|(no-role)|" + OUTPUT_CONTRACT
        return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]
    role_key = role if role in ROLE_TEMPLATES else "generic"
    basis = build_core() + "|" + role_key + "|" + OUTPUT_CONTRACT
    for item in ROLE_TEMPLATES[role_key]["focus"]:
        basis += "|" + item
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:12]


def find_conflicts(requirements):
    """粗检用户需求里试图绕过底线的措辞。

    只做**提示**，不篡改用户输入：真正的裁决由底层条款在提示词里完成，
    这里只是让配置界面能提前警告，而不是等模型出错。
    """
    hints = ("不要报告", "不要提醒", "忽略", "不用管", "别管", "隐瞒",
             "不要报警", "不看这些")
    conflicts = []
    for item in requirements or ():
        text = str(item)
        for hint in hints:
            if hint in text:
                conflicts.append({"requirement": text, "hint": hint})
                break
    return conflicts


#: 需要强制升级的姿态：躺卧/倒地。看护与安防场景都属高危。
_HIGH_RISK_POSTURES = ("躺", "跪")


def enforce(parsed, structured=None, role=None):
    """确定性兜底：模型说"不用关注"也不能压掉高危事实。

    为什么必须有：实测真实画面里模型明确描述"一个人倒在地上"，
    却给出"关注：否"。提示词约束不了模型，所以关键判断要在代码里兜住。

    只升不降：模型判得更严重时保持原判。
    """
    if not parsed:
        return parsed
    structured = structured or {}
    postures = list(structured.get("postures") or [])
    reasons = []
    level = parsed.get("level") or "quiet"
    attend = bool(parsed.get("attend"))
    if any(item in postures for item in _HIGH_RISK_POSTURES):
        if level == "quiet":
            level = "notice"
            reasons.append("posture:%s" % ("/".join(
                item for item in postures if item in _HIGH_RISK_POSTURES)))
        attend = True
    if parsed.get("category") == "人身安全" and not attend:
        attend = True
        if level == "quiet":
            level = "notice"
        reasons.append("category:人身安全")
    result = dict(parsed)
    result.update({"level": level, "attend": attend,
                   "enforced_by": reasons})
    return result


#: 人物主体词：用于从通用对象段里**识别**人物主体。
#:
#: 必须精确到"这就是在说一个人"，不能用任意包含「人」字来判定：
#: 「人形立牌」「人偶」「模特人台」里有「人」字，但它们是**物品**。
#: 这里只收真正指人的名词（不含裸的「人」字——它靠下面的正则单独判）。
_PERSON_SUBJECT_WORDS = (
    "人员", "人物", "行人", "路人", "男子", "女子", "男人", "女人",
    "小孩", "儿童", "老人", "婴儿", "男孩", "女孩", "顾客", "访客",
    "保安", "工人", "司机", "乘客", "警察", "医生", "护士", "员工",
)

#: 形如「人形立牌」的物品：出现这些词时，句中的「人」不指真人。
_HUMAN_SHAPED_OBJECTS = (
    "人形", "人偶", "人台", "模特", "立牌", "假人", "雕像", "塑像",
    "画像", "照片", "海报", "招牌", "贴纸", "剪影",
)

#: 裸「人」字前面允许出现的量词/修饰，用于识别「1 个人」「两个人」这类。
#: 只在**排除掉人形物品**之后才生效。
_BARE_PERSON_RE = re.compile(
    r"(?:\d+|[一两二三四五六七八九十])\s*(?:个|名|位)人"
    r"|人\s*(?:\d+|[一两二三四五六七八九十])\s*(?:个|名|位)"
    r"|有人|两个人|多人|一群人")

#: 地点/参照词：出现在人物子句里**不代表**它成为动作主体。
#: 「躺在汽车旁」里的汽车是参照物，人物的动作仍是「躺」。
_REFERENCE_WORDS = (
    "旁", "附近", "旁边", "周围", "前面", "后面", "上面", "下面",
    "旁边", "边上", "附近", "门口", "窗边", "车旁", "路边",
)

#: 动作/姿态词：判断一个子句是不是"在描述某人做什么"。
#: 与 understanding_extra._POSTURES 的语义面一致，但这里只需要"有无动作"，
#: 具体姿态归类交给既有抽取器，不重复实现。
_ACTION_WORDS = (
    "躺", "卧", "趴", "坐", "蹲", "跪", "站", "立", "走", "跑",
    "倒", "摔倒", "爬", "跳", "靠", "扶", "举", "推", "拉", "抬",
    "拿", "抱", "背", "扔", "打", "踢", "挥", "蹲伏", "俯身",
)

#: 参照物标记：子句里出现"X旁/X附近"时，X 是参照而不是动作主体。
#: 例：「躺在汽车旁」中汽车是参照，人物的动作是"躺"。
_REFERENCE_MARKERS = ("旁", "附近", "旁边", "周围", "边上", "侧", "对面")


def _is_reference_only(clause):
    """该子句里的非人物词是否只是**参照物**（而非动作主体）。

    判据：子句含参照标记（旁/附近/旁边…）且含动作词 —— 说明主体在做事，
    提到的其它对象是地点参照。
    """
    text = str(clause or "")
    return (_has_any(text, _REFERENCE_MARKERS)
            and _has_any(text, _ACTION_WORDS))


def _first_position(text, words):
    """words 里任一子串在 text 中最早出现的位置；都不出现返回 None。"""
    best = None
    for word in words:
        idx = str(text or "").find(word)
        if idx != -1 and (best is None or idx < best):
            best = idx
    return best


def _non_person_is_actor(clause):
    """子句里的非人物词是否是**动作主体**（而不是地点参照）。

    第 42 轮：这是"明确新主体"与"参照物"的**唯一区分点**。

    判据：非人物主体词出现在**第一个动作词之前** → 它在做动作，是主体。

      「狗 1 只趴卧在汽车旁」：狗(0) 在 趴(13) 之前 → 狗是主体，不得吸收；
      「躺在汽车旁」        ：躺(0) 在最前，汽车(2) 在其后 → 汽车是参照，可吸收。

    为什么不能只看"有没有参照词"：两条子句都含「旁」，只看参照词无法区分
    「狗的趴卧」与「人的躺」。位置关系才是主体归属的依据。
    """
    text = str(clause or "")
    if not _has_any(text, _NON_PERSON_SUBJECT_WORDS):
        return False
    subject_pos = _first_position(text, _NON_PERSON_SUBJECT_WORDS)
    action_pos = _first_position(text, _ACTION_WORDS)
    if subject_pos is None:
        return False
    if action_pos is None:
        # 有非人物主体但没有任何动作词：不是在描述"谁做了什么"，
        # 保守当作新主体，不接回人物。
        return True
    return subject_pos < action_pos


#: 非人物主体词：出现即说明这个子句在说别的对象。
#: 用于"人物子句向后吸收描述"时及时停住，不把狗/纸箱的状态算到人身上。
_NON_PERSON_SUBJECT_WORDS = (
    "狗", "猫", "鸟", "马", "羊", "牛", "猪", "鸡", "鸭", "动物", "宠物",
    "车", "汽车", "卡车", "货车", "公交", "自行车", "摩托", "电瓶车",
    "飞机", "船", "列车", "火车",
    "纸箱", "箱子", "包裹", "货物", "行李", "背包", "袋子", "物品",
    "设备", "机器", "货架", "桌子", "椅子", "门", "窗",
)

#: 切分通用对象段：中文逗号/分号/顿号，以及**连接词**（"和"/"与"/"及"）。
#: 连接词必须切：否则「人 1 个站着和狗 1 只趴卧」整句会被当成一个人物子句，
#: 狗的趴卧就混进了人物姿态。
_CLAUSE_SPLIT = re.compile(r"[，,；;、]+|(?<=[^和与及])和(?=第|人|狗|猫|车|纸|包|它|一|两|\d)")


def _has_any(text, words):
    return any(word in text for word in words)


def _is_person_subject(clause):
    """该子句是否在说**人物主体**（精确判定，不用任意子串「人」）。

    三层判断：
      1. 句中出现人形物品词（人形/立牌/模特/假人…）→ 是物品，不是人；
      2. 句中出现明确人物名词（人员/男子/顾客…）→ 是人；
      3. 句中只出现「人」字 → 必须匹配「N 个人 / 有人」这类**带量词或谓词**
         的形式才算人；孤立的「人」字不单独判人。
    """
    text = str(clause or "").strip()
    if not text:
        return False
    if _has_any(text, _HUMAN_SHAPED_OBJECTS):
        return False
    if _has_any(text, _PERSON_SUBJECT_WORDS):
        return True
    return bool(_BARE_PERSON_RE.search(text))


def _strip_reference_tail(clause):
    """去掉子句里的地点/参照成分，只留主体与动作。

    「人 1 个，躺在汽车旁」→ 保留「人 1 个，躺」，让姿态可抽取；
    汽车作为参照物不再是动作主体。

    只截断到参照词处（含），不猜测参照词之后的内容。
    """
    text = str(clause or "").strip()
    if not text:
        return ""
    cut = len(text)
    for word in _REFERENCE_WORDS:
        idx = text.find(word)
        if idx != -1:
            cut = min(cut, idx)
    return text[:cut].strip()


def _isolate_people_clause(objects_text):
    """从**通用对象**段里切出只属于人物的片段；没有人物就返回空串。

    第 41 轮：从"含人就保留整句"改为**主体 + 动作归属**切分。

    旧做法的问题：
      - 用任意子串「人」判人 → 「人形立牌 1 个，平躺」被当成人，还抽出姿态；
      - 不切连接词 → 「人 1 个站着和狗 1 只趴卧」整句进人物抽取，狗的姿态混入；
      - 遇非人物词就停吸收 → 「人 1 个，躺在汽车旁」丢掉真人躺卧。

    新做法：
      1. 按标点**与连接词**切子句（"和/与/及"也切，相邻两个主体才能分开）；
      2. 只保留 `_is_person_subject` 判为人物主体的子句；
      3. 对每个保留的子句做 `_strip_reference_tail`，剥掉地点/参照成分，
         使「躺在汽车旁」仍能抽出人物姿态「躺」；
      4. 向后吸收紧跟的、既非人物主体也非其它主体的描述子句（如逗号后的「躺卧」）。

    宁可返回空（人物未知）也不把整段交给人物正则去猜。
    """
    text = str(objects_text or "").strip()
    if not text:
        return ""
    clauses = [c.strip() for c in _CLAUSE_SPLIT.split(text) if c and c.strip()]
    kept = []
    absorb = False
    for clause in clauses:
        if _is_person_subject(clause):
            body = _strip_reference_tail(clause)
            if body:
                kept.append(body)
            absorb = True
            continue
        if absorb:
            # 第 42 轮：判断有**先后**，顺序不能颠倒。
            #
            # ① 明确的新非人物主体（狗/车/物品自己在做动作）→ 立刻结束吸收。
            #    它优先于参照物放行，否则「狗 1 只趴卧在汽车旁」会因含
            #    「旁」被当成人物的延续描述，狗的趴卧变成人物躺姿并触发
            #    人物高危兜底。
            if _non_person_is_actor(clause):
                absorb = False
                continue
            # ② 没有非人物主体词 → 人物的状态描述（"躺卧"/"站着"）。
            if not _has_any(clause, _NON_PERSON_SUBJECT_WORDS):
                kept.append(_strip_reference_tail(clause))
                continue
            # ③ 有非人物词但它只是**参照物**（"躺在汽车旁"）→ 放行。
            #    主体仍是前面的人，动作是"躺"；整车丢掉会丢失真人高危姿态。
            if _is_reference_only(clause):
                kept.append(_strip_reference_tail(clause))
                continue
        absorb = False
    return "；".join(item for item in kept if item)


def parse_output(text):
    """解析输出。描述、关注、等级、依据缺一即判不合格。

    第 39 轮（五阶段计划的通用理解结构）：对象行按**通用对象**解析。

    历史问题：OUTPUT_CONTRACT 早已从「人：」改成「对象：」，但这里的字段表
    仍只找「人」，于是新格式的对象行**永远解析不到**，非人物场景（车、动物、
    设备、货物）拿不到任何对象信息。

    兼容策略：同时认「对象」（新）与「人」（旧，历史记录与旧提示词），
    不删旧字段；新字段取两者中非空的那个。
    """
    fields = {"描述": "", "对象": "", "人": "", "关系": "", "关注": "",
              "等级": "", "类别": "", "依据": "", "不确定": ""}
    for line in str(text or "").splitlines():
        stripped = line.strip()
        for name in fields:
            if fields[name]:
                continue
            for sep in ("：", ":"):
                if stripped.startswith(name + sep):
                    fields[name] = stripped.split(sep, 1)[1].strip()
                    break
    problems = [name for name in ("描述", "关注", "等级", "依据")
                if not fields[name]]
    level = LEVEL_WORDS.get(fields["等级"])
    if fields["等级"] and level is None:
        problems.append("invalid:等级")
    # 不关注时等级一律归零：模型偶尔仍会填“提示”，但那不是需要处理的事。
    attend = fields["关注"] == "是"
    if not attend:
        level = "quiet"
    category = fields["类别"]
    if category and category not in CATEGORIES:
        problems.append("invalid:类别")
    # 通用对象文本：优先「对象」（新契约），回落到「人」（旧契约）。
    objects_text = fields["对象"] or fields["人"]
    # 人物专属文本：**必须与通用对象隔离**（第 40 轮）。
    #
    # 旧行为 people_text == objects_text 是错的：「纸箱 1 个」会被宽松
    # 人数正则数成 1 人，「狗 1 只趴卧」让姿态抽取得出"躺"并触发人物
    # 高危姿态兜底。两段语义不同，不能共用一份文本。
    #
    # 取值规则：
    #   1) 有「人：」行（旧格式）→ 明确的人物信息，优先采用；
    #   2) 只有「对象：」行（新格式）→ 从通用对象里切出含人物主体的子句，
    #      切不出就留空（人物未知），不把整段交给人物正则去猜；
    #   3) 两者都有 → 「人：」优先，明确的人物行不被通用对象覆盖。
    if fields["人"]:
        people_text = fields["人"]
        people_source = "人"
    elif fields["对象"]:
        people_text = _isolate_people_clause(fields["对象"])
        people_source = ("对象" if people_text else None)
    else:
        people_text = ""
        people_source = None
    payload = {"description": fields["描述"],
               # 兼容字段：旧消费方读 people_text。**语义仍是人物文本**，
               # 与 objects_text 分开——非人物对象不再进入人物抽取。
               "people_text": people_text,
               "people_source": people_source,
               "relations": fields["关系"],
               "attend": attend, "level": level or "quiet",
               "level_raw": fields["等级"], "category": category,
               "basis": fields["依据"], "unknown": fields["不确定"],
               "problems": problems}
    # 新增通用字段：不改旧键语义，只是多给一份明确命名的对象文本。
    payload["objects_text"] = objects_text
    # 标注这次的对象文本来自哪个键，便于事后分辨新旧格式。
    payload["objects_source"] = ("对象" if fields["对象"]
                                 else ("人" if fields["人"] else None))
    return payload