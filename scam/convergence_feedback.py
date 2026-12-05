"""convergence_feedback.py —— 用户反馈学习（收敛链闭环第 7、8 步）。

目标：让人不用守着屏幕。用户把一次事件标成“误报”后，**以后相同情形**不再
推送打扰；给事件改了名，以后相同情形自动沿用这个名字。

不可退让的安全边界：

- 事件事实永远照常记录、照常显示；学习只影响“推不推送”和“要不要花模型钱”；
- 管理员规则升级（escalation）永不被静默——规则是确定性的，用户误报标记
  只针对“画面变化提醒”；
- “相同情形”判定保守：同相机 + 场景相近 + 变化区域重叠 + 没有出现误报时
  不存在的对象类别。事件进行中一旦检出新类别，立即恢复提醒（unquiet）；
- 学习可撤销：对来源事件再提交 ``misreport=False`` 即失效；且有有效期；
- 反馈只追加，不改写已有记录。

本模块只依赖 EventStore 的连接与 v10 两张表，不触碰旧库。
"""

from __future__ import annotations

import json
import time
import uuid

#: 学习有效期：场景会变，旧标记不能永久生效。
DEFAULT_TTL_S = 14 * 24 * 3600
#: 场景向量平均差阈值（16 级灰度量化后的平均绝对差）。
SCENE_DISTANCE_MAX = 1.25
#: 变化区域 Jaccard 下限（4×4 网格）。
REGION_OVERLAP_MIN = 0.4
#: 区域网格。
REGION_GRID = 4
#: 用于签名的“最近对象”时间窗：更早的检测不代表当下情形。
OBJECT_WINDOW_S = 6.0
_MAX_ID = 128
_MAX_NAME = 16


# ---------------------------------------------------------------- 签名

def scene_vector(frame_bgr, *, grid=8):
    """8×8 灰度、16 级量化 → 64 个十六进制字符。失败返回 None。"""
    if frame_bgr is None:
        return None
    try:
        import cv2
        import numpy as np
        array = np.asarray(frame_bgr)
        if array.ndim == 3:
            array = cv2.cvtColor(array, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(array, (grid, grid), interpolation=cv2.INTER_AREA)
        levels = (small // 16).astype(np.uint8).ravel()
        return "".join("%x" % int(v) for v in levels)
    except Exception:  # noqa: BLE001
        return None


def scene_distance(a, b):
    """两个场景向量的平均绝对差；不可比返回 None。"""
    if not a or not b or len(a) != len(b):
        return None
    try:
        return sum(abs(int(x, 16) - int(y, 16)) for x, y in zip(a, b)) / len(a)
    except ValueError:
        return None


def regions_from_boxes(boxes, size, *, grid=REGION_GRID):
    """VUS 运动框（小图像素坐标 [x,y,w,h]）→ 网格单元集合。

    size 为小图 (h, w)。框中心与四角都计入，避免大框只落一个格。
    """
    cells = set()
    if not boxes or not size:
        return cells
    try:
        height, width = float(size[0]), float(size[1])
    except (TypeError, ValueError, IndexError):
        return cells
    if height <= 0 or width <= 0:
        return cells
    for box in boxes:
        bbox = box.get("bbox") if isinstance(box, dict) else box
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        try:
            x, y, w, h = (float(v) for v in bbox)
        except (TypeError, ValueError):
            continue
        for px, py in ((x + w / 2, y + h / 2), (x, y), (x + w, y),
                       (x, y + h), (x + w, y + h)):
            col = min(grid - 1, max(0, int(px / width * grid)))
            row = min(grid - 1, max(0, int(py / height * grid)))
            cells.add(row * grid + col)
    return cells


def region_overlap(a, b):
    a, b = set(a or ()), set(b or ())
    if not a and not b:
        return 1.0
    if not a or not b:
        # 一侧没有区域信息：不能证明“同一处”，按不重叠处理（保守）。
        return 0.0
    return len(a & b) / float(len(a | b))


def recent_classes(conn, camera_id, at, *, window_s=OBJECT_WINDOW_S):
    """最近 window_s 秒内检出的对象类别（检测事实，不是模型猜测）。"""
    classes = set()
    try:
        rows = conn.execute(
            "SELECT payload FROM observations WHERE camera_id=?"
            " AND kind='object' AND observed_at>=? AND observed_at<=?",
            (camera_id, float(at) - window_s, float(at) + 1.0)).fetchall()
    except Exception:  # noqa: BLE001
        return classes
    for row in rows:
        try:
            payload = json.loads(row[0] or "{}")
        except ValueError:
            continue
        cls = payload.get("cls") or payload.get("class")
        if isinstance(cls, str) and cls:
            classes.add(cls)
    return classes


def record_signature(conn, event_id, camera_id, *, frame=None, boxes=(),
                     size=None, classes=(), now=None, commit=True):
    """写入事件情形签名（幂等）。返回签名 dict。"""
    signature = {
        "event_id": event_id,
        "camera_id": camera_id,
        "scene_vector": scene_vector(frame),
        "regions": sorted(regions_from_boxes(boxes, size)),
        "classes": sorted(set(classes or ())),
    }
    conn.execute(
        "INSERT OR IGNORE INTO situation_signatures"
        " (event_id, camera_id, scene_vector, regions, classes, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (event_id, camera_id, signature["scene_vector"],
         json.dumps(signature["regions"]), json.dumps(signature["classes"]),
         float(now if now is not None else time.time())))
    if commit:
        conn.commit()
    return signature


def _load_signature(row):
    return {
        "event_id": row["event_id"],
        "camera_id": row["camera_id"],
        "scene_vector": row["scene_vector"],
        "regions": json.loads(row["regions"] or "[]"),
        "classes": json.loads(row["classes"] or "[]"),
    }


def same_situation(learned, current):
    """保守判定：learned（用户反馈过的情形）是否覆盖 current。"""
    if learned["camera_id"] != current["camera_id"]:
        return False
    distance = scene_distance(learned["scene_vector"], current["scene_vector"])
    if distance is None or distance > SCENE_DISTANCE_MAX:
        return False
    if region_overlap(learned["regions"], current["regions"]) < \
            REGION_OVERLAP_MIN:
        return False
    # 当前出现了误报时不存在的类别 → 不是同一种情形。
    return set(current["classes"]) <= set(learned["classes"])


# ---------------------------------------------------------------- 反馈

def _valid_id(value):
    return (isinstance(value, str) and 0 < len(value) <= _MAX_ID
            and all(ch.isprintable() for ch in value))


def _valid_feedback(display_name, misreport):
    if display_name is None and misreport is None:
        return False
    if misreport is not None and type(misreport) is not bool:
        return False
    if display_name is not None:
        if not isinstance(display_name, str):
            return False
        if not 1 <= len(display_name.strip()) <= _MAX_NAME:
            return False
        if any(not ch.isprintable() for ch in display_name):
            return False
    return True


def record_feedback(conn, event_id, *, display_name=None, misreport=None,
                    request_id=None, now=None):
    """追加一条用户反馈。返回 {"status": ...}，形状与旧接口一致。"""
    if not _valid_id(event_id):
        return {"status": "invalid_event_id"}
    if not _valid_feedback(display_name, misreport):
        return {"status": "invalid_feedback"}
    if request_id is not None and not _valid_id(request_id):
        return {"status": "invalid_request_id"}
    if conn.execute("SELECT 1 FROM events WHERE event_id=?",
                    (event_id,)).fetchone() is None:
        return {"status": "event_not_found"}
    request_id = request_id or uuid.uuid4().hex
    existing = conn.execute(
        "SELECT event_id FROM event_feedback WHERE request_id=?",
        (request_id,)).fetchone()
    if existing is not None:
        status = ("idempotent" if existing[0] == event_id
                  else "request_id_conflict")
        return {"status": status, "owner_kind": "fact", "event_id": event_id}
    conn.execute(
        "INSERT INTO event_feedback (feedback_id, event_id, display_name,"
        " misreport, request_id, created_at) VALUES (?,?,?,?,?,?)",
        ("fb-" + uuid.uuid4().hex, event_id,
         display_name.strip() if display_name else None,
         None if misreport is None else int(misreport), request_id,
         float(now if now is not None else time.time())))
    conn.commit()
    return {"status": "recorded", "owner_kind": "fact", "event_id": event_id,
            "request_id": request_id}


def feedback_rows(conn, event_id, *, limit=20):
    rows = conn.execute(
        "SELECT display_name, misreport, request_id, created_at"
        " FROM event_feedback WHERE event_id=?"
        " ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (event_id, int(limit))).fetchall()
    return [{"owner_kind": "fact", "event_id": event_id,
             "display_name": row[0],
             "misreport": None if row[1] is None else bool(row[1]),
             "request_id": row[2], "created_at": row[3]}
            for row in reversed(rows)]


def feedback_current(conn, event_id):
    """最新的非空名称与误报状态。"""
    name = conn.execute(
        "SELECT display_name FROM event_feedback WHERE event_id=?"
        " AND display_name IS NOT NULL ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1", (event_id,)).fetchone()
    mis = conn.execute(
        "SELECT misreport FROM event_feedback WHERE event_id=?"
        " AND misreport IS NOT NULL ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1", (event_id,)).fetchone()
    return {"display_name": name[0] if name else None,
            "misreport": None if mis is None else bool(mis[0])}


# ---------------------------------------------------------------- 学习

def learned_situations(conn, camera_id, *, now=None, ttl_s=DEFAULT_TTL_S):
    """该相机仍生效的“用户教过的情形”，按反馈时间新→旧。"""
    now = float(now if now is not None else time.time())
    rows = conn.execute(
        "SELECT s.*, MAX(f.created_at) AS last_feedback"
        " FROM situation_signatures s"
        " JOIN event_feedback f ON f.event_id=s.event_id"
        " WHERE s.camera_id=? AND f.created_at>=?"
        " GROUP BY s.event_id ORDER BY last_feedback DESC LIMIT 200",
        (camera_id, now - float(ttl_s))).fetchall()
    learned = []
    for row in rows:
        current = feedback_current(conn, row["event_id"])
        if current["misreport"] is not True and not current["display_name"]:
            continue
        item = _load_signature(row)
        item["misreport"] = current["misreport"] is True
        item["display_name"] = current["display_name"]
        learned.append(item)
    return learned


def apply_learning(conn, signature, *, now=None, ttl_s=DEFAULT_TTL_S,
                   commit=True):
    """新事件打开时：按用户教过的情形决定静默与命名。

    返回 {"quiet_by": event_id|None, "label": str|None, "label_by": ...}。
    事件自己不会匹配自己。
    """
    result = {"quiet_by": None, "label": None, "label_by": None}
    for item in learned_situations(conn, signature["camera_id"], now=now,
                                   ttl_s=ttl_s):
        if item["event_id"] == signature["event_id"]:
            continue
        if not same_situation(item, signature):
            continue
        if item["misreport"] and result["quiet_by"] is None:
            result["quiet_by"] = item["event_id"]
        if item["display_name"] and result["label"] is None:
            result["label"] = item["display_name"]
            result["label_by"] = item["event_id"]
    if result["quiet_by"] or result["label"]:
        conn.execute(
            "UPDATE situation_signatures SET quiet_by_event=?, label=?,"
            " label_by_event=? WHERE event_id=?",
            (result["quiet_by"], result["label"], result["label_by"],
             signature["event_id"]))
        if commit:
            conn.commit()
    return result


def check_unquiet(conn, event_id, new_classes, *, now=None, commit=True):
    """静默中的事件出现误报情形里没有的类别 → 解除静默。

    返回新出现的类别列表（空表示仍静默或本来就未静默）。
    """
    row = conn.execute(
        "SELECT quiet_by_event, unquieted_at FROM situation_signatures"
        " WHERE event_id=?", (event_id,)).fetchone()
    if row is None or not row[0] or row[1] is not None:
        return []
    source = conn.execute(
        "SELECT classes FROM situation_signatures WHERE event_id=?",
        (row[0],)).fetchone()
    allowed = set(json.loads(source[0] or "[]")) if source else set()
    fresh = sorted(set(new_classes or ()) - allowed)
    if not fresh:
        return []
    conn.execute(
        "UPDATE situation_signatures SET unquieted_at=? WHERE event_id=?",
        (float(now if now is not None else time.time()), event_id))
    if commit:
        conn.commit()
    return fresh


def learning_state(conn, event_id):
    """详情页展示用：这件事受了哪条反馈影响。"""
    try:
        row = conn.execute(
            "SELECT quiet_by_event, label, label_by_event, unquieted_at"
            " FROM situation_signatures WHERE event_id=?",
            (event_id,)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    return {"quiet": bool(row[0]) and row[3] is None,
            "quiet_by_event": row[0], "unquieted_at": row[3],
            "label": row[1], "label_by_event": row[2]}
