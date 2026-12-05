"""experience.py —— 经验层：把人工确认沉淀成可复用判断，但收紧复用条件。

问题：已有习惯化缓存会把“人工确认过的描述”按场景键复用。但键里的变化网格
恒为空（实测 motion_grid_signature([]) 永远返回 "empty"），于是同一相机、
相似场景下的**不同事件**可能命中同一条结论——这是最危险的错误复用。

本模块不替换既有缓存，而是在它之上加三件事：

1. **收紧键**：把事件的事实指纹（类别 + 人数 + 姿态 + 关系摘要）纳入键，
   使“同一场景里的不同情形”不再共享结论；
2. **复用前核对**：命中后仍要求当前事实与记录时的事实一致，不一致就放弃复用；
3. **记录复用**：每次命中累加计数，复用次数过多会被标记出来供人复核。
"""

from __future__ import annotations

import hashlib
import json

ENTITY = "scam.experience/v1"


def _digest(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:32]


def fact_signature(structured=None, object_facts=None):
    """事件的事实指纹：类别、人数、姿态、关系摘要。

    只取**稳定且可复现**的字段：描述原文不进签名（换个说法就变），
    但结构化的关键事实进——这正是"同一场景不同情形"的分界。
    """
    structured = structured or {}
    classes = sorted({str(item).split("×")[0]
                      for item in (object_facts or ())
                      if isinstance(item, str) and str(item).strip()})
    postures = sorted({str(item) for item in (structured.get("postures") or ())})
    payload = {
        "classes": classes,
        "people": structured.get("people_count"),
        "postures": postures,
        "relations": str(structured.get("relations") or "").strip()[:80],
    }
    return _digest(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def experience_key(*, camera_id, baseline_hash, model_ref, structured=None,
                   object_facts=None):
    """经验键：相机 + 场景基线 + 模型 + 事实指纹。任一缺失返回 None（不猜）。"""
    if not camera_id or not baseline_hash or not model_ref:
        return None
    signature = fact_signature(structured, object_facts)
    if not signature:
        return None
    return _digest("|".join([str(camera_id), str(baseline_hash),
                             str(model_ref), signature]))


def can_reuse(entry, *, structured=None, object_facts=None,
              signature=None):
    """命中后再次核对事实指纹；不一致就不复用。

    signature 优先：调用方可能只有事实指纹而没有结构化字典。
    """
    if not entry:
        return False
    expected = (entry or {}).get("fact_signature")
    if not expected:
        return False
    actual = signature or fact_signature(structured, object_facts)
    return bool(actual) and expected == actual


def build_entry(*, text, structured=None, object_facts=None, model_ref=None,
                confirmed_by="human", now=None):
    """构造一条经验条目（尚未入库）。"""
    import time

    return {
        "schema": ENTITY,
        "text": str(text or "").strip(),
        "fact_signature": fact_signature(structured, object_facts),
        "model_ref": model_ref,
        "confirmed_by": confirmed_by or "human",
        "confirmed_at": float(now if now is not None else time.time()),
        "reuse_count": 0,
    }


def record_reuse(entry):
    """记录一次复用；返回累计次数。"""
    entry["reuse_count"] = int(entry.get("reuse_count") or 0) + 1
    return entry["reuse_count"]


def needs_review(entry, *, threshold=20):
    """复用次数过多说明可能被过度泛化，应请人复核。"""
    return int((entry or {}).get("reuse_count") or 0) >= int(threshold)
