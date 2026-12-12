"""ui_api.py —— 工作台界面（scam/ui）所需的读接口投影。

为什么单独一层：界面要的是"卡片/详情/摘要"这种面向使用的形状，而库里存的是
原始观察、描述版本、通知与录像引用。把投影集中在这里，好处有三：

1. 前端不拼路径：证据图与录像的地址一律由这里生成（``content_url``），
   前端只负责显示；
2. 文案与状态码分离：这里只给**状态键与原因码**（如 ``skip.relationsOff``、
   ``pending``），中文由前端的 copy.js / states.js 决定，避免同一句话
   在两处各写一遍后漂移；
3. 没有数据就不给数字：统计拿不到时返回 ``None`` + ``reason``，前端显示
   「—」，绝不返回 0 冒充"今天没有事件"。

时间口径：实时流的事件时间是墙钟；文件分析运行（runs.mode='analyze'）
的事件是媒体时间。这里通过 ``time_kind`` 与 ``media_offset_s`` 明示，
前端据此决定显示墙钟还是媒体时间。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime

ENTITY = "scam.ui/v1"

#: 列表默认每页条数（游标分页）。
PAGE_SIZE = 30

#: 分类键（与前端 copy.cat.* 一一对应）。
CATEGORIES = ("object", "vehicle", "animal", "person", "scene")

#: 检测类别 → 分类。未列出的对象类归入「物品」。
CLASS_CATEGORY = {
    "person": "person", "people": "person", "human": "person",
    "car": "vehicle", "truck": "vehicle", "bus": "vehicle",
    "motorcycle": "vehicle", "motorbike": "vehicle", "bicycle": "vehicle",
    "bike": "vehicle", "van": "vehicle", "train": "vehicle",
    "cat": "animal", "dog": "animal", "bird": "animal", "horse": "animal",
    "sheep": "animal", "cow": "animal", "animal": "animal",
}


def _loads(raw, fallback):
    """宽松解析：兼容"已经解析过的 dict"和历史上被二次编码的字符串。"""
    value = raw
    for _ in range(2):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return fallback
        else:
            break
    return value if value is not None else fallback


def _local_day_bounds(day_text, now=None, tz=None):
    """'YYYY-MM-DD' → (start_epoch, end_epoch)；非法或缺失返回 None。

    第 33 轮：结束时间必须取**次日本地零点**，不能用"当天零点 + 86400 秒"。
    夏令时切换日当天只有 23 或 25 小时，固定加 86400 会多查或漏查一小时：
      - 春季前跳（America/New_York 2026-03-08 只有 23 小时）：
        末尾多算 1 小时，把次日 00:00–00:30 的事件算进当天；
      - 秋季回拨（America/New_York 2026-11-01 有 25 小时）：
        末尾少算 1 小时，当天 23:30 的事件查不到。

    语义：区间为 [当天零点, 次日零点)——含当天零点，不含次日零点。

    tz 参数：None 表示用系统本地时区（生产路径）；传入 tzinfo（如
    ZoneInfo("America/New_York")）时按该时区求零点。可注入是为了让夏令时
    用例在任意机器上可重复——部分平台的 C 运行时只认 time.timezone 偏移，
    不加载 TZ 指定的时区规则文件，靠改 TZ 环境变量测不出 DST。
    """
    now = float(now if now is not None else time.time())
    if not day_text:
        local = (datetime.fromtimestamp(now, tz) if tz is not None
                 else datetime.fromtimestamp(now))
        day_text = "%04d-%02d-%02d" % (local.year, local.month, local.day)
    try:
        parsed = datetime.strptime(str(day_text), "%Y-%m-%d")
    except ValueError:
        return None
    # 次日零点：用序数推进一天，避开本模块只导入 datetime 的写法限制
    # （没有 datetime.timedelta / datetime.date 可用）。
    nxt = datetime.fromordinal(parsed.toordinal() + 1)
    if tz is not None:
        # 由时区规则自己给出两个零点的瞬间，23 / 24 / 25 小时自然成立。
        start = datetime(parsed.year, parsed.month, parsed.day,
                         tzinfo=tz).timestamp()
        end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz).timestamp()
    else:
        start = time.mktime((parsed.year, parsed.month, parsed.day,
                             0, 0, 0, 0, 1, -1))
        end = time.mktime((nxt.year, nxt.month, nxt.day,
                           0, 0, 0, 0, 1, -1))
    if end <= start:                       # 防御：时区规则异常时不返回空区间
        end = start + 86400.0
    return start, end, str(day_text)


def _store(state):
    from .event_store import EventStore
    path = getattr(state, "convergence_db", None)
    if not path or not os.path.isfile(str(path)):
        return None
    try:
        return EventStore(str(path))
    except Exception:  # noqa: BLE001
        return None


def candidate_hints(state, *, camera=None, limit=50):
    """Local unconfirmed dwell hints; never project as event cards."""
    store = _store(state)
    if store is None:
        return {"available": False, "reason": "convergence_unavailable",
                "hints": []}
    try:
        return {"available": True, "hints": store.list_candidate_hints(
            camera_id=camera, limit=limit)}
    finally:
        store.close()


# ---------------------------------------------------------------- 摄像头

def _camera_config(state):
    """场所档案里的相机条目（名称、源类型、录像开关）。"""
    path = getattr(state, "config_path", None)
    if not path or not os.path.isfile(str(path)):
        return {}
    try:
        from .config import load_venue
        venue = load_venue(path)
    except Exception:  # noqa: BLE001
        return {}
    result = {}
    for camera in venue.get("cameras") or []:
        if isinstance(camera, dict) and camera.get("id"):
            result[str(camera["id"])] = camera
    return result


def _runtime_rows(state):
    runtime = getattr(state, "runtime", None)
    if runtime is None:
        return {}
    try:
        snapshot = runtime.snapshot() or {}
    except Exception:  # noqa: BLE001
        return {}
    rows = {}
    for row in snapshot.get("cameras") or []:
        if isinstance(row, dict) and row.get("camera"):
            rows[str(row["camera"])] = row
    return rows


def _friendly_camera_id(camera_id):
    """裸 id 的友好展示：front-door → Front Door；中文 id 原样保留。

    只用于「配置里没写名字」的情况；有名字时永远用名字。
    """
    text = str(camera_id or "").strip()
    if not text:
        return None
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return text
    parts = [part for part in re.split(r"[-_.\s]+", text) if part]
    if not parts:
        return text
    return " ".join(part[:1].upper() + part[1:] for part in parts)


def _camera_view(state, camera_id):
    """相机在事件里的显示信息：名字、是否命名、是否已不在配置中。

    历史事件里的 ``cam`` / ``cam1`` 已经不在 cameras.json 里，界面据此显示
    「已移除的摄像头」，而不是把一个内部 id 直接摊在用户面前。
    """
    key = str(camera_id or "")
    configured = _camera_config(state).get(key) or {}
    raw_name = configured.get("name")
    named = bool(isinstance(raw_name, str) and raw_name.strip())
    removed = bool(key) and not bool(configured)
    if removed:
        # 配置里没有，但运行时仍可能注册着（如启动参数里的相机）：不算已移除。
        try:
            removed = not any(str(item.get("id")) == key
                              for item in (state.cameras() or [])
                              if isinstance(item, dict))
        except Exception:  # noqa: BLE001
            removed = True
    return {
        "camera_name": (raw_name.strip() if named
                        else _friendly_camera_id(key) or key),
        "camera_named": named,
        "camera_removed": removed,
    }


def _today_counts(state, cameras, day=None):
    """每台相机今天的事件数；库不可用返回空字典（前端显示「—」）。"""
    bounds = _local_day_bounds(day)
    if bounds is None:
        return {}
    start, end, _text = bounds
    store = _store(state)
    if store is None:
        return {}
    try:
        rows = store.conn.execute(
            "SELECT camera_id, COUNT(*) AS n FROM events"
            " WHERE t_start>=? AND t_start<? GROUP BY camera_id",
            (start, end)).fetchall()
        return {row["camera_id"]: int(row["n"]) for row in rows}
    except Exception:  # noqa: BLE001
        return {}
    finally:
        store.close()


def _camera_runtime_status(state, camera_id):
    """相机热加载第二片：单相机 runtime_status（camera_rows 逐行投影）。

    口径（与 server.WorkbenchState._camera_op_status 合同一致）：
    - 有操作状态记录（排队/应用中/终态）→ 原样透出 status 值
      （queued|applying|active|failed|restart_required），失败原码随
      record["error"] 由 _camera_runtime_error 另行透出；
    - 无记录 → runtime.cameras 快照含其 id 为 "active"，否则
      "restart_required"；
    - runtime 缺席 → 一律 "restart_required"（空态不冒充已接入）。
    """
    getter = getattr(state, "camera_op_status_snapshot", None)
    if callable(getter):
        try:
            record = (getter() or {}).get(str(camera_id))
        except Exception:  # noqa: BLE001
            record = None
        if isinstance(record, dict) and record.get("status"):
            return str(record["status"])
    runtime = getattr(state, "runtime", None)
    if runtime is None:
        return "restart_required"
    try:
        cameras = runtime.cameras or []
    except Exception:  # noqa: BLE001
        return "restart_required"
    for item in cameras:
        if isinstance(item, dict) \
                and str(item.get("id") or "") == str(camera_id):
            return "active"
    return "restart_required"


def _camera_runtime_error(state, camera_id):
    """该相机最近一次热加载失败原码（无失败返回 None；不造码）。

    只在 runtime_status == "failed" 的行有意义；桌面据此呈现
    「接入失败：<error>」，原码照抄 runtime 返回值。
    """
    getter = getattr(state, "camera_op_status_snapshot", None)
    if not callable(getter):
        return None
    try:
        record = (getter() or {}).get(str(camera_id))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(record, dict):
        error = record.get("error")
        return str(error) if error else None
    return None


def camera_rows(state, *, day=None):
    """设备页与首页画面格需要的相机行（名称、状态、今天事件数、录像）。"""
    configured = _camera_config(state)
    runtime = _runtime_rows(state)
    now = time.time()
    recording = {}
    recorders = getattr(state, "recorders", None)
    if recorders is not None:
        try:
            for item in recorders.status() or []:
                recording[str(item.get("camera"))] = bool(item.get("recording"))
        except Exception:  # noqa: BLE001
            recording = {}
    counts = _today_counts(state, configured, day)
    ids = []
    result = (state.cameras_result()
              if hasattr(state, "cameras_result")
              else {"ok": True, "cameras": state.cameras()})
    # 库不可用时透出结构化错误：不伪装成空列表
    #（否则用户会以为真的没有相机）。
    if isinstance(result, dict) and result.get("ok") is False:
        return {"ok": False,
                "error": result.get("error")
                or "db_unavailable",
                "detail": result.get("detail"),
                "cameras": []}
    items = (result.get("cameras")
             if isinstance(result, dict) else result) or []
    for item in items:
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
    for camera_id in configured:
        if camera_id not in ids:
            ids.append(camera_id)
    rows = []
    for camera_id in ids:
        config = configured.get(camera_id) or {}
        live = runtime.get(camera_id) or {}
        online = live.get("online") is True
        enabled = config.get("enabled", True) is not False
        frame_at = live.get("frame_at") or live.get("updated_at")
        stalled_s = None
        if online and frame_at:
            try:
                stalled_s = max(0.0, now - float(frame_at))
            except (TypeError, ValueError):
                stalled_s = None
        # 第 48 轮：画面在线与检测可用是**两件事**，必须分开表达。
        # 此前只按 online 判状态，检测装配失败时界面显示"在线"，
        # 用户永远等不到告警却看不出原因。
        capability = live.get("capability")
        detector_issue = live.get("detector_issue")
        detector_detail = live.get("detector_detail")
        detector_unavailable = (capability == "detector_unavailable")
        monitor_only = (capability == "monitor_only")
        if not enabled:
            state_key = "disabled"
        elif online and stalled_s is not None and stalled_s > 30:
            state_key = "stalled"
        elif online and detector_unavailable:
            # 有画面但检测装不起来：不能报成在线正常，也不能报成断线。
            state_key = "detector_unavailable"
        elif online:
            state_key = "online"
        else:
            state_key = "offline"
        last_change = None
        if live.get("last_change_at"):
            try:
                last_change = max(0.0, now - float(live["last_change_at"]))
            except (TypeError, ValueError):
                last_change = None
        rows.append({
            "id": camera_id,
            "camera": camera_id,
            "name": (config.get("name") if isinstance(config.get("name"), str)
                     and config.get("name").strip()
                     else _friendly_camera_id(camera_id) or camera_id),
            "named": bool(isinstance(config.get("name"), str)
                          and config.get("name").strip()),
            "state": state_key,
            "online": online,
            "enabled": enabled,
            "has_frame": live.get("has_frame") is True,
            "frame_at": frame_at,
            "frame_url": frame_url(camera_id, frame_at,
                                   live.get("has_frame") is True),
            "stalled_seconds": (round(stalled_s, 1)
                                if stalled_s is not None else None),
            "last_change_s": (round(last_change, 1)
                              if last_change is not None else None),
            "today_events": counts.get(camera_id),
            "recording": recording.get(camera_id, False),
            "recording_enabled": config.get("record_enabled") is True,
            "source_kind": config.get("source_kind"),
            "file_mode": config.get("file_mode"),
            # 第 48 轮：逐相机检测能力与固定错误码（供设备页/首页展示）。
            # 固定码 + 可读原因，不回显路径；detector_detail 已在后端
            # 做过 basename 处理。
            "capability": capability,
            "detector_unavailable": detector_unavailable,
            "monitor_only": monitor_only,
            "detector_issue": detector_issue,
            "detector_detail": detector_detail,
            # 相机热加载第二片：逐行热加载状态（queued|applying|active|
            # failed|restart_required）+ 失败原码（无失败为 None）。
            # 纯新增键：既有键零改动。停用相机不带该键（无可热加载对象，
            # restart_required 提示对停用行是噪声）。
            "runtime_status": (
                _camera_runtime_status(state, camera_id) if enabled else None
            ),
            "runtime_error": (
                _camera_runtime_error(state, camera_id) if enabled else None
            ),
        })
    return rows


def frame_url(camera_id, frame_at=None, has_frame=True):
    """画面格地址：由后端给出（前端不拼路径），带版本参数强制刷新。"""
    if not has_frame:
        return None
    base = "/api/frame/%s" % (camera_id,)
    try:
        stamp = int(float(frame_at)) if frame_at else 0
    except (TypeError, ValueError):
        stamp = 0
    return "%s?w=640&t=%d" % (base, stamp)


def snapshots(state, *, ids=None, width=640):
    """合并快照：一次请求拿到所有画面格的状态与地址（减少轮询次数）。"""
    wanted = None
    if ids:
        wanted = {str(item) for item in ids if str(item).strip()}
    rows = camera_rows(state)
    items = []
    for row in rows:
        if wanted is not None and row["id"] not in wanted:
            continue
        # 第 49 轮：detector_unavailable 属于"画面在线"——
        # 必须继续给预览地址，否则首页会落入"未连接"。
        # 检测故障与画面故障是两件事，不能因为检测装不上就藏掉画面。
        preview_states = ("online", "stalled", "detector_unavailable")
        items.append({
            "camera": row["id"],
            "state": row["state"],
            "online": row["online"],
            "frame_at": row["frame_at"],
            "last_change_s": row["last_change_s"],
            "stalled_seconds": row["stalled_seconds"],
            "today_events": row["today_events"],
            "url": (row["frame_url"] if row["state"] in preview_states
                    else None),
            # 逐相机检测能力与原因（与 /api/cameras 同源）。
            "capability": row.get("capability"),
            "detector_unavailable": row.get("detector_unavailable"),
            "monitor_only": row.get("monitor_only"),
            "detector_issue": row.get("detector_issue"),
            "detector_detail": row.get("detector_detail"),
        })
    return {"schema": ENTITY, "width": int(width or 640),
            "snapshots": items, "at": time.time()}


# ---------------------------------------------------------------- 事件

def _class_categories(store, event_ids):
    """事件 → 分类。用该事件的 object 观察里的 cls（原始事实，不是模型猜测）。"""
    if not event_ids:
        return {}
    marks = ",".join("?" * len(event_ids))
    try:
        rows = store.conn.execute(
            "SELECT eo.event_id AS event_id, o.payload AS payload"
            " FROM event_observations eo JOIN observations o"
            " ON o.observation_id=eo.observation_id"
            " WHERE eo.event_id IN (%s) AND o.kind='object'" % marks,
            tuple(event_ids)).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    found = {}
    for row in rows:
        payload = _loads(row["payload"], {})
        cls = ""
        if isinstance(payload, dict):
            cls = str(payload.get("cls") or payload.get("class") or "").lower()
        key = CLASS_CATEGORY.get(cls, "object" if cls else "scene")
        bucket = found.setdefault(row["event_id"], {})
        bucket[key] = bucket.get(key, 0) + 1
    result = {}
    for event_id, counts in found.items():
        result[event_id] = max(counts.items(), key=lambda kv: kv[1])[0]
    return result


def _latest_description(store, event_id):
    rows = store.description_versions(event_id)
    return dict(rows[-1]) if rows else None


def _pending_state(store, event_id):
    """规则提醒的状态：返回 (确认状态键|None, 是否已送达)。

    口径（与规格 §7 #7 一致）：待确认只看**规则命中**（rule_decisions 或
    escalation 通知），不看"有没有描述"——否则画面理解未开启时待确认数
    会虚高，摘要就变成了报警器。已确认只认 user_confirmed_at（人工确认），
    已送达只认 acknowledged_at（客户端显示回执），两者不能互相冒充：
    回执 ≠ 已读，所以"已送达但未确认"仍是待确认，只是文案更具体。
    """
    hit = False
    confirmed = False
    delivered = False
    try:
        decisions = store.rule_decisions_of(event_id)
    except Exception:  # noqa: BLE001
        decisions = []
    if decisions:
        hit = True
    for row in store.notifications_of(event_id):
        item = dict(row)
        if item.get("kind") == "escalation":
            hit = True
        if item.get("user_confirmed_at"):
            confirmed = True
        elif item.get("acknowledged_at"):
            delivered = True
    if not hit:
        return None, delivered
    if confirmed:
        return "confirmed", delivered
    return "pending", delivered


def gate_state_for_payload(payload):
    """从描述/通知 payload 读出 L4 发布门控状态（给界面与推送用）。

    为什么单独一个函数：门控状态此前只写在通知 payload 里，
    SSE 与事件详情都拿不到，界面看到的是“已经发布”的样子。
    这里统一口径，前端只认 gated / label / reason 三个键。

    缺字段按**已发布**处理：旧记录没有 publish_gated，
    不能因为字段缺失就把历史内容误标成“未通过裁决”。
    """
    payload = payload if isinstance(payload, dict) else {}
    gated = payload.get("publish_gated") is True
    state = {
        "gated": gated,
        "label": "尚未正式发布" if gated else "已发布",
        "reason": ("missing_evidence" if gated else None),
        "note": ("该结论尚未通过收益裁决，仅作候选提示，不作为正式告警"
                 if gated else None),
    }
    return state


def _skip_reason(understanding, latest):
    """把理解尝试/分层记录翻译成固定原因码（前端映射成一句话）。"""
    if not latest:
        return None
    payload = _loads(latest.get("payload"), {})
    layers = payload.get("layers") if isinstance(payload, dict) else None
    if isinstance(layers, dict):
        if layers.get("l2_skipped") or (
                isinstance(layers.get("l2"), dict)
                and layers["l2"].get("used") is False):
            status = ""
            if isinstance(layers.get("l2"), dict):
                status = str(layers["l2"].get("status") or "")
            status = str(layers.get("l2_skip_reason") or status)
            return _skip_code(status)
        l2 = layers.get("l2")
        if isinstance(l2, dict) and l2.get("used") is False:
            return _skip_code(str(l2.get("status") or ""))
    return None


def _skip_code(status):
    text = str(status or "")
    if text in ("no_objects", "single_object", "no_relation_above_floor",
                "low_confidence_only", "skipped_no_boxes",
                "skipped_insufficient_input"):
        return "skip.noObjects"
    if text in ("timeout", "skipped_budget"):
        return "skip.budget"
    if text in ("relations_off", "skipped_relations_off", "off",
                "layers_not_run", "unsupported"):
        return "skip.relationsOff"
    if text:
        return "skip.relationsFailed"
    return None


def _analysis_of(store, event_row, latest, understanding):
    """详情页「AI 描述」区块的状态与结构化事实。"""
    row = dict(event_row)
    state_key = "described" if latest else "not_described"
    reason = None
    if latest is None:
        state_key = str(understanding.get("state") or "not_requested")
        reason = understanding.get("reason")
    payload = _loads(latest.get("payload"), {}) if latest else {}
    structured = payload.get("structured") if isinstance(payload, dict) else None
    visible = None
    inference = None
    if isinstance(structured, dict):
        visible = structured.get("visible") or structured.get("observed")
        inference = structured.get("inference")
    text = latest.get("text") if latest else None
    if visible is None and isinstance(payload, dict):
        visible = payload.get("observed")
        if visible is None:
            visible = payload.get("visible")
        inference = inference if inference is not None else payload.get("inference")
    return {
        "state": state_key,
        "reason": reason,
        "cloud_error": understanding.get("cloud_error"),
        "skip": _skip_reason(understanding, latest),
        "text": text,
        "visible": visible,
        "inference": inference,
        "uncertainty": latest.get("uncertainty") if latest else None,
        "model_ref": latest.get("model_ref") if latest else None,
        "version": latest.get("version") if latest else None,
        "versions": len(store.description_versions(row["event_id"])),
        "updated_at": latest.get("t_created") if latest else None,
        # 是不是 L4 汇总后的最终记录：前端据此决定要不要标「最终」，
        # 而不是按版本号猜（版本序号只表示追加次序）。
        "is_final": bool(isinstance(payload, dict) and (
            payload.get("layer") == "l4" or payload.get("stage") == "final")),
        # 第 26 轮：把发布门控状态一并给到界面。
        # 缺字段按“已发布”处理（gate_state_for_payload 内部决定），
        # 避免旧记录被误标成“未通过裁决”。
        "gate": gate_state_for_payload(payload),
        "evidence_refs": (_loads(latest.get("evidence_refs"), [])
                          if latest else []),
    }


def _keyframes(store, event_id, state):
    """关键画面：按 event_evidence 里的 frame 证据，交给受控读取端点。"""
    frames = []
    try:
        for row in store.evidence_of(event_id, role="best_frame"):
            item = dict(row)
            if item.get("kind") != "frame":
                continue
            frames.append({
                "evidence_id": item.get("evidence_id"),
                "content_url": "/api/convergence/evidence/%s" % (
                    item.get("evidence_id"),),
                "t_start": item.get("t_start"),
                "state": item.get("state"),
            })
    except Exception:  # noqa: BLE001
        frames = []
    if not frames:
        try:
            row = store.frame_evidence_for_event(event_id)
        except Exception:  # noqa: BLE001
            row = None
        if row is not None:
            frames.append({
                "evidence_id": row["evidence_id"],
                "content_url": "/api/convergence/evidence/%s" % (
                    row["evidence_id"],),
                "t_start": None,
                "state": row["state"],
            })
    return frames


def _recordings(store, event_id):
    out = []
    try:
        rows = store.recording_refs_of(event_id)
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        item = dict(row)
        url = "/api/convergence/recording/%s#t=%.1f,%.1f" % (
            item["ref_id"], float(item["offset_start_s"]),
            float(item["offset_end_s"]))
        out.append({
            "ref_id": item["ref_id"],
            "url": url,
            "state": item["state"],
            "segment_start": item["segment_start"],
            "offset_start_s": item["offset_start_s"],
            "offset_end_s": item["offset_end_s"],
            "t_start": item["t_start"],
            "t_end": item["t_end"],
        })
    return out


def _card(store, row, categories, state):
    """事件卡（列表行）字段；字段缺失如实为 None，不补零。"""
    event_id = row["event_id"]
    latest = _latest_description(store, event_id)
    understanding = _understanding(store, event_id)
    pending_state, delivered = _pending_state(store, event_id)
    frames = _keyframes(store, event_id, state)
    recordings = _recordings(store, event_id)
    text = latest.get("text") if latest else None
    return {
        "event_id": event_id,
        "camera": row["camera_id"],
        **_camera_view(state, row["camera_id"]),
        "t_start": row["t_start"],
        "t_last": row["t_last"],
        "t_end": row["t_end"],
        "end_reason": row["end_reason"],
        "state": row["state"],
        "time_kind": row.get("time_kind"),
        "media_offset_s": row.get("media_offset_s"),
        "text": text,
        "ai_text": bool(text),
        "description_count": 1 if latest else 0,
        "understanding": understanding,
        "pending": pending_state == "pending",
        "confirmed": pending_state == "confirmed",
        "delivered": bool(delivered) and pending_state != "confirmed",
        "notification_state": pending_state,
        "category": categories.get(event_id),
        "thumb_url": (frames[0]["content_url"] if frames else None),
        "best_frame": ({"content_url": frames[0]["content_url"]}
                       if frames else None),
        "keyframe_count": len(frames),
        "recordings": recordings,
        "has_recording": bool(recordings),
        "evidence_state": "image_only" if frames else "metadata_only",
        # 第 27 轮：列表卡片也带门控状态，避免受限内容在列表里
        # 看起来像已经发布的正式结论。
        "gate": gate_state_for_payload(
            _loads(latest.get("payload"), {}) if latest else {}),
    }


def _understanding(store, event_id):
    try:
        return dict(store.understanding_state(event_id))
    except Exception:  # noqa: BLE001
        return {"state": "unknown", "reason": None}


def _event_rows(store, *, camera=None, day=None, status=None, category=None,
                q=None, cursor=None, limit=PAGE_SIZE, order="newest",
                tz=None):
    """按 (t_start, event_id) 稳定排序取事件行。

    第 29 轮：order 支持 newest/oldest，游标比较方向随排序切换。
    此前一律 DESC，且游标只按 DESC 写，切换"最早在前"后翻页会错乱。
    """
    descending = str(order or "newest").lower() != "oldest"
    cmp_op = "<" if descending else ">"
    clauses = []
    params = []
    bounds = _local_day_bounds(day, tz=tz) if day else None
    if bounds is not None:
        clauses.append("e.t_start>=? AND e.t_start<?")
        params.extend([bounds[0], bounds[1]])
    if camera:
        clauses.append("e.camera_id=?")
        params.append(camera)
    if cursor:
        # 游标 = (t_start, event_id)：在**当前排序方向**下的稳定位置。
        try:
            stamp_text, event_id = str(cursor).split("|", 1)
            stamp = float(stamp_text)
        except (TypeError, ValueError):
            raise ValueError("invalid cursor")
        clauses.append(
            "(e.t_start%s? OR (e.t_start=? AND e.event_id%s?))"
            % (cmp_op, cmp_op))
        params.extend([stamp, stamp, event_id])
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = ("SELECT e.event_id, e.camera_id, e.t_start, e.t_last, e.t_end,"
           " e.end_reason, e.state, e.kinds_seen, e.object_refs,"
           " r.time_kind AS time_kind"
           " FROM events e LEFT JOIN runs r ON r.run_id = e.run_id" + where +
           " ORDER BY e.t_start %s, e.event_id %s"
           % ("DESC" if descending else "ASC", "DESC" if descending else "ASC"))
    rows_limit = int(limit or 0)
    if rows_limit > 0:
        sql += " LIMIT ?"
        params.append(max(1, min(rows_limit, 200)))
    rows = [dict(row) for row in store.conn.execute(sql, params)]
    return rows


def _filter_status(store, rows, status):
    if not status or status == "all":
        return rows
    keep = []
    for row in rows:
        picked, _delivered = _pending_state(store, row["event_id"])
        understanding = _understanding(store, row["event_id"])
        described = bool(_latest_description(store, row["event_id"]))
        reason = understanding.get("reason")
        if status == "pending" and picked != "pending":
            continue
        if status == "confirmed" and picked != "confirmed":
            continue
        if status == "attention" and not (
                picked == "pending" or
                (reason in ("failed", "throttled", "dropped",
                            "provider_unavailable") and not described)):
            continue
        # 「分析未完成」= 分析中 + 排队 + 部分跳过 + 失败
        if status == "unfinished" and not (
                not described and (reason is not None
                                   or row["state"] == "open")):
            continue
        keep.append(row)
    return keep


def _count_matches(store, *, camera=None, day=None, status=None, category=None,
                   q=None):
    """过滤后的真实命中数（搜索条上的「命中 N 个事件」必须与列表一致）。

    只对带 `q` 的请求计算：其余情况列表本身已经给出全量/分页，不需要
    额外扫库。命中口径与列表完全复用同一套过滤函数，不另写一套条件。
    """
    rows = _event_rows(store, camera=camera, day=day, limit=0, order="newest")
    rows = _filter_status(store, rows, status)
    if category and category != "all":
        categories = _class_categories(store, [r["event_id"] for r in rows])
        rows = [r for r in rows
                if categories.get(r["event_id"]) == category]
    if q:
        needle = str(q).strip().lower()
        kept = []
        for row in rows:
            latest = _latest_description(store, row["event_id"])
            text = latest.get("text") if latest else None
            if needle and needle in str(text or "").lower():
                kept.append(row)
        rows = kept
    return len(rows)


def _filtered_rows(store, *, camera=None, day=None, status=None,
                  category=None, q=None, cursor=None, order="newest",
                  tz=None):
    """在**分页之前**筛出命中事件行（只筛不建卡片）。

    第 30 轮：把"筛"与"建卡片"拆开。卡片要查证据/缩略图/录像引用，
    很贵；而 matched 只需要计数。此前用一个 hard_cap 同时限制两者，
    超过 2 万条时 matched 被截断少报，接口也不提示。
    """
    needle = str(q or "").strip().lower()
    rows = _event_rows(store, camera=camera, day=day, cursor=cursor,
                       limit=0, order=order, tz=tz)
    rows = _filter_status(store, rows, status)
    if category and category != "all":
        cats = _class_categories(store, [r["event_id"] for r in rows])
        rows = [r for r in rows if cats.get(r["event_id"]) == category]
    if not needle:
        return rows
    # 关键词要匹配**描述正文**，而正文不在 events 表里：逐条取最新描述判断。
    kept = []
    for row in rows:
        latest = _latest_description(store, row["event_id"])
        text = str((latest or {}).get("text") or "").lower()
        if needle in text:
            kept.append(row)
    return kept


def _cards_for_rows(store, state, rows):
    """把已筛好的行转成卡片（列数固定时才有意义；按需调用）。"""
    if not rows:
        return []
    cats = _class_categories(store, [r["event_id"] for r in rows])
    return [_card(store, row, cats, state) for row in rows]


def event_page(state, *, camera=None, day=None, status=None, category=None,
               q=None, cursor=None, limit=PAGE_SIZE, order="newest", tz=None):
    """事件列表：游标分页 + 卡片字段（前端不拼路径）。

    第 29 轮修复：筛选（status/category/q）必须在**分页截断之前**生效。
    此前先按 limit 取一页、再在内存里过滤，导致命中关键词的较早事件
    在第一页就被截掉，matched 与列表互相矛盾、翻页还会漏项。

    现在：候选集先按筛选条件筛干净，再排序、再按游标切页，
    列表 / matched / next_cursor 全部基于同一个筛选结果。

    第 33 轮修复：非法 day 必须明确报错，不能退化成"全部日期查询"。
    此前 _local_day_bounds 返回 None 时被静默忽略，于是 day=2026-02-30
    会返回 available=true + 跨日的全部事件，与 playback_day 的 invalid_day
    契约不一致。
    """
    if day:
        if _local_day_bounds(day, tz=tz) is None:
            return {
                "schema": ENTITY,
                "events": [],
                "candidate_hints": [],
                "next_cursor": None,
                "total": None,
                "matched": None,
                "counts": {},
                "available": False,
                "reason": "invalid_day",
            }
    store = _store(state)
    payload = {
        "schema": ENTITY,
        "events": [],
        "candidate_hints": [],
        "next_cursor": None,
        "total": None,
        "matched": None,
        "counts": {},
        "available": store is not None,
    }
    if store is None:
        payload["reason"] = "convergence_unavailable"
        return payload
    try:
        raw_limit = max(1, min(int(limit or PAGE_SIZE), 200))
        # 第 30 轮：先筛行（便宜），只为当前页建卡片（贵）。
        # matched 用**完整筛选结果**计数，不再受 hard_cap 截断少报。
        rows = _filtered_rows(store, camera=camera, day=day, status=status,
                              category=category, q=q, cursor=cursor,
                              order=order, tz=tz)
        page_rows = rows[:raw_limit]
        payload["events"] = _cards_for_rows(store, state, page_rows)
        payload["total"] = len(rows)
        if q:
            all_rows = _filtered_rows(store, camera=camera, day=day,
                                      status=status, category=category, q=q,
                                      cursor=None, order=order, tz=tz)
            payload["matched"] = len(all_rows)
        # 游标必须来自**本页最后一条**（不是整个结果集的最后一条），
        # 否则第二页会直接从末尾开始，中间的项全被跳过。
        if len(rows) > raw_limit and page_rows:
            payload["next_cursor"] = "%s|%s" % (page_rows[-1]["t_start"],
                                                page_rows[-1]["event_id"])
        payload["counts"] = _status_counts(store)
        return payload
    except ValueError:
        payload["reason"] = "invalid_cursor"
        payload["events"] = []
        return payload
    except Exception:  # noqa: BLE001
        payload["reason"] = "query_failed"
        payload["events"] = []
        return payload
    finally:
        store.close()


def _status_counts(store):
    """筛选芯片上的计数：全部 / 待确认 / 已确认 / 分析未完成。

    只统计当前库里的事件；有任何读取异常就整块返回 None，由前端显示「—」，
    不拿"0"冒充"没有待确认"。
    """
    pending = 0
    confirmed = 0
    unfinished = 0
    try:
        total = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
        rows = store.conn.execute(
            "SELECT event_id, state FROM events").fetchall()
    except Exception:  # noqa: BLE001
        return {"all": None, "pending": None, "confirmed": None,
                "unfinished": None}
    for row in rows:
        event_id = row["event_id"]
        picked, _delivered = _pending_state(store, event_id)
        described = bool(_latest_description(store, event_id))
        understanding = _understanding(store, event_id)
        if picked == "pending":
            pending += 1
        elif picked == "confirmed":
            confirmed += 1
        if not described and (understanding.get("reason") is not None
                              or row["state"] == "open"):
            unfinished += 1
    return {
        "all": total,
        "pending": pending,
        "confirmed": confirmed,
        "unfinished": unfinished,
    }


def event_detail(state, event_id):
    """详情：关键画面、描述（含可见/推断）、录像、通知、学习效果。"""
    store = _store(state)
    if store is None:
        return None
    try:
        row = store.get_event(event_id)
        if row is None:
            return None
        event = dict(row)
        run = None
        try:
            run = store.get_run(event["run_id"])
        except Exception:  # noqa: BLE001
            run = None
        latest = _latest_description(store, event_id)
        understanding = _understanding(store, event_id)
        frames = _keyframes(store, event_id, state)
        recordings = _recordings(store, event_id)
        notifications = [dict(item) for item in store.notifications_of(event_id)]
        pending_state, delivered = _pending_state(store, event_id)
        try:
            learning = _learning(store, event_id)
        except Exception:  # noqa: BLE001
            learning = None
        category = _class_categories(store, [event_id]).get(event_id)
        # 解法④：事件 payload 里的 reread 块（补读段/回看账目）如实透出。
        # payload 缺失/解析失败/无 reread 键 → None，不伪造；
        # payload 是合法 JSON 但不是对象（如数组）时同样如实 None，不崩。
        payload_block = _loads(event.get("payload"), {})
        if not isinstance(payload_block, dict):
            payload_block = {}
        # 解法②延伸：事件 payload 里的按段拆问块（understanding_worker
        # 按段补问落账）如实透出。无键/非 list → 如实 None，不伪造；
        # 条目非 dict 剔除。meta 三键取自 payload 独立计数键，缺失给
        # None 不编（不把缺失伪造成 0）。
        segq_raw = payload_block.get("segment_questions")
        segq_rows = (
            [row for row in segq_raw if isinstance(row, dict)]
            if isinstance(segq_raw, list)
            else None
        )
        segq_meta = {
            "skipped_segments": payload_block.get(
                "segment_questions_skipped_segments"),
            "total_segments": payload_block.get(
                "segment_questions_total_segments"),
            "unlabeled_frames": payload_block.get(
                "segment_questions_unlabeled_frames"),
        }
        return {
            "schema": ENTITY,
            "event_id": event_id,
            "camera": event["camera_id"],
            **_camera_view(state, event["camera_id"]),
            "t_start": event["t_start"],
            "t_last": event["t_last"],
            "t_end": event["t_end"],
            "end_reason": event["end_reason"],
            "state": event["state"],
            "time_kind": (run["time_kind"] if run is not None
                          else event.get("time_kind")),
            "media_offset_s": event.get("media_offset_s"),
            "observation_count": event.get("observation_count"),
            "kinds": _loads(event.get("kinds_seen"), []),
            "category": category,
            "keyframes": frames,
            "best_frame": ({"content_url": frames[0]["content_url"]}
                           if frames else None),
            "analysis": _analysis_of(store, event, latest, understanding),
            "understanding": understanding,
            "recordings": recordings,
            "has_recording": bool(recordings),
            "reread": payload_block.get("reread"),
            "segment_questions": segq_rows,
            "segment_questions_meta": segq_meta,
            "notifications": notifications,
            "pending": pending_state == "pending",
            "confirmed": pending_state == "confirmed",
            "delivered": bool(delivered) and pending_state != "confirmed",
            "notification_state": pending_state,
            "learning": learning,
            "source": "convergence",
            "debug": {
                "event_id": event_id,
                "camera_id": event["camera_id"],
                "run_id": event.get("run_id"),
                "opened_by": event.get("opened_by_observation"),
                "observation_count": event.get("observation_count"),
                "kinds_seen": _loads(event.get("kinds_seen"), []),
                "object_refs": _loads(event.get("object_refs"), []),
                "evidence_ids": [item.get("evidence_id") for item in frames],
                "recording_refs": [item.get("ref_id") for item in recordings],
                "media_offsets": [
                    {"ref_id": item.get("ref_id"),
                     "offset_start_s": item.get("offset_start_s"),
                     "offset_end_s": item.get("offset_end_s")}
                    for item in recordings
                ],
                "time_kind": (run["time_kind"] if run is not None else None),
                "debug_only": True,
            },
        }
    finally:
        store.close()


def _learning(store, event_id):
    from . import convergence_feedback as feedback
    state = feedback.learning_state(store.conn, event_id)
    current = feedback.feedback_current(store.conn, event_id)
    if state is None and not any((current or {}).values()):
        return None
    return {
        "quiet": bool((state or {}).get("quiet")),
        "label": (state or {}).get("label"),
        "display_name": (current or {}).get("display_name"),
        "misreport": (current or {}).get("misreport"),
    }


def _camera_name(state, camera_id):
    return _camera_view(state, camera_id)["camera_name"]


# ---------------------------------------------------------------- 今日摘要

def today_summary(state, *, day=None, now=None):
    """今天：三个数 + 按小时 + 按内容 + 与平时比 + 最近事件。"""
    now = float(now if now is not None else time.time())
    bounds = _local_day_bounds(day, now=now)
    payload = {
        "schema": ENTITY,
        "day": bounds[2] if bounds else None,
        "start": bounds[0] if bounds else None,
        "available": False,
        "total": None,
        "pending": None,
        "by_hour": None,
        "by_category": None,
        "compare": None,
        "events": [],
        "online": None,
        "camera_total": None,
    }
    # 第 29 轮：先确认事件库可用，再统计相机。
    # 此前先调 camera_rows（它内部也要读库），库打不开时直接抛异常，
    # 首页摘要整块 500——用户看到的是"首页崩了"而不是"数据暂时不可用"。
    store = _store(state)
    if bounds is None:
        payload["reason"] = "invalid_day"
        return payload
    if store is None:
        # 事件库不可用：相机统计也不能假装成功，统一给 available=false。
        payload["reason"] = "convergence_unavailable"
        payload["camera_total"] = None
        payload["online"] = None
        return payload
    try:
        cameras = camera_rows(state, day=day)
        payload["camera_total"] = len(cameras)
        payload["online"] = sum(1 for row in cameras
                                if row.get("state") == "online")
    except Exception:  # noqa: BLE001
        # 相机查询失败不该拖垮事件统计：两个数字都如实置空。
        payload["camera_total"] = None
        payload["online"] = None
    start, end, day_text = bounds
    try:
        payload["candidate_hints"] = store.list_candidate_hints(limit=5)
        rows = [dict(row) for row in store.conn.execute(
            "SELECT event_id, camera_id, t_start, t_last, t_end, end_reason,"
            " state FROM events WHERE t_start>=? AND t_start<?"
            " ORDER BY t_start DESC", (start, end)).fetchall()]
        payload["total"] = len(rows)
        by_hour = [0] * 24
        by_category = {key: 0 for key in CATEGORIES}
        for row in rows:
            local = time.localtime(row["t_start"])
            if 0 <= local.tm_hour < 24:
                by_hour[local.tm_hour] += 1
        categories = _class_categories(store, [r["event_id"] for r in rows])
        for row in rows:
            key = categories.get(row["event_id"]) or "scene"
            by_category[key] = by_category.get(key, 0) + 1
        payload["by_hour"] = by_hour
        payload["by_category"] = by_category
        counts = _status_counts(store)
        payload["pending"] = counts.get("pending")
        cards = []
        for row in rows[:4]:
            latest = _latest_description(store, row["event_id"])
            frames = _keyframes(store, row["event_id"], state)
            cards.append({
                "event_id": row["event_id"],
                "camera": row["camera_id"],
                **_camera_view(state, row["camera_id"]),
                "t_start": row["t_start"],
                "t_end": row["t_end"],
                "state": row["state"],
                "end_reason": row["end_reason"],
                "text": latest.get("text") if latest else None,
                "ai_text": bool(latest),
                "pending": _pending_state(store, row["event_id"])[0] == "pending",
                "thumb_url": (frames[0]["content_url"] if frames else None),
                "category": categories.get(row["event_id"]),
            })
        payload["events"] = cards
        payload["available"] = True
    except Exception:  # noqa: BLE001
        payload["reason"] = "summary_failed"
        return payload
    finally:
        store.close()
    payload["compare"] = _compare(state, start, end, now)
    payload["attention"] = attention_events(state, limit=3)
    return payload


def _compare(state, start, end, now):
    """与平时比：用过去 30 天同一时段的事件数中位数（历史不足就说不比）。"""
    store = _store(state)
    if store is None:
        return {"level": "unknown", "reason": "convergence_unavailable"}
    try:
        row = store.conn.execute(
            "SELECT MIN(t_start) AS first FROM events").fetchone()
        if row is None or row["first"] is None:
            return {"level": "unknown", "reason": "no_history"}
        span_days = (now - float(row["first"])) / 86400.0
        if span_days < 3:
            return {"level": "unknown", "reason": "insufficient_history",
                    "days": round(span_days, 1)}
        elapsed = max(1.0, min(86400.0, now - start))
        per_day = {}
        rows = store.conn.execute(
            "SELECT t_start FROM events WHERE t_start>=? AND t_start<?",
            (now - 30 * 86400.0, now)).fetchall()
        for item in rows:
            stamp = float(item["t_start"])
            local = time.localtime(stamp)
            day_key = "%04d-%02d-%02d" % (local.tm_year, local.tm_mon,
                                          local.tm_mday)
            offset = stamp - time.mktime(
                (local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 1, -1))
            if offset <= elapsed:
                per_day[day_key] = per_day.get(day_key, 0) + 1
        samples = sorted(per_day.values())
        samples = samples[:-1] if len(samples) > 1 else samples
        if len(samples) < 3:
            return {"level": "unknown", "reason": "insufficient_history",
                    "days": len(samples)}
        middle = len(samples) // 2
        median = (samples[middle] if len(samples) % 2
                  else (samples[middle - 1] + samples[middle]) / 2.0)
        current = store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE t_start>=? AND t_start<?",
            (start, min(end, now))).fetchone()[0]
        level = "normal"
        if median > 0 and current >= max(3.0, median * 3.0):
            level = "more"
        elif median >= 3 and current == 0:
            level = "less"
        return {"level": level, "median": round(float(median), 1),
                "current": int(current), "days": len(samples)}
    except Exception:  # noqa: BLE001
        return {"level": "unknown", "reason": "compare_failed"}
    finally:
        store.close()


def attention_events(state, *, limit=3):
    """需要关注：待确认 + 分析失败且未查看。"""
    store = _store(state)
    if store is None:
        return []
    try:
        rows = [dict(row) for row in store.conn.execute(
            "SELECT event_id, camera_id, t_start, t_last, t_end, end_reason,"
            " state FROM events ORDER BY t_start DESC LIMIT 200").fetchall()]
        picked = []
        categories = _class_categories(store, [r["event_id"] for r in rows])
        for row in rows:
            status, _delivered = _pending_state(store, row["event_id"])
            understanding = _understanding(store, row["event_id"])
            described = bool(_latest_description(store, row["event_id"]))
            failed = (not described and understanding.get("reason") in
                      ("failed", "throttled", "dropped",
                       "provider_unavailable"))
            if status != "pending" and not failed:
                continue
            latest = _latest_description(store, row["event_id"])
            frames = _keyframes(store, row["event_id"], state)
            picked.append({
                "event_id": row["event_id"],
                "camera": row["camera_id"],
                **_camera_view(state, row["camera_id"]),
                "t_start": row["t_start"],
                "t_end": row["t_end"],
                "state": row["state"],
                "text": latest.get("text") if latest else None,
                "ai_text": bool(latest),
                "category": categories.get(row["event_id"]),
                "thumb_url": (frames[0]["content_url"] if frames else None),
                "reason": "pending" if status == "pending" else "failed",
                # 第 27 轮：关注列表同样标门控。
                "gate": gate_state_for_payload(
                    _loads(latest.get("payload"), {}) if latest else {}),
            })
            if len(picked) >= max(1, int(limit)):
                break
        return picked
    except Exception:  # noqa: BLE001
        return []
    finally:
        store.close()


# ---------------------------------------------------------------- 回放

def playback_day(state, *, camera=None, day=None, now=None, tz=None):
    """一天的回放：事件时间线 + 录像覆盖与缺口（不猜缺口原因）。"""
    bounds = _local_day_bounds(day, now=now, tz=tz)
    payload = {
        "schema": ENTITY,
        "day": bounds[2] if bounds else None,
        "start": bounds[0] if bounds else None,
        "end": bounds[1] if bounds else None,
        "camera": camera,
        "events": [],
        "coverage": [],
        "available": False,
    }
    if bounds is None:
        payload["reason"] = "invalid_day"
        return payload
    start, end, _text = bounds
    store = _store(state)
    if store is None:
        payload["reason"] = "convergence_unavailable"
        return payload
    try:
        # 第 29 轮：按**事件区间与所选日期是否重叠**取事件，而不是只看
        # 开始时间。跨午夜事件（23:59–次日 00:02）此前在次日的回放里
        # 完全看不到。保留事件原始起止时间，前端据此判断播放头落在哪里。
        # 第 33 轮：瞬时事件（起止相同）与持续事件分别处理。
        # 旧条件 COALESCE(t_end, t_last) > start 对"起止都在当天零点"的
        # 瞬时事件恒为假（t_end == start），于是事件列表能查到、回放列表没有。
        # 语义：区间 [t_start, max(t_end, t_last)] 与所选日期 [start, end) 有交集；
        # 瞬时事件把自身当作长度为 0 的区间，只要 t_start 落在当天就算命中。
        rows = [dict(row) for row in store.conn.execute(
            "SELECT event_id, camera_id, t_start, t_last, t_end, end_reason,"
            " state FROM events"
            " WHERE t_start < ?"
            " AND (COALESCE(t_end, t_last) > ?"
            "      OR COALESCE(t_end, t_last) = t_start)"
            + (" AND camera_id=?" if camera else "") +
            " ORDER BY t_start", (end, start) + ((camera,) if camera else ())
        ).fetchall()]
        categories = _class_categories(store, [r["event_id"] for r in rows])
        events = []
        for row in rows:
            latest = _latest_description(store, row["event_id"])
            # 回放侧栏也要能看缩略图：和事件页用同一份关键画面，不在前端拼路径。
            frames = _keyframes(store, row["event_id"], state)
            events.append({
                "event_id": row["event_id"],
                "camera": row["camera_id"],
                **_camera_view(state, row["camera_id"]),
                "t_start": row["t_start"],
                "t_end": row["t_end"] or row["t_last"],
                "state": row["state"],
                "text": latest.get("text") if latest else None,
                "ai_text": bool(latest),
                "pending": _pending_state(store, row["event_id"])[0] == "pending",
                "category": categories.get(row["event_id"]),
                "thumb_url": (frames[0]["content_url"] if frames else None),
                # 第 27 轮：回放侧栏同样标门控。
                "gate": gate_state_for_payload(
                    _loads(latest.get("payload"), {}) if latest else {}),
            })
        payload["events"] = events
        payload["coverage"] = _coverage(store, camera, start, end)
        payload["available"] = True
        return payload
    except Exception:  # noqa: BLE001
        payload["reason"] = "playback_failed"
        return payload
    finally:
        store.close()


def _coverage(store, camera, start, end):
    """录像覆盖：按该相机已登记的分段引用聚合；没有登记就是没有录像。

    每个区间带后端生成的播放地址（播放器走 HTTP Range，可拖动）；
    区间按"有录像/缺文件"分组合并，相邻但状态不同的不合并——
    否则会把断掉的录像画成连续的一段。
    """
    try:
        if camera:
            rows = store.conn.execute(
                "SELECT ref_id, segment_start, offset_start_s, offset_end_s,"
                " state FROM recording_refs"
                " WHERE camera_id=? AND segment_start>=? AND segment_start<?",
                (camera, start - 86400, end + 86400)).fetchall()
        else:
            rows = store.conn.execute(
                "SELECT ref_id, segment_start, offset_start_s, offset_end_s,"
                " state FROM recording_refs"
                " WHERE segment_start>=? AND segment_start<?",
                (start - 86400, end + 86400)).fetchall()
    except Exception:  # noqa: BLE001
        return []
    spans = []
    for row in rows:
        seg_start = float(row["segment_start"])
        raw_lo = seg_start + float(row["offset_start_s"])
        raw_hi = seg_start + float(row["offset_end_s"])
        lo = max(start, raw_lo)
        hi = min(end, raw_hi)
        if hi <= lo:
            continue
        # 第 30 轮：裁剪后必须保留**真实文件偏移**。
        # 跨午夜时 lo 被夹到当天 00:00，若仍返回原始 offset_start_s，
        # 前端算出的 currentTime 会少掉被裁掉的那一段（实测提前 60 秒）。
        trimmed_offset_start = float(row["offset_start_s"]) + (lo - raw_lo)
        trimmed_offset_end = float(row["offset_start_s"]) + (hi - raw_lo)
        available = row["state"] == "available"
        spans.append({
            "start": lo,
            "end": hi,
            "ref_id": row["ref_id"],
            "available": available,
            "reason": None if available else "recording_missing",
            # 片段内起点：前端算播放器 currentTime 时不能把 #t= 整段丢掉，
            # 否则会从 0 秒开始播、画面错位。
            "offset_start_s": trimmed_offset_start,
            "offset_end_s": trimmed_offset_end,
            "url": ("/api/convergence/recording/%s#t=%.1f,%.1f" % (
                row["ref_id"], trimmed_offset_start, trimmed_offset_end)),
        })
    spans.sort(key=lambda item: item["start"])
    merged = []
    for span in spans:
        # 只有同一分段文件里的相邻区间才能合并：合并后播放地址仍是那一个
        # 文件，跨文件的区间合并会让后半段播到错误的录像。
        if merged and merged[-1].get("ref_id") == span.get("ref_id") \
                and span["start"] <= merged[-1]["end"] + 1.0 \
                and merged[-1]["available"] == span["available"]:
            merged[-1]["end"] = max(merged[-1]["end"], span["end"])
            merged[-1]["offset_end_s"] = max(
                merged[-1]["offset_end_s"], span["offset_end_s"])
        else:
            merged.append(dict(span))
    return merged


# ---------------------------------------------------------------- 存储与运行

def storage_usage(state):
    """数据目录占用：只读运行时缓存的快照，绝不在请求里扫盘。

    为什么要缓存：``os.walk`` 在几万段录像上会把每次 /api/ui/settings 和
    /api/storage/usage 拖成秒级；运行时的 StorageUsageCache 在后台线程里
    扫描，这里只取它最近一次的结果。运行时尚未接线时如实返回
    ``cache_pending``，而不是临时做一次同步扫描。
    """
    payload = {"schema": ENTITY, "path": _data_dir(state) or None,
               "used": None, "free": None, "writable": None, "cached": False}
    runtime = getattr(state, "runtime", None)
    snapshot_fn = getattr(runtime, "storage_usage_snapshot", None)
    if callable(snapshot_fn):
        try:
            snapshot = snapshot_fn() or {}
        except Exception:  # noqa: BLE001
            snapshot = {}
        if isinstance(snapshot, dict):
            for key in ("path", "used", "free", "total", "writable",
                        "reason", "sampled_at"):
                if key in snapshot:
                    payload[key] = snapshot[key]
            payload["cached"] = True
            return payload
    payload["reason"] = "cache_pending"
    return payload


def open_data_dir(state):
    """在系统文件管理器里打开数据目录（只由用户显式点击触发）。

    拿不到目录或平台不支持时如实返回原因，界面把路径复制出来作为退路，
    不假装"已打开"。
    """
    path = getattr(state, "convergence_db", None)
    root = os.path.dirname(os.path.abspath(str(path))) if path else None
    if not root or not os.path.isdir(root):
        return {"ok": False, "reason": "data_dir_missing", "path": root}
    from .platform import open_in_file_manager
    result = dict(open_in_file_manager(root))
    result.setdefault("path", root)
    return result


def ready_payload(state):
    """就绪：库可用 + 运行时已装配。启动中如实说"没就绪"。"""
    path = getattr(state, "convergence_db", None)
    db_ok = bool(path) and os.path.isfile(str(path))
    runtime = getattr(state, "runtime", None)
    starting = getattr(state, "starting", False) is True
    ready = db_ok and not starting
    payload = {"ready": ready, "database": db_ok,
               "runtime": runtime is not None, "starting": starting}
    if not ready:
        payload["stage"] = "loading" if db_ok else "waiting_database"
    return payload


# ---------------------------------------------------------------- 摄像头增删改

#: 来源类型 → 界面上的固定文案键（前端 copy.devicesAdd.source*）。
SOURCE_KINDS = ("rtsp", "camera", "file")

#: source_kind=rtsp 时可接受的流协议（URL 决定，不新增源类型）
STREAM_PROTOCOLS = ("rtsp", "rtmp", "hls", "http-flv", "srt")

_MASKED = "***"


def mask_source(source):
    """地址脱敏：只保留协议、主机与端口；凭据段与查询串整段抹掉。

    查询串为什么整段抹掉：RTMP/HLS/SRT 平台常把签名令牌放在 query
    （token/sig/sign/expires/passphrase/key…），逐键过滤漏一个就是泄露。
    """
    from .stream_protocols import redact_source
    return redact_source(source)


def _load_venue_for_write(state):
    path = getattr(state, "config_path", None)
    if not path or not os.path.isfile(str(path)):
        return None, None
    from .config import load_venue
    try:
        venue = load_venue(path)
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(venue, dict) or not isinstance(venue.get("cameras"), list):
        return None, None
    return path, venue


def _write_venue(path, venue):
    """写入配置；**不改变已有配置的默认标记语义**。

    关键纪律：
    - 旧配置（没有 policy_defaults 标记）保存后**仍然没有标记**，
      运行时会继续按它们原本的 guard 行为执行——用户只是改了个相机名字，
      不该被悄悄取消原有关注项；
    - 已有标记的配置原样保留；
    - 这里**绝不**为新写出的配置补 generic 标记：那是"新建配置"的职责
      （见 setup_wizard.build_initial_venue），不是"保存"的职责。
    """
    from .setup_wizard import write_config_atomic
    from .config import validate_venue
    errors = validate_venue(venue)
    if errors:
        raise ValueError("；".join(errors))
    write_config_atomic(path, venue, overwrite=True)


def _camera_id_from(name, existing):
    import re
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(name or "")).strip("-").lower()
    if not slug:
        slug = "camera"
    base = slug[:32] or "camera"
    candidate = base
    index = 2
    while candidate in existing:
        candidate = "%s-%d" % (base, index)
        index += 1
    return candidate


def create_camera(state, payload):
    """新增摄像头：写入场所档案（保留上一版 .bak），返回新条目。

    只接受白名单字段；不把请求里的密钥/额外键写进配置。
    """
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    kind = str(body.get("source_kind") or "rtsp")
    if kind not in SOURCE_KINDS:
        return {"ok": False, "reason": "invalid_source_kind"}, 400
    source = body.get("source")
    if not isinstance(source, str) or not source.strip():
        return {"ok": False, "reason": "source_required"}, 400
    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        return {"ok": False, "reason": "name_required"}, 400
    existing = {str(item.get("id")) for item in venue.get("cameras") or []
                if isinstance(item, dict)}
    camera_id = body.get("id") or _camera_id_from(name, existing)
    try:
        from .setup_wizard import _clean_source
        cleaned = _clean_source(kind, source)
    except ValueError as exc:
        return {"ok": False, "reason": str(exc)}, 400
    if camera_id in existing:
        return {"ok": False, "reason": "camera_exists"}, 409
    entry = {
        "id": camera_id,
        "name": name.strip()[:64],
        "enabled": True,
        "source": cleaned,
        "source_kind": kind,
        "detector": {"engine": "none"},
        "record_enabled": body.get("record_enabled") is True,
        "grid": {"rows": 18, "cols": 22},
        "zones": [],
        "schedule": [{"from": "00:00", "to": "23:59"}],
    }
    venue.setdefault("cameras", []).append(entry)
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "camera": {
        "id": camera_id, "name": entry["name"], "source_kind": kind,
        "restart_required": True,
    }}, 200


def update_camera(state, payload):
    """改名 / 启用停用 / 录像开关；只改白名单字段。"""
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    camera_id = str(body.get("id") or "")
    target = None
    for item in venue.get("cameras") or []:
        if isinstance(item, dict) and str(item.get("id")) == camera_id:
            target = item
            break
    if target is None:
        return {"ok": False, "reason": "camera_not_found"}, 404
    if "name" in body:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return {"ok": False, "reason": "name_required"}, 400
        target["name"] = name.strip()[:64]
    if "enabled" in body:
        target["enabled"] = bool(body.get("enabled"))
    if "record_enabled" in body:
        target["record_enabled"] = bool(body.get("record_enabled"))
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "restart_required": True}, 200


def delete_camera(state, payload):
    """删除摄像头；最后一台不允许删除（配置必须有相机）。"""
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    camera_id = str(body.get("id") or "")
    cameras = [item for item in (venue.get("cameras") or [])
               if isinstance(item, dict)]
    kept = [item for item in cameras if str(item.get("id")) != camera_id]
    if len(kept) == len(cameras):
        return {"ok": False, "reason": "camera_not_found"}, 404
    if not kept:
        return {"ok": False, "reason": "last_camera"}, 400
    venue["cameras"] = kept
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "restart_required": True}, 200


def probe_camera(source_kind, source, *, timeout_s=15.0, capture=None):
    """连接测试：打开一次来源，拿到分辨率与一帧截图（可选）。

    诚实边界：
    - 分不清"密码错"与"网络不可达"时不编造：给出 reasons 列表，
      由界面并列展示可排查的方向；
    - 没有 cv2 时明确说这个来源类型不支持测试，不假装成功；
    - 截图只回一次，不落盘。
    """
    import base64
    import time as _time
    started = _time.time()
    result = {"ok": False, "reasons": [], "width": None, "height": None,
              "screenshot": None, "elapsed_ms": None, "masked": mask_source(source)}
    opener = capture
    if opener is None:
        try:
            import cv2
        except Exception:  # noqa: BLE001
            result["reasons"].append("unsupported")
            result["elapsed_ms"] = round((_time.time() - started) * 1000)
            return result

        def opener(target):
            cap = cv2.VideoCapture(target)
            try:
                ok, frame = cap.read()
                if not ok or frame is None:
                    return {"ok": False, "reason": "no_frame"}
                height, width = frame.shape[:2]
                encoded, buffer = cv2.imencode(".jpg", frame,
                                               [int(cv2.IMWRITE_JPEG_QUALITY),
                                                75])
                shot = (base64.b64encode(buffer.tobytes()).decode("ascii")
                        if encoded else None)
                return {"ok": True, "width": int(width), "height": int(height),
                        "screenshot": shot}
            finally:
                cap.release()

    target = source
    if source_kind == "camera":
        try:
            target = int(str(source).strip())
        except (TypeError, ValueError):
            result["reasons"].append("unreachable")
            result["elapsed_ms"] = round((_time.time() - started) * 1000)
            return result
    if source_kind == "file" and not os.path.isfile(str(source)):
        result["reasons"].append("file_missing")
        result["elapsed_ms"] = round((_time.time() - started) * 1000)
        return result
    try:
        probe = opener(target)
    except Exception:  # noqa: BLE001
        probe = {"ok": False, "reason": "open_failed"}
    elapsed = (_time.time() - started) * 1000
    result["elapsed_ms"] = round(elapsed)
    if probe is None or probe.get("ok") is not True:
        reason = (probe or {}).get("reason") or "unreachable"
        if elapsed >= timeout_s * 1000:
            result["reasons"].append("timeout")
        elif reason == "no_frame":
            result["reasons"].append("encoding")
        else:
            result["reasons"].append("unreachable")
        if "@" in str(source):
            # 有凭据段时并列提示可能是账号问题，但不宣称就是它。
            result["reasons"].append("auth")
        return result
    result["ok"] = True
    result["width"] = probe.get("width")
    result["height"] = probe.get("height")
    result["screenshot"] = probe.get("screenshot")
    result["captured_at"] = _time.time()
    return result


# ---------------------------------------------------------------- 设置

#: 设置页在"没有配置"时显示的真实生效默认值。
#: 事件与录像共用一个保留期：默认 30 天。录像器未单独配置时也按它执行，
#: 界面必须显示"现在按几天清理"，而不是留一个空白输入框。
DEFAULT_EVENT_RETENTION_DAYS = 30
DEFAULT_RECORD_RETENTION_DAYS = 7

#: 录像默认落在数据目录下的这个相对路径（_recording_root 按数据目录解析）。
DEFAULT_RECORDING_ROOT = os.path.join("storage", "recordings")


def _effective_number(value, default):
    """(生效值, 是否为默认值)：0 是有效配置（不清理），不能当成"没填"。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default, True
    return value, False


def _number_configured(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value >= 0


def _unified_retention(events_cfg, recording_cfg, primary):
    """唯一保留期：直接走 config.effective_retention_days。

    旧配置可能把事件与录像分开写；读取时允许旧键作为回退，但界面与写入
    只保留一个口径（场所录像保留期），避免"显示一个值、清理按另一个值"。
    返回 (生效天数, 是否默认值)。
    """
    from .config import effective_retention_days
    venue = {"recording": recording_cfg or {}, "events": events_cfg or {}}
    days = effective_retention_days(venue, primary or {})
    configured = any(_number_configured(value) for value in (
        (recording_cfg or {}).get("retention_days"),
        (primary or {}).get("record_retention_days"),
        (events_cfg or {}).get("retention_days"),
        (primary or {}).get("event_retention_days"),
    ))
    return days, not configured


def _data_dir(state):
    """数据目录：优先事件库所在目录，其次配置文件目录；都没有返回空。"""
    for attr in ("convergence_db", "config_path"):
        path = getattr(state, attr, None)
        if path:
            return os.path.dirname(os.path.abspath(str(path)))
    return ""


def default_recording_root(state):
    """录像默认根目录：数据目录/storage/recordings（相对路径由运行时解析）。"""
    base = _data_dir(state)
    if not base:
        return DEFAULT_RECORDING_ROOT
    return os.path.join(base, "storage", "recordings")


def _recording_root_of(recording_cfg):
    """场所档案里的录像根目录（原样返回，解析在运行时按数据目录做）。"""
    cfg = recording_cfg if isinstance(recording_cfg, dict) else {}
    return cfg.get("storage_root") or cfg.get("segments_root")


def settings_view(state):
    """设置页所需的只读视图（不含任何密钥内容）。

    没配的地方返回**实际生效值 + is_default 标记**：输入框显示当前口径，
    而不是留一个空框让用户猜"现在到底按几天清理"。
    """
    path = getattr(state, "config_path", None)
    venue = {}
    if path and os.path.isfile(str(path)):
        try:
            from .config import load_venue
            venue = load_venue(path)
        except Exception:  # noqa: BLE001
            venue = {}
    cameras = [item for item in (venue.get("cameras") or [])
               if isinstance(item, dict)]
    primary = cameras[0] if cameras else {}
    events_cfg = venue.get("events") if isinstance(venue.get("events"), dict) else {}
    recording_cfg = (venue.get("recording")
                     if isinstance(venue.get("recording"), dict) else {})
    notify_cfg = venue.get("notify") if isinstance(venue.get("notify"), dict) else {}
    l3 = venue.get("l3") if isinstance(venue.get("l3"), dict) else {}
    try:
        from .cloud_presets import VERIFIED_AT
    except Exception:  # noqa: BLE001
        VERIFIED_AT = None
    usage = storage_usage(state)
    retention_days, retention_default = _unified_retention(
        events_cfg, recording_cfg, primary)
    cap_gb = primary.get("record_cap_gb")
    cap_default = cap_gb is None
    return {
        "schema": ENTITY,
        "config_available": bool(venue),
        "storage": {
            "record_enabled": bool(primary.get("record_enabled")),
            # 唯一保留期：事件与录像共用，不提供第二个可编辑字段。
            "retention_days": retention_days,
            "retention_days_is_default": retention_default,
            "recording_root": _recording_root_of(recording_cfg),
            "record_cap_gb": cap_gb,
            "record_cap_gb_is_default": cap_default,
            "usage": usage,
        },
        "notify": {
            "push": notify_cfg.get("push") or "auto",
            "webhook": bool((notify_cfg.get("webhook") or {}).get("url")),
            "mqtt": bool((notify_cfg.get("mqtt") or {}).get("host")),
        },
        "understanding": {
            "mode": ("cloud" if l3.get("provider") == "cloud"
                     else "local" if l3.get("enabled") else "off"),
            "provider": l3.get("provider"),
            "provider_verified_at": VERIFIED_AT,
            "model": l3.get("model"),
            "consent": bool(l3.get("image_upload_consent")),
            "key_saved": bool(l3.get("api_key_ref") or l3.get("key_env")),
            "hour_limit": l3.get("cloud_max_calls_per_hour"),
            "day_limit": l3.get("cloud_max_calls_per_day"),
        },
        "cameras": [{"id": item.get("id"),
                     "name": item.get("name") or _friendly_camera_id(
                         item.get("id")) or item.get("id"),
                     "named": bool(isinstance(item.get("name"), str)
                                   and item.get("name").strip())}
                    for item in cameras],
    }


def save_settings(state, payload):
    """保存存储 / 通知 / 相机录像开关；理解配置走既有 /api/config。

    只写白名单字段；写入前做整份档案校验，任何一项不合法就整份拒绝
    （不做"部分保存"——那会让用户以为全存上了）。
    """
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    storage = body.get("storage") if isinstance(body.get("storage"), dict) else {}
    notify = body.get("notify") if isinstance(body.get("notify"), dict) else {}
    changed = False
    # 唯一保留期：事件与录像共用。旧字段名仍然接受，但都写同一个值。
    retention_key = next((key for key in (
        "retention_days", "event_retention_days", "record_retention_days")
        if key in storage), None)
    retention_value = None
    if retention_key is not None:
        value = storage.get(retention_key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) \
                or value < 0:
            return {"ok": False, "reason": "invalid_retention"}, 400
        retention_value = int(value)
    if retention_value is not None:
        # 唯一可编辑口径：写场所录像保留期，并把旧别名归一到这一处，
        # 避免出现"界面一个值、运行时另一个值"。
        venue.setdefault("recording", {})["retention_days"] = retention_value
        events_cfg = venue.get("events")
        if isinstance(events_cfg, dict):
            events_cfg.pop("retention_days", None)
        for item in venue.get("cameras") or []:
            if isinstance(item, dict):
                item.pop("record_retention_days", None)
                item.pop("event_retention_days", None)
        changed = True
    if "record_enabled" in storage or "record_cap_gb" in storage:
        target = None
        for item in venue.get("cameras") or []:
            if isinstance(item, dict):
                target = item
                break
        if target is None:
            return {"ok": False, "reason": "no_camera"}, 400
        if "record_enabled" in storage:
            enabled = bool(storage.get("record_enabled"))
            target["record_enabled"] = enabled
            # 录像总开关必须与相机开关一起写：只改相机时运行时的
            # recording.enabled 仍是 false，界面显示已开启但一段都不录。
            recording = venue.setdefault("recording", {})
            recording["enabled"] = enabled
            if enabled and not _recording_root_of(recording):
                recording["storage_root"] = default_recording_root(state)
            changed = True
        if "record_cap_gb" in storage:
            value = storage.get("record_cap_gb")
            if value in (None, ""):
                target.pop("record_cap_gb", None)
            elif not isinstance(value, (int, float)) or isinstance(value, bool) \
                    or value <= 0:
                return {"ok": False, "reason": "invalid_cap"}, 400
            else:
                target["record_cap_gb"] = float(value)
            changed = True
    if "push" in notify:
        value = str(notify.get("push"))
        if value not in ("auto", "all", "objects", "rules"):
            return {"ok": False, "reason": "invalid_push"}, 400
        venue.setdefault("notify", {})["push"] = value
        changed = True
    if not changed:
        return {"ok": False, "reason": "nothing_to_save"}, 400
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "restart_required": True}, 200


def rules_view(state):
    """提醒规则：默认没有规则；这里如实列出场所档案里各相机的区域规则。"""
    path = getattr(state, "config_path", None)
    if not path or not os.path.isfile(str(path)):
        return {"available": False, "rules": [], "reason": "config_unavailable"}
    try:
        from .config import load_venue
        venue = load_venue(path)
    except Exception:  # noqa: BLE001
        return {"available": False, "rules": [], "reason": "config_unreadable"}
    rules = []
    for camera in venue.get("cameras") or []:
        if not isinstance(camera, dict):
            continue
        for zone in camera.get("zones") or []:
            if not isinstance(zone, dict):
                continue
            for index, rule in enumerate(zone.get("rules") or []):
                if not isinstance(rule, dict):
                    continue
                rules.append({
                    "camera": camera.get("id"),
                    "camera_name": camera.get("name") or camera.get("id"),
                    "zone_id": zone.get("id"),
                    "zone_name": zone.get("name") or zone.get("id"),
                    "index": index,
                    "cls": rule.get("cls"),
                    "template": rule.get("template"),
                    "dwell_s": rule.get("dwell_s"),
                    "severity": rule.get("severity") or "medium",
                })
    return {"available": True, "rules": rules}


def save_rule(state, payload):
    """新增一条提醒规则（挂到该相机的"全画面"区域上）。

    规则必须有区域载体；相机还没有区域时创建 whole-frame（第 0 格），
    这是"整个画面都算"的最小事实，不画一个假的精细圈选。
    """
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    camera_id = str(body.get("camera") or "")
    cls = body.get("cls")
    template = body.get("template") or "enter-dwell"
    if not isinstance(cls, str) or not cls.strip():
        return {"ok": False, "reason": "cls_required"}, 400
    if template not in ("enter-dwell", "loiter", "immediate"):
        return {"ok": False, "reason": "invalid_template"}, 400
    target = None
    for item in venue.get("cameras") or []:
        if isinstance(item, dict) and str(item.get("id")) == camera_id:
            target = item
            break
    if target is None:
        return {"ok": False, "reason": "camera_not_found"}, 404
    zones = target.setdefault("zones", [])
    zone = None
    for item in zones:
        if isinstance(item, dict) and item.get("id") == "whole-frame":
            zone = item
            break
    if zone is None:
        grid = target.get("grid") or {}
        rows = int(grid.get("rows") or 18)
        cols = int(grid.get("cols") or 22)
        cells = list(range(min(rows * cols, 24)))
        zone = {"id": "whole-frame", "name": "全画面", "cells": cells,
                "rules": []}
        zones.append(zone)
    try:
        dwell = float(body.get("dwell_s") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "invalid_dwell"}, 400
    severity = str(body.get("severity") or "medium")
    if severity not in ("low", "medium", "high"):
        return {"ok": False, "reason": "invalid_severity"}, 400
    zone.setdefault("rules", []).append({
        "cls": cls.strip(), "template": template, "dwell_s": max(0.0, dwell),
        "severity": severity,
    })
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "restart_required": True}, 200


def delete_rule(state, payload):
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable"}, 400
    body = payload if isinstance(payload, dict) else {}
    camera_id = str(body.get("camera") or "")
    zone_id = str(body.get("zone_id") or "")
    try:
        index = int(body.get("index"))
    except (TypeError, ValueError):
        return {"ok": False, "reason": "invalid_index"}, 400
    removed = False
    for item in venue.get("cameras") or []:
        if not isinstance(item, dict) or str(item.get("id")) != camera_id:
            continue
        for zone in item.get("zones") or []:
            if not isinstance(zone, dict) or zone.get("id") != zone_id:
                continue
            rules = zone.get("rules")
            if isinstance(rules, list) and 0 <= index < len(rules):
                rules.pop(index)
                removed = True
    if not removed:
        return {"ok": False, "reason": "rule_not_found"}, 404
    try:
        _write_venue(path, venue)
    except (ValueError, OSError) as exc:
        return {"ok": False, "reason": str(exc)[:200]}, 400
    return {"ok": True, "restart_required": True}, 200


def cleanup_storage(state, payload):
    """按保留天数清理已闭合事件：先预览，确认后才删。

    只删「已闭合且结束早于保留期」的事件；保留天数缺失或为 0 时不清理
    （0 在配置里的语义就是"不清理"，这里保持一致）。预览与执行返回同一
    口径的条数，确认框里显示的就是将要删除的数量。
    """
    body = payload if isinstance(payload, dict) else {}
    confirm = body.get("confirm") is True
    path, venue = _load_venue_for_write(state)
    if venue is None:
        return {"ok": False, "reason": "config_unavailable", "events": 0}, 400
    events_cfg = venue.get("events") if isinstance(venue.get("events"), dict) \
        else {}
    retention = events_cfg.get("retention_days")
    if not isinstance(retention, (int, float)) or isinstance(retention, bool) \
            or retention <= 0:
        return {"ok": False, "reason": "retention_not_set", "events": 0}, 400
    cutoff = time.time() - float(retention) * 86400.0
    store = _store(state)
    if store is None:
        return {"ok": False, "reason": "convergence_unavailable",
                "events": 0}, 400
    try:
        ids = store.closed_events_before(cutoff)
        if not confirm:
            return {"ok": True, "events": len(ids), "bytes": 0,
                    "preview": True, "retention_days": retention}, 200
        result = store.delete_events(ids)
        return {"ok": True, "events": result.get("events", 0), "bytes": 0,
                "preview": False, "retention_days": retention}, 200
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "cleanup_failed", "events": 0}, 500
    finally:
        store.close()


def confirm_cleanup(state, payload):
    """确认运行时暂时挂起的那一轮清理计划。

    只接受运行时自己给出的 token：token 绑定"当时的候选事件与过期分段"，
    计划变化后旧 token 立即失效；错误/空 token 一律拒绝。
    """
    body = payload if isinstance(payload, dict) else {}
    token = body.get("token")
    if not isinstance(token, str) or not token.strip():
        return {"ok": False, "reason": "token_required"}, 400
    runtime = getattr(state, "runtime", None)
    confirm_fn = getattr(runtime, "confirm_cleanup", None)
    if not callable(confirm_fn):
        return {"ok": False, "reason": "runtime_unavailable"}, 503
    try:
        accepted = confirm_fn(token.strip())
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "confirmation_failed"}, 500
    if not accepted:
        return {"ok": False, "reason": "confirmation_invalid"}, 409
    return {"ok": True, "confirmed": True}, 200
