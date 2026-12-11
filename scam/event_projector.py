"""event_projector.py —— 唯一事件投影器（收敛设计 §4.1/§4.3）。

EventProjector 是整个运行时**唯一**可以创建、推进、关闭 Event 的组件。
它只消费原始观察（Observation），绝不消费模型文本；连续变化的归并由
时间相邻（merge_gap_s）、相机×运行身份（camera_id × run_id）与原始证据
决定，与文本相似度无关。无规则、无检测器、零对象都不能阻断基础事件——
这是收敛设计的存立条件（§1 停止条件 2）。

归并与迟到策略（§4.3 "迟到结果只追加归档说明，不重开已关闭事件"）：
- 同 run 内相邻（间隔 ≤ merge_gap_s）→ 推进同一事件；
- 间隔超限 → 旧事件以 quiesce_gap 闭合于其最后观察时刻，新观察开新事件；
- 跨 run 到来 → 旧事件以 run_end 闭合，新 run 开新事件；
- 迟到观察（同相机同 run）落在已闭合事件时间窗内、或其闭合后
  merge_gap_s 内的缓冲尾 → 只以 late_archive 归档，事件行绝不重开、
  时间绝不改写；
- 迟到观察远早于开放事件起点（超过归并窗）→ 以 late_archive 挂入开放
  事件但不改任何边界（成员关系=事件存活期间送达，角色=迟到）；
- 无窗可归且无开放事件 → 开新事件（诚实回溯，不伪造归属）；
- 旧运行的乱序观察既无已闭合窗可归、又不属于当前开放运行 → 仅保留原始
  观察为 unassigned_late，不关闭当前运行、不伪造归属；
- 重复投递（同 observation_id 已归属）→ dropped_duplicate，幂等重放安全
  （崩溃于"记录观察"与"归属"之间后重放可正确续接）。

对象结果的对齐（attach_observation，与变化观察共用同一条迟到规则）：
- 时间落在已闭合事件窗内（含闭合后 merge_gap_s 缓冲尾）→ late_archive
  归档进该事件；绝不重开、绝不改写边界与 event_id，也绝不为对象新建
  事件（对象不是事件存在的前提）；
- 属于当前开放事件窗口语义（含起点前 merge_gap_s 缓冲）→ attached；
- 对不上任何事件 → 保持未归属（EventStore.list_unattached_observations
  可按相机与时间窗查询），不伪造归属。

提醒与更正政策：迟到对齐只改归属角色（member→late_archive 的归档语义），
不产生任何新的对外通知，同一条告警绝不因对象补充而重推；"当时触发理解
或提醒时收到了什么"与"后来补进了什么"由已有 description_versions 版本
区分。撤销/更正默认**不自动重推、不自动另发**（设计待决定）。

过程段与可逆关联（解法②）：事件边界零改写——间隔超限拆分（quiesce_gap）
只在"旧闭合事件 → 新开放事件"之间幂等追加一条**可逆关联**
（EventStore.event_links，kind='quiesce_split'，reason 带间隔秒数），
event_id、t_start/t_end、观察归属与编号全部不变，已发通知不重推
（本投影器从不发通知，通知面在 convergence_notify）。关联写入失败只丢
关联、绝不回滚观察投影主链。事件内观察的过程段整理是独立查询面
（scam/process_segments.py），不参与投影、不让快路径等待。

时间诚实：tick/闭合时刻一律取最后观察时刻（观察停止即事件结束），
不用调度器时钟冒充事件边界。shutdown() 只记正常原因 shutdown；
崩溃恢复由装配根启动时以 crash_recovery 批量闭合（§7），不经本类。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

from scam.event_store import EventStore  # noqa: F401  端口类型标注
from scam.observation import MEDIA_TIME_KINDS, Observation

#: 投影动作白名单（审计与通知的消费合同）。
ACTIONS = ("opened", "advanced", "closed", "archived_late",
           "unassigned_late", "dropped_duplicate", "attached",
           "unassociated")

#: 事件身份哈希算法版本前缀。
_EVENT_ID_ALGO_VERSION = "evt-v1"


def event_identity(camera_id, run_id, opened_by_observation):
    """事件身份由（相机, 运行, 开场观察）派生：同一观察流重放得到同一
    事件身份——崩溃重放/迁移重放均幂等。"""
    blob = "|".join([_EVENT_ID_ALGO_VERSION, camera_id, run_id,
                     opened_by_observation])
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class ProjectorDecision:
    """一次投影动作的审计记录。reason 面向人读，action 面向程序消费。"""

    action: str
    event_id: str | None
    reason: str
    observation_id: str | None = None


class EventProjector:
    """唯一事件生命周期权威。每个实例绑定一个 EventStore（单写者）。

    参数：merge_gap_s=相邻归并窗（秒）；quiesce_s=静默闭合窗（秒）。
    两窗只作用于原始观察时间，装配根按相机器材特性注入，不在此藏默认
    产品策略。
    """

    def __init__(self, store, *, merge_gap_s=10.0, quiesce_s=30.0):
        if merge_gap_s <= 0 or quiesce_s <= 0:
            raise ValueError("merge_gap_s/quiesce_s 必须为正数")
        self.store = store
        self.merge_gap_s = float(merge_gap_s)
        self.quiesce_s = float(quiesce_s)

    # ---- 观察入口（生产主链） ----

    def observe_in_transaction(self, obs: Observation):
        """在调用方已开启的事务内投影；不自行提交。

        与 observe() 语义一致，唯一区别是事务边界由调用方掌握——供同帧
        多条观察合并提交，避免逐条 commit 造成落库排队。
        """
        if not isinstance(obs, Observation):
            raise TypeError("observe_in_transaction 只接受 Observation")
        existing = self.store.attachment_of(obs.observation_id)
        if existing is not None:
            return [ProjectorDecision(
                "dropped_duplicate", existing["event_id"],
                "观察已归属事件，重复投递被去重", obs.observation_id)]
        stream_watermark = self._watermark(obs)
        self.store.record_observation(obs, commit=False)
        return self._project_locked(obs, stream_watermark)

    def observe(self, obs: Observation):
        """投递一条观察，返回本次产生的全部动作（可能先闭合再开新）。

        观察、事件、归属与事件计数在同一 SQLite 事务中提交；任一步异常整体
        回滚，不能留下空事件或已落库未归属的半状态。

        迟到判定使用本相机已持久化观察的流水位（latest_observed_at）：只有
        时间早于该流水位的观察才可能是乱序；按时间到达的顺序观察绝不能因为
        落在旧事件尾部而被归档。
        """
        if not isinstance(obs, Observation):
            raise TypeError("observe 只接受 Observation（原始观察合同）")

        existing = self.store.attachment_of(obs.observation_id)
        if existing is not None:
            # 幂等重放：已归属的观察不二次投影（含崩溃后重放）。
            return [ProjectorDecision(
                "dropped_duplicate", existing["event_id"],
                "观察已归属事件，重复投递被去重", obs.observation_id)]

        with self.store.transaction():
            stream_watermark = self._watermark(obs)
            self.store.record_observation(obs, commit=False)
            decisions = self._project_locked(obs, stream_watermark)
        return decisions

    def _watermark(self, obs):
        """媒体时间轴（文件分析）按运行各算流水位；实时按相机。"""
        if obs.time_kind in MEDIA_TIME_KINDS:
            return self.store.latest_observed_at(obs.camera_id,
                                                 run_id=obs.run_id)
        return self.store.latest_observed_at(obs.camera_id)

    def _project_locked(self, obs, stream_watermark):
        """（持事务）按已持久化流水位完成一次投影。"""
        is_out_of_order = (stream_watermark is not None
                           and obs.observed_at < stream_watermark)

        # 仅真正乱序的观察才考虑归档：同相机同 run 且落在已闭合事件时间窗
        # 或其后 merge_gap_s 缓冲尾内。顺序到达的新观察永不进入历史事件。
        archive_target = (self._archive_target(obs) if is_out_of_order
                          else None)
        open_ev = self.store.get_open_event(obs.camera_id)

        if archive_target is not None:
            self.store.attach_observation(
                archive_target, obs.observation_id, "late_archive",
                commit=False)
            return [ProjectorDecision(
                "archived_late", archive_target,
                "乱序观察归档进已闭合事件，事件行未改写",
                obs.observation_id)]

        if open_ev is None:
            return [self._open_for(obs)]

        if open_ev["run_id"] != obs.run_id:
            if is_out_of_order:
                # 旧运行的乱序观察没有可归档的闭合窗：保留原始观察，不关闭
                # 当前运行、不为旧 run 重开事件。
                return [ProjectorDecision(
                    "unassigned_late", None,
                    "旧运行乱序观察无可归档事件；保留原始观察但不归属任何事件",
                    obs.observation_id)]
            # 新运行到达：闭合旧运行开放事件并开新事件。
            self.store.close_event(open_ev["event_id"], open_ev["t_last"],
                                   "run_end", commit=False)
            decision = ProjectorDecision(
                "closed", open_ev["event_id"],
                "观察属于新运行，旧运行事件闭合于最后观察时刻",
                obs.observation_id)
            return [decision, self._open_for(obs)]

        if obs.observed_at >= open_ev["t_last"]:
            gap = obs.observed_at - open_ev["t_last"]
            if gap > self.merge_gap_s:
                self.store.close_event(open_ev["event_id"],
                                       open_ev["t_last"], "quiesce_gap",
                                       commit=False)
                decision = ProjectorDecision(
                    "closed", open_ev["event_id"],
                    "与上一观察间隔 %.1fs 超过归并窗 %.1fs，事件闭合"
                    % (gap, self.merge_gap_s), obs.observation_id)
                opened = self._open_for(obs)
                # 解法②：拆分只追加可逆关联，事件行零改写（见模块头）。
                self._record_quiesce_split(open_ev["event_id"],
                                           opened.event_id, gap)
                return [decision, opened]
            self._advance(open_ev["event_id"], obs)
            return [ProjectorDecision(
                "advanced", open_ev["event_id"],
                "相邻观察（间隔 %.1fs ≤ 归并窗）推进同一事件" % gap,
                obs.observation_id)]

        if obs.observed_at >= open_ev["t_start"]:
            # 乱序但落在开放事件窗内（同 run）：归入本事件，起点如实回撤。
            self._advance(open_ev["event_id"], obs)
            return [ProjectorDecision(
                "advanced", open_ev["event_id"],
                "同运行乱序观察归入开放事件，t_start 如实回撤",
                obs.observation_id)]

        if open_ev["t_start"] - obs.observed_at <= self.merge_gap_s:
            # 略早于开放事件起点（≤ 归并窗）：回撤起点并入。
            self._advance(open_ev["event_id"], obs)
            return [ProjectorDecision(
                "advanced", open_ev["event_id"],
                "同运行缓冲观察略早于事件起点，t_start 如实回撤",
                obs.observation_id)]

        # 远早于开放事件起点（时钟回跳等病态场景）：只归档不改边界。
        self.store.attach_observation(
            open_ev["event_id"], obs.observation_id, "late_archive",
            commit=False)
        return [ProjectorDecision(
            "archived_late", open_ev["event_id"],
            "观察时间远早于开放事件起点，仅归档不改写边界",
            obs.observation_id)]

    def _archive_target(self, obs):
        """迟到归档目标：时间窗命中或缓冲尾邻接的最近已闭合事件
        （同相机同 run）。无目标返回 None。"""
        candidates = self.store.find_archive_targets(
            obs.camera_id, obs.run_id, obs.observed_at, self.merge_gap_s)
        for row in reversed(candidates):           # 最近的历史段优先
            if row["t_start"] <= obs.observed_at <= row["t_end"]:
                return row["event_id"]             # 时间窗命中
            if row["t_end"] < obs.observed_at:
                return row["event_id"]             # 缓冲尾邻接（查询已收窄）
        return None

    def _record_quiesce_split(self, closed_event_id, opened_event_id, gap_s):
        """解法②：静默间隔拆分只追加一条可逆关联，事件行零改写。

        - 幂等：同一 (旧事件, 新事件, 'quiesce_split') 已存在时
          add_event_link 返回 False，不产生第二行（崩溃重放安全）；
        - 可逆：EventStore.remove_event_link 可删，事件行永不动；
        - 异常隔离：关联写入失败（坏 store/旧库缺表/约束冲突）只丢关联，
          绝不回滚观察投影主链的事件语义；
        - 不重推：本投影器从不发通知，关联追加不产生任何对外动作。
        """
        try:
            self.store.add_event_link(
                closed_event_id, opened_event_id, "quiesce_split",
                "静默间隔 %.1fs 超过归并窗 %.1fs，同一动作可能被拆成两个"
                "事件（可逆关联）" % (gap_s, self.merge_gap_s),
                commit=False)
        except Exception:
            # 关联是纯增量旁注：失败不影响观察、事件与归属的提交。
            pass

    # ---- 周期与生命周期出口（装配根调用） ----

    def attach_observation(self, obs, *, role="member"):
        """把对象/人工标注等补充观察对齐到事件，不创建、不推进事件边界。

        对象结果对齐已有迟到规则（§4.3），三分支：
        - 有开放事件且观察时间在其窗口语义内（含起点前 merge_gap_s 缓冲）
          → attached（角色用调用方给的 role，默认 member），边界不变；
        - 无开放事件、或观察明显早于开放事件窗口（t_start - merge_gap_s
          之前）→ 按迟到规则找同相机同 run 的已闭合事件：时间落在其窗内
          或闭合后 merge_gap_s 缓冲尾 → 以 late_archive 归档进该事件；
          绝不重开、绝不改写 t_start/t_end/event_id；
        - 都对不上 → unassociated：观察保留原始记录、保持未归属
          （EventStore.list_unattached_observations 可按时间查询）。

        三条分支都绝不为对象新建事件（对象不是事件存在的前提）。

        提醒与更正政策：迟到对齐只改归属角色（member→late_archive 的归档
        语义），不产生任何新的对外通知，同一条告警绝不因对象补充而重推；
        "当时触发理解或提醒时收到了什么"与"后来补进了什么"由已有
        description_versions 版本区分。撤销/更正默认不自动重推、不自动
        另发（设计待决定）。
        """
        if not isinstance(obs, Observation):
            raise TypeError("attach_observation 只接受 Observation")
        with self.store.transaction():
            self.store.record_observation(obs, commit=False)
            open_ev = self.store.get_open_event(obs.camera_id)
            if open_ev is not None and (
                    obs.observed_at
                    >= open_ev["t_start"] - self.merge_gap_s):
                self.store.attach_observation(
                    open_ev["event_id"], obs.observation_id, role,
                    commit=False)
                kinds = set(__import__("json").loads(open_ev["kinds_seen"]))
                kinds.add(obs.kind)
                objs = set(__import__("json").loads(open_ev["object_refs"]))
                if obs.object_ref:
                    objs.add(obs.object_ref)
                self.store.conn.execute(
                    "UPDATE events SET kinds_seen=?, object_refs=?,"
                    " updated_at=? WHERE event_id=?",
                    (__import__("json").dumps(sorted(kinds),
                                             ensure_ascii=False),
                     __import__("json").dumps(sorted(objs),
                                             ensure_ascii=False),
                     time.time(), open_ev["event_id"]))
                return ProjectorDecision(
                    "attached", open_ev["event_id"],
                    "补充观察附加到当前开放事件，事件边界不变",
                    obs.observation_id)
            # 无开放事件，或观察明显早于开放事件窗口缓冲：按迟到规则找
            # 已闭合事件归档——不重开、不改边界、不新建事件。
            archive_target = self._archive_target(obs)
            if archive_target is not None:
                self.store.attach_observation(
                    archive_target, obs.observation_id, "late_archive",
                    commit=False)
                return ProjectorDecision(
                    "archived_late", archive_target,
                    "对象观察迟到，归档进已闭合事件；事件行未改写",
                    obs.observation_id)
            if open_ev is None:
                return ProjectorDecision(
                    "unassociated", None,
                    "无开放事件且无可归档的已闭合窗口，观察仅保留原始"
                    "记录，不创建对象事件",
                    obs.observation_id)
            return ProjectorDecision(
                "unassociated", None,
                "对象观察早于开放事件窗口缓冲且无已闭合窗口可归档，"
                "保持未归属",
                obs.observation_id)

    def tick(self, now, camera_id=None):
        """静默闭合：now 距最后观察超过 quiesce_s 的事件以 quiesce_timeout
        闭合于最后观察时刻。

        camera_id 给定时只看该相机：文件分析的"现在"是媒体时间，不能拿去
        判断实时相机（反之亦然）。
        """
        decisions = []
        for row in self.store.list_open_events():
            if camera_id is not None and row["camera_id"] != camera_id:
                continue
            if now - row["t_last"] > self.quiesce_s:
                self.store.close_event(row["event_id"], row["t_last"],
                                       "quiesce_timeout")
                decisions.append(ProjectorDecision(
                    "closed", row["event_id"],
                    "静默 %.1fs 超过闭合窗 %.1fs" % (
                        now - row["t_last"], self.quiesce_s)))
        return decisions

    def end_run(self, camera_id, run_id=None, *, reason="run_end"):
        """结束某相机的运行：闭合其开放事件（不管属于哪个 run——装配根
        只在相机线程收尾时调用一次）。无开放事件则无动作。"""
        open_ev = self.store.get_open_event(camera_id)
        if open_ev is None:
            return []
        if run_id is not None and open_ev["run_id"] != run_id:
            return []  # 指定 run 与开放事件不符：不误闭合他者
        self.store.close_event(open_ev["event_id"], open_ev["t_last"],
                               reason)
        return [ProjectorDecision(
            "closed", open_ev["event_id"],
            "运行结束，事件闭合于最后观察时刻")]

    def shutdown(self, *, reason="shutdown", camera_ids=None):
        """正常停机：闭合开放事件，只记正常原因（§7）。

        camera_ids 给定时只闭合这些相机的事件：同一个库可能有另一进程
        （实时值守或文件分析）正在写，它们的事件不归本进程收尾。
        """
        if reason not in ("shutdown", "manual_close"):
            raise ValueError("shutdown 只接受正常原因，异常遗留走"
                             " store.close_all_open('crash_recovery')")
        wanted = set(camera_ids) if camera_ids is not None else None
        decisions = []
        for row in self.store.list_open_events():
            if wanted is not None and row["camera_id"] not in wanted:
                continue
            self.store.close_event(row["event_id"], row["t_last"], reason)
            decisions.append(ProjectorDecision(
                "closed", row["event_id"],
                "正常停机闭合，终止时刻=最后观察时刻"))
        return decisions

    # ---- 内部 ----

    def _open_for(self, obs):
        event_id = event_identity(obs.camera_id, obs.run_id,
                                  obs.observation_id)
        self.store.open_event(event_id, obs.camera_id, obs.run_id,
                              obs.observation_id, obs.observed_at,
                              commit=False)
        self.store.attach_observation(event_id, obs.observation_id,
                                      "member", commit=False)
        self._advance(event_id, obs)
        return ProjectorDecision(
            "opened", event_id,
            "开放事件由原始观察建立（无规则/无对象前提）",
            obs.observation_id)

    def _advance(self, event_id, obs):
        self.store.advance_event(
            event_id, t_last=obs.observed_at, t_start=obs.observed_at,
            kind=obs.kind, object_ref=obs.object_ref, commit=False)
        # 开场观察先行 attach(member)，推进即可；此兜底 attach 保证
        # 崩溃重放路径（观察已记录未归属）下归属不丢。
        self.store.attach_observation(event_id, obs.observation_id,
                                      "member", commit=False)
