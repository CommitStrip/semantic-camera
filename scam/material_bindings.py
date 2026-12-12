"""material_bindings.py —— Linux 收敛运行时的材料池**只读绑定来源**（解法④）。

`EventMaterialPool.observe()` 只在绑定来源返回 ``status="unique"`` 时跨窗
汇聚；来源缺失/形状不符一律 ``binding_source_missing`` 不聚合（绝不猜事件）。
Win11 侧的生产来源是 `EventProgress.resolve_material_binding`（进程内事实链
快照）。Linux 收敛链没有该注册表——事件真值在 SQLite（`EventStore`），本模块
就是 Linux 侧的等价只读适配：**把"帧时间落在哪个开放事件窗内"这件已经落库的
事实，翻译成池合同要求的绑定结果**。

判定（诚实三态，与任务书一致）：
- 按帧观察钟（``t_capture_ms/1000``，秒——``events.t_start`` 同一纪元秒口径）
  查 ``EventStore.find_events_spanning(camera_id, t)``，只保留
  ``state='open'`` 且 ``run_id`` 与观察身份一致的事件行（开放事件按库既有
  语义匹配 ``[t_start, ∞)``——迟到观察的归属判定同源，不在池边界另造
  第二套时间窗合同）；
- 0 个覆盖事件 → ``{"status": "unbound", "reason": "no_open_event"}``；
- ≥2 个不同 event_id → ``{"status": "not_aggregatable",
  "reason": "ambiguous_event_window"}``（单相机不可重叠开放事件是投影器
  既有不变量；恢复/并发缺陷造成重叠时**绝不挑一个**）；
- 恰 1 个 → ``{"status": "unique", "binding": {...}, "frames": (...)}``。
  ``binding`` 的键集照抄 ``event_progress.resolve_material_binding`` 的
  合同形状（camera/run/config/object/track/event/occurrence/t_start/
  t_last/time_kind/t_ms/association_frame_id/frame_id/binding_reason）；
  Linux 事件行没有的键（track 分身、occurrence、association frame）如实
  给 None，**不编造**。``frames`` 只含确被该事件时间窗覆盖的输入帧
  （``{frame_id, t_ms, time_kind}``，同生产来源的行形状）——落在窗外的帧
  不是该事件的材料，不入结果（池侧只聚合 ``frames`` 列出的帧）。

身份防串绑（与池的 ``_binding_identity_mismatch`` 语义对齐）：
- ``camera_id``：查询参数本身（find_events_spanning 按相机过滤）；
- ``run_id``：**逐行核对**——开放事件行的 run_id 必须与观察 run_id 全等，
  跨运行的开放事件不参与绑定（防重启/换源后旧运行开放事件串绑）；
- ``config_version``：``events`` 表没有配置列——该身份由调用方
  （``observe(config_version=...)``）携带，本适配把调用参数**原样回显**进
  ``binding``，池边界再核一次回显=参数。跨配置结构上不可能串绑：池键
  第一级就是 ``(camera, run, config)``（``event_materials._KEY_*``）。

红线（本模块的存在前提）：
- **零写库**：对 ``EventStore`` 只调用只读 SELECT 方法
  （``find_events_spanning``）；绝不 INSERT/UPDATE、绝不建事件、绝不改
  事件行、绝不 commit。连接纪律沿 ``EventStore`` 既有用法
  （``scam/event_store.connect`` 注释：连接允许跨线程使用，并发正确性由
  单写者语义与 SQLite 事务承担——理解 worker 共享主连接是同款先例）。
- 对象归属不冒充：帧观察没有声明对象（``object_ids`` 空）时
  ``binding["object_id"]`` 为 None——事件页照常按事件键建立（池键允许
  对象槽为空），**绝不代调用方在帧内挑一个对象**。声明恰一个对象且该
  对象确在事件 ``object_refs`` 里时才回填；多对象帧由池侧
  ``multi_object`` 闸门拒绝（C155 车道 B），本适配不重复裁决。
- 查询异常不外抛：统一按 ``unbound`` + 受控原因返回（池侧另有
  ``binding_source_error:<Type>`` 兜底），绝不把数据库抖动变成读帧/投递
  线程的故障域。

诚实边界：绑定窗口用事件行的 ``t_start``/``t_last``（秒）。事件闭合后
（``state='closed'``）到达的帧不绑定——事件材料聚合面向**进行中**事件；
已闭合事件的补料归理解链既有 late-archive 路径，不归本池。
"""

from __future__ import annotations

import math

#: 绑定依据码（受控词表；进 binding["binding_reason"]，≤32 字符）。
BINDING_REASON_EVENT_WINDOW_COVER = "event_window_cover"


def _finite_positive(value):
    """有限正数→float；其余（含 bool/NaN/≤0）→None（不猜）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _text(value, limit=160):
    """有界文本回显（None 原样；不发明值）。"""
    if value is None:
        return None
    return str(value)[:limit]


def _binding_result(status, reason):
    """受控三态返回形状（与 ``EventProgress._binding_result`` 同形）。"""
    return {"status": status, "reason": reason, "binding": None,
            "frames": ()}


class EventStoreMaterialBindings:
    """``EventStore`` 只读查询 → ``EventMaterialPool`` 绑定合同适配器。

    ``store`` 是运行时已有的 ``EventStore`` 实例（或同库另开的只读实例）。
    本类持有它**只为查询**：没有任何写方法调用，也没有自己的锁——并发
    纪律由 EventStore 既有跨线程合同承担（见模块 docstring）。
    """

    def __init__(self, store):
        self._store = store

    # -- 池合同入口 ----------------------------------------------------------

    def resolve_material_binding(self, *, camera_id, run_id, config_version,
                                 object_ids=(), frames=(),
                                 frame_time_kind=None):
        """只读回答：这批帧属于哪个**开放**事件窗（三态；零写库）。"""
        if not camera_id or not run_id or config_version is None \
                or isinstance(config_version, bool):
            return _binding_result("unbound", "identity_incomplete")
        frame_rows = []
        kinds = set()
        for row in frames or ():
            if not isinstance(row, dict) or row.get("frame_id") is None:
                return _binding_result("unbound", "frames_invalid")
            t_ms = _finite_positive(row.get("t_capture_ms"))
            if t_ms is None:
                return _binding_result("unbound", "frames_invalid")
            row_kind = row.get("timestamp_kind", frame_time_kind)
            if frame_time_kind is not None and row_kind is not None \
                    and row_kind != frame_time_kind:
                return _binding_result("unbound", "time_kind_mismatch")
            if row_kind is not None:
                kinds.add(str(row_kind))
            frame_rows.append((_text(row.get("frame_id")), t_ms, row_kind))
        if not frame_rows:
            return _binding_result("unbound", "frames_invalid")
        try:
            return self._resolve_locked_read(
                camera_id=str(camera_id), run_id=str(run_id),
                config_version=config_version, object_ids=object_ids,
                frame_rows=frame_rows,
                time_kind=(str(frame_time_kind) if frame_time_kind is not None
                           else (sorted(kinds)[0] if len(kinds) == 1 else None)))
        except Exception as exc:             # 只读查询异常不得外抛
            return _binding_result("unbound",
                                   "event_store_error:%s" % (type(exc).__name__,))

    # -- 投递点用的轻量提示查询（非池合同；同样只读） ------------------------

    def covering_open_event_id(self, camera_id, run_id, t_s):
        """该相机该时刻覆盖中的**开放**事件 id（0/多命中返回 None，不猜）。

        供投递点/feeder 决定窗口分组提示；身份判定仍以
        ``resolve_material_binding`` 为准。任何异常返回 None。
        """
        try:
            rows = self._covering_events(str(camera_id), str(run_id),
                                         float(t_s))
            if len(rows) == 1:
                return rows[0]["event_id"]
            return None
        except Exception:                    # noqa: BLE001 - 提示查询绝不抛
            return None

    # -- 内部：只读查询 ------------------------------------------------------

    def _covering_events(self, camera_id, run_id, t_s):
        """覆盖时刻 t_s 且 run_id 一致的**开放**事件行（sqlite3.Row 列表）。"""
        rows = self._store.find_events_spanning(camera_id, t_s)
        matched = []
        for row in rows or ():
            if row["state"] != "open":
                continue
            if str(row["run_id"]) != run_id:
                continue
            matched.append(row)
        return matched

    def _resolve_locked_read(self, *, camera_id, run_id, config_version,
                             object_ids, frame_rows, time_kind):
        """逐帧只读查询并按三态合同回答（异常由调用方兜底）。"""
        t_s_by_frame = [(frame_id, t_ms / 1000.0)
                        for frame_id, t_ms, _kind in frame_rows]
        # 逐帧查覆盖事件；同一查询结果按相机+时刻天然可复用（单相机开放
        # 事件不重叠——同一时刻最多一条），不必额外缓存。
        per_frame_events = {}
        event_rows = {}
        for frame_id, t_s in t_s_by_frame:
            for row in self._covering_events(camera_id, run_id, t_s):
                event_id = row["event_id"]
                per_frame_events.setdefault(frame_id, set()).add(event_id)
                event_rows[event_id] = row
        event_ids = set(event_rows)
        if not event_ids:
            return _binding_result("unbound", "no_open_event")
        if len(event_ids) > 1:
            return _binding_result("not_aggregatable",
                                   "ambiguous_event_window")
        event_id = next(iter(event_ids))
        row = event_rows[event_id]
        covered = [(frame_id, t_ms, kind)
                   for frame_id, t_ms, kind in frame_rows
                   if event_id in per_frame_events.get(frame_id, ())]
        if not covered:
            # 理论不可达（有命中必有一帧覆盖）；保守按未绑定处理，不猜。
            return _binding_result("unbound", "no_open_event")
        # 对象归属：声明恰一个对象、且确在该事件 object_refs 里才回填。
        object_refs = []
        raw_refs = row["object_refs"]
        if isinstance(raw_refs, str) and raw_refs:
            import json as _json
            try:
                loaded = _json.loads(raw_refs)
                if isinstance(loaded, list):
                    object_refs = [str(ref) for ref in loaded if ref]
            except ValueError:
                object_refs = []
        declared = [str(ref) for ref in (object_ids or ()) if ref]
        object_id = None
        if len(declared) == 1 and declared[0] in object_refs:
            object_id = declared[0]
        first_t_ms = covered[0][1]
        binding = {
            "camera_id": camera_id,
            "run_id": run_id,
            "config_version": config_version,
            "object_id": _text(object_id),
            "track_id": None,                # Linux 事件行无 track 分身：不编造
            "event_id": _text(event_id),
            "event_occurrence": None,        # 事件行无 occurrence 计数：不编造
            "event_t_start": float(row["t_start"]),
            "event_t_last": float(row["t_last"]),
            "time_kind": _text(time_kind, 32),
            "t_ms": float(first_t_ms),
            "association_frame_id": None,    # 无确认帧事实：不编造
            "frame_id": _text(covered[0][0]),
            "binding_reason": BINDING_REASON_EVENT_WINDOW_COVER,
        }
        frames = tuple({
            "frame_id": frame_id,
            "t_ms": float(t_ms),
            "time_kind": _text(kind, 32),
        } for frame_id, t_ms, kind in covered)
        return {
            "status": "unique",
            "reason": None,
            "binding": binding,
            "frames": frames,
        }
