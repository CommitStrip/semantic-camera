"""l4_continuity.py —— 相邻事件的连续性判断（L4 归并：规则特征 + 纯文本模型复核）。

同一摄像头上前后两条事件是否属于"同一个连续事件"，不再靠固定时间窗，
而是看两段理解结果：主体是否一致、是否出现离开/新主体等转折信号、
描述是否在讲同一件事。规则能下结论就直接下；拿不准时交给当前理解模型
做一次**只传文字、不传图**的极速复核；模型不可用再按保守规则回退。

结论写进事件 payload 的 ``episode`` 键：
    {"prev_id": 上一条事件, "same_as_prev": bool, "reason": 人读理由,
     "judge": "rule" | "model" | "rule_fallback" | "rule_backfill",
     "gap_s": 两段间隔秒数}
界面只把 ``same_as_prev`` 为真、且 ``prev_id`` 正好是相邻上一条的事件折叠在一起，
不做传递性的编号推导——上一条事后被改判也不会让整串编号失效。
"""

from __future__ import annotations

import json
import re
import time

#: 相邻事件归并模式：auto（规则+纯文字复核）/ rule（仅规则）/ off（不合并）。
MERGE_MODES = ("auto", "rule", "off")
#: 两段事件间隔超过这个秒数一律视为新事件（防止隔夜也被串成一条）。
HARD_GAP_CAP_S = 1800.0
#: 模型不可用时的保守回退：主体一致且间隔不超过这个秒数才算连续。
FALLBACK_GAP_S = 600.0
#: 描述相似度达到这个值（字二元组 Jaccard）且主体一致，规则直接判同一事件。
SIMILAR_THRESHOLD = 0.42

_SUBJECTS = {
    "person": ("人", "男子", "女子", "男性", "女性", "人物", "面部", "头部",
               "脸", "身影", "孩子", "老人", "行人", "他", "她"),
    "vehicle": ("车", "汽车", "轿车", "货车", "电动车", "自行车", "摩托"),
    "animal": ("猫", "狗", "宠物", "鸟", "动物"),
    "package": ("快递", "包裹", "纸箱", "箱子"),
}
_DEPARTURE_CUES = ("离开", "走出画面", "走出", "消失", "画面中无人", "没有人",
                   "无人", "空无一人", "已不在", "离去")
_NEW_SUBJECT_CUES = ("另一人", "另一名", "又一", "新出现", "另一个人", "第二个人")
_CONTINUE_CUES = ("仍", "继续", "依然", "还在", "持续", "同一", "依旧")

JUDGE_PROMPT = (
    "你是监控事件归并助手。判断同一摄像头前后两段事件描述，是否属于同一个连续事件"
    "（同一主体在同一场景里的持续活动，中间只是短暂停顿）。主体换了、人已离开后又来、"
    "或者场景状态明显变了，就算新事件。\n"
    "上一段（{gap}）：{prev}\n"
    "这一段：{cur}\n"
    "只输出 JSON：{{\"same\": true 或 false, \"reason\": \"不超过20字的理由\"}}"
)


def _subjects(text):
    found = set()
    for key, words in _SUBJECTS.items():
        if any(word in text for word in words):
            found.add(key)
    return found


def _has(text, cues):
    return any(cue in text for cue in cues)


def _bigrams(text):
    clean = re.sub(r"[\s，。、；：,.!！?？（）()「」\"'“”]+", "", text or "")
    return {clean[i:i + 2] for i in range(max(0, len(clean) - 1))}


def similarity(a, b):
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _gap_text(gap_s):
    if gap_s is None:
        return "间隔未知"
    if gap_s < 60:
        return "%d 秒前结束" % max(0, int(gap_s))
    return "%d 分钟前结束" % int(round(gap_s / 60.0))


def rule_judge(prev_text, cur_text, *, gap_s=None):
    """规则特征判断：返回 (verdict, reason)，verdict ∈ same/new/uncertain。"""
    if gap_s is not None and gap_s > HARD_GAP_CAP_S:
        return "new", "间隔太久，按新事件处理"
    prev = str(prev_text or "")
    cur = str(cur_text or "")
    if not prev.strip() or not cur.strip():
        return "uncertain", "缺少描述"
    if _has(prev, _DEPARTURE_CUES):
        return "new", "上一段主体已离开"
    if _has(cur, _NEW_SUBJECT_CUES):
        return "new", "出现了新的主体"
    ps, cs = _subjects(prev), _subjects(cur)
    if ps and cs and not (ps & cs):
        return "new", "主体不一致"
    if _has(cur, _DEPARTURE_CUES) and not (ps & cs):
        return "new", "画面主体已变化"
    sim = similarity(prev, cur)
    if sim >= SIMILAR_THRESHOLD and (not ps or not cs or ps & cs):
        return "same", "描述同一场景的持续活动"
    if (ps & cs) and _has(cur, _CONTINUE_CUES):
        return "same", "同一主体继续活动"
    return "uncertain", "需要进一步判断"


def fallback_judge(prev_text, cur_text, *, gap_s=None):
    """模型不可用时的保守回退。"""
    ps, cs = _subjects(str(prev_text or "")), _subjects(str(cur_text or ""))
    within = gap_s is None or gap_s <= FALLBACK_GAP_S
    if within and (ps & cs):
        return True, "同一主体、间隔较短"
    if within and not ps and not cs:
        return True, "同一场景的连续变化"
    return False, "无法确认是同一件事"


def parse_model_answer(text):
    """从模型输出里取 {same, reason}；取不到返回 None。"""
    if isinstance(text, dict):
        text = text.get("text") or ""
    raw = str(text or "").strip()
    if not raw:
        return None
    match = re.search(r"\{.*?\}", raw, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            same = data.get("same")
            if isinstance(same, str):
                same = same.strip().lower() in ("true", "是", "yes", "1")
            if isinstance(same, bool):
                reason = str(data.get("reason") or "").strip()[:40]
                return same, reason or ("同一连续事件" if same else "不是同一件事")
        except (TypeError, ValueError):
            pass
    low = raw.lower()
    if "\"same\": true" in low or low.startswith("true") or low.startswith("是"):
        return True, "同一连续事件"
    if "\"same\": false" in low or low.startswith("false") or low.startswith("否"):
        return False, "不是同一件事"
    return None


def judge(prev_text, cur_text, *, gap_s=None, text_judge=None):
    """完整判断：规则 → 模型文字复核 → 保守回退。返回 (same, reason, judge)。"""
    verdict, reason = rule_judge(prev_text, cur_text, gap_s=gap_s)
    if verdict == "same":
        return True, reason, "rule"
    if verdict == "new":
        return False, reason, "rule"
    if callable(text_judge) and str(prev_text or "").strip() and str(cur_text or "").strip():
        prompt = JUDGE_PROMPT.format(gap=_gap_text(gap_s),
                                     prev=str(prev_text).strip()[:400],
                                     cur=str(cur_text).strip()[:400])
        try:
            answer = parse_model_answer(text_judge(prompt))
        except Exception:  # noqa: BLE001
            answer = None
        if answer is not None:
            return answer[0], answer[1], "model"
    same, why = fallback_judge(prev_text, cur_text, gap_s=gap_s)
    return same, why, "rule_fallback"


# ---------------------------------------------------------------- 存储接线

def _loads(raw):
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def episode_of(store, event_id):
    row = store.conn.execute(
        "SELECT payload FROM events WHERE event_id=?", (event_id,)).fetchone()
    if row is None:
        return None
    ep = _loads(row["payload"]).get("episode")
    return ep if isinstance(ep, dict) else None


def _latest_text(store, event_id):
    try:
        versions = store.description_versions(event_id)
    except Exception:  # noqa: BLE001
        return ""
    if not versions:
        return ""
    try:
        return str(versions[-1]["text"] or "")
    except (KeyError, IndexError, TypeError):
        return ""


def _previous_event(store, camera_id, t_start, event_id):
    return store.conn.execute(
        "SELECT event_id, t_start, t_last, t_end FROM events"
        " WHERE camera_id=? AND (t_start<? OR (t_start=? AND event_id<?))"
        " ORDER BY t_start DESC, event_id DESC LIMIT 1",
        (camera_id, t_start, t_start, event_id)).fetchone()


def next_event_id(store, event_id):
    """同摄像头紧随其后的那条事件（它的判断可能在等本条描述）。"""
    row = store.conn.execute(
        "SELECT camera_id, t_start FROM events WHERE event_id=?",
        (event_id,)).fetchone()
    if row is None:
        return None
    nxt = store.conn.execute(
        "SELECT event_id FROM events WHERE camera_id=?"
        " AND (t_start>? OR (t_start=? AND event_id>?))"
        " ORDER BY t_start ASC, event_id ASC LIMIT 1",
        (row["camera_id"], row["t_start"], row["t_start"], event_id)).fetchone()
    return nxt["event_id"] if nxt is not None else None


def link_event(store, event_id, *, text_judge=None, persist=True,
               backfill=False, force=False, mode="auto"):
    """判断事件与同摄像头上一条事件的连续性并（可选）写入 payload。

    两段描述有一段还没出来时返回 ``{"judge": "pending"}`` 且不落库，
    留给后续描述版本或事后补判再判。
    """
    chosen_mode = str(mode or "auto").strip().lower()
    if chosen_mode == "off":
        return None
    effective_judge = (text_judge if chosen_mode == "auto" and not backfill
                       else None)
    if not force:
        existing = episode_of(store, event_id)
        if existing is not None and existing.get("judge") != "pending":
            return existing
    row = store.conn.execute(
        "SELECT event_id, camera_id, t_start FROM events WHERE event_id=?",
        (event_id,)).fetchone()
    if row is None:
        return None
    prev = _previous_event(store, row["camera_id"], row["t_start"], event_id)
    if prev is None:
        episode = {"prev_id": None, "same_as_prev": False,
                   "reason": "这一段是第一条", "judge": "rule", "gap_s": None,
                   "judged_at": time.time()}
        if persist:
            store.merge_event_payload(event_id, {"episode": episode})
        return episode
    prev_end = prev["t_end"] if prev["t_end"] is not None else prev["t_last"]
    try:
        gap_s = max(0.0, float(row["t_start"]) - float(prev_end))
    except (TypeError, ValueError):
        gap_s = None
    cur_text = _latest_text(store, event_id)
    prev_text = _latest_text(store, prev["event_id"])
    if (not cur_text or not prev_text) and not (gap_s is not None and gap_s > HARD_GAP_CAP_S):
        return {"prev_id": prev["event_id"], "same_as_prev": False,
                "reason": "等待描述", "judge": "pending", "gap_s": gap_s}
    same, reason, how = judge(prev_text, cur_text, gap_s=gap_s,
                              text_judge=effective_judge)
    if backfill and how != "rule":
        how = "rule_backfill"
    episode = {"prev_id": prev["event_id"], "same_as_prev": bool(same),
               "reason": reason, "judge": how,
               "gap_s": round(gap_s, 1) if gap_s is not None else None,
               "judged_at": time.time()}
    if persist:
        store.merge_event_payload(event_id, {"episode": episode})
    return episode
