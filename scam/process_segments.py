"""process_segments.py —— 事件内过程段整理与静默拆分关联查询（解法②第一版）。

契约（Linux五点信息损失解法.md ②，全部只读/纯关联，零事件改写）：
- 不改 event_id，不重开，不自动拆并事件行；本模块不写任何事件边界；
- 事件内的观察**另外**整理成过程段，可按更紧的时间、画面区域，以及已经
  到达的轨迹来分；不为此让快路径等待对象检测；
- L2/L3 按过程段组织问题和材料：同一事件里同时发生的两件事不能合成一个
  问题——过程段是"同一事件内再细分"的组织单位，不是新事件；
- 同一动作被静默间隔拆成两个事件时，只增加一条可逆关联
  （EventStore.event_links，kind='quiesce_split'，由 EventProjector 在
  quiesce_gap 拆分分支幂等写入）。两个事件的时间与编号都不改，已发通知
  不重推；理解可以把两段材料放在一起看，每张帧仍经 event_observations
  标明来自哪个事件；
- 原始观察始终可查；桌面"这一段是被合成了还是被拆开了"的呈现属后续刀，
  本模块先提供后端最小查询面 describe_split。

分段语义（segment_observations）：
- 输入按 observed_at 升序整理（不要求调用方预排序；同一时刻按
  observation_id 稳定排序，保证同输入同输出）；
- 相邻观察间隔 > gap_s → 开新过程段；间隔恰等于 gap_s 不拆（">"语义，
  与 EventProjector 的 merge_gap 判定一致）；
- 每段 {"segment_index", "start", "end", "observation_ids", "kinds"}；
  segment_index 从 0 连续递增；observation_ids 保持时间序；kinds 为段内
  出现过的观察类别（去重、字典序）；
- 空输入返回 []；
- region_key 是**预留钩子**：画面区域与已到达轨迹分段的钩子，轨迹数据
  到达后接入。本版不启用——传入任何值都不改变时间分段结果。

输入接受 sqlite3.Row / dict / Observation 等任何提供 ``observed_at``、
``observation_id``、``kind`` 的下标式或属性式对象。
"""

from __future__ import annotations

#: 静默拆分关联的 kind（EventProjector 写入、桌面判定面读取共用此常量）。
QUIESCE_SPLIT_KIND = "quiesce_split"

#: describe_split 返回的事件侧基本字段（桌面"合成/拆开"判定所需最小集）。
_EVENT_SUMMARY_FIELDS = ("event_id", "camera_id", "run_id", "t_start",
                         "t_last", "t_end", "end_reason", "state",
                         "observation_count")


def _field(obs, name):
    """下标式（Row/dict）优先，属性式（Observation）兜底。"""
    try:
        return obs[name]
    except (TypeError, KeyError, IndexError):
        return getattr(obs, name)


def segment_observations(observations, *, gap_s=5.0, region_key=None):
    """把一个事件内的观察整理成过程段（解法②；纯函数，不落库）。

    observations：事件内的观察序列（sqlite3.Row/dict/Observation 均可，
    见模块 docstring）；gap_s：相邻观察拆段间隔（秒，必须为正）；
    region_key：画面区域与已到达轨迹分段的钩子，轨迹数据到达后接入
    （本版不启用，传入不改变结果）。

    返回 list[dict]，每段
    {"segment_index", "start", "end", "observation_ids", "kinds"}；
    空输入返回 []。分段只整理归属关系，不产生、不改写任何事件行，
    原始观察与 event_observations 归属不受影响。
    """
    if gap_s <= 0:
        raise ValueError("gap_s 必须为正数: %r" % (gap_s,))
    ordered = sorted(
        observations,
        key=lambda o: (float(_field(o, "observed_at")),
                       str(_field(o, "observation_id"))))
    segments = []
    current = None
    for obs in ordered:
        t = float(_field(obs, "observed_at"))
        oid = str(_field(obs, "observation_id"))
        kind = _field(obs, "kind")
        if current is None or t - current["end"] > gap_s:
            current = {"segment_index": len(segments), "start": t, "end": t,
                       "observation_ids": [oid], "kinds": {kind}}
            segments.append(current)
        else:
            current["end"] = t
            current["observation_ids"].append(oid)
            current["kinds"].add(kind)
    for seg in segments:
        seg["kinds"] = sorted(seg["kinds"])
    return segments


def describe_split(store, event_a_id, event_b_id):
    """两事件之间是否已有可逆关联（桌面"合成/拆开"判定的最小查询面）。

    返回 {"linked": bool, "kind": str|None, "reason": str|None,
          "a": dict|None, "b": dict|None}：
    - link 双向查（a→b 或 b→a 都算关联）；linked=False 时 kind/reason
      为 None；
    - a/b 是事件基本字段（_EVENT_SUMMARY_FIELDS），供桌面并排呈现两段的
      时间与编号；事件行不存在（已删除/传错 id）时对应侧为 None，
      不伪造字段；
    - 只读：不写任何行，不改事件时间与编号，不重推任何通知。

    举例：同一动作被静默间隔拆成事件 A、B 后，describe_split(store, A, B)
    返回 linked=True、kind='quiesce_split'、reason 带间隔秒数——桌面据此
    显示"这两段原是同一动作被拆开"，理解链据此把两段材料放在一起看。
    """
    ids = (str(event_a_id), str(event_b_id))
    sides = {}
    for side, event_id in zip(("a", "b"), ids):
        row = store.get_event(event_id)
        sides[side] = ({name: row[name] for name in _EVENT_SUMMARY_FIELDS}
                       if row is not None else None)
    link = None
    for row in store.list_event_links(event_a_id):
        pair = (row["a_event_id"], row["b_event_id"])
        if ids == pair or (ids[1], ids[0]) == pair:
            link = row
            break
    return {"linked": link is not None,
            "kind": link["kind"] if link is not None else None,
            "reason": link["reason"] if link is not None else None,
            "a": sides["a"],
            "b": sides["b"]}
