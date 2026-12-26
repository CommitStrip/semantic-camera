"""帧-事实绑定与关键帧选择（第 50 轮 L1 选材基线）。

解决的问题：

1. **帧与事实的对应关系**。此前 L1Handoff 里 frames 是元组、boxes_px/labels
   是扁平列表，没有"这个框属于哪一帧"的绑定。下游只能把事件里累积的框
   一律配给最新画面——对象移动后旧框会套到新画面上。
   本模块用 FrameFact 显式绑定"哪一帧 + 该帧的观察 + 采样时间"。

2. **首尾截断丢掉转折**。此前 UnderstandingWorker._merge_frames 只保留
   首帧与尾部若干帧，事件中段的转折（进入/离开、停止/恢复）全部丢失。
   本模块按"信号变化"选关键帧，不新增权重、不做视觉特征。

范围说明（本轮不做）：
  - 不引入 DINOv2/CLIP 等视觉特征；
  - 不改变 L2 关系能力与启用策略；
  - 不使用未来帧（选帧只读取当时已到达的材料）。
"""

from __future__ import annotations

import math


#: 选帧原因码（固定词表，便于审计与测试断言）。
KEEP_ONSET = "onset"            # 事件锚点（第一次观察）
KEEP_ENTRY = "entry"            # 有新对象进入
KEEP_EXIT = "exit"              # 有对象离开
KEEP_STOP = "stop"              # 由动到静
KEEP_RESUME = "resume"          # 由静到动
KEEP_SHIFT = "shift"            # 局部明显变化（运动占比显著跳变）
KEEP_SLOW = "slow"              # 累计慢变化达阈值
KEEP_LATEST = "latest"          # 最新状态
KEEP_END = "end"                # 事件结束帧

#: 变化判定的阈值。保守取值，宁可少留也不把噪声当转折。
#: 同一采样时刻的观察视为同一帧；采样抖动容差（秒）。
FRAME_TIME_TOL_S = 0.02


def frame_key_v2(camera_id, capture_batch, frame_seq):
    """整帧身份 v2：**相机 + 采集批次 + 批次内递增源序号**（第 69 轮）。

    设计文档 §90 明确：源帧身份由「相机、采集批次、批次内递增源序号」组成，
    **采样时间不承担唯一性**，以避免校时倒退或同一时间戳碰撞。

    现盘（frame_key）用的是「相机 + 运行批次 + 采样时间（毫秒精确）」，
    时间承担了唯一性——这正是设计要避免的。本函数是新增口径，
    与旧函数并存：旧函数保留给尚未迁移的调用方，不静默改语义。

    三个维度缺任一即返回 None —— 身份不全就不猜。
    """
    if not camera_id or not capture_batch:
        return None
    if frame_seq is None:
        return None
    try:
        seq = int(frame_seq)
    except (TypeError, ValueError):
        return None
    if seq < 0:
        return None
    return (str(camera_id), str(capture_batch), seq)


def frame_key_label_v2(key):
    """v2 身份的稳定字符串形式：frame:{camera}:{batch}:{seq}。

    与 v1 的 frame:{camera}:{run}:{time:.3f} 刻意不同形，便于事后一眼分辨
    某条记录用的是哪套口径（迁移期间两者会并存）。
    """
    if not key or len(key) != 3:
        return None
    return "frame:%s:%s:%d" % (str(key[0]), str(key[1]), int(key[2]))


def parse_frame_key_v2(label):
    """把 frame:{camera}:{batch}:{seq} 解析回 v2 身份；不匹配返回 None。

    只接受**纯数字**尾段：v1 的尾段是带小数点的时刻，会被如实拒绝，
    不会被误解析成序号。
    """
    if not isinstance(label, str):
        return None
    parts = label.split(":")
    if len(parts) != 4 or parts[0] != "frame":
        return None
    tail = parts[3]
    if not tail.isdigit():
        return None
    return (parts[1], parts[2], int(tail))


def match_source_frame_v2(observations, *, camera_id=None, capture_batch=None,
                          frame_seq=None):
    """按 v2 身份匹配源帧：**三元组严格相等**，不看时间。

    与 v1 的关键差异：v1 对"同一毫秒"做等值匹配——时间仍是唯一性来源。
    v2 用 (camera, batch, seq)，校时倒退或时间戳碰撞都不影响。

    无法唯一对应时同样如实返回 unmatched / unknown，绝不猜。
    """
    result = {"status": UNKNOWN, "observations": [], "delta_ms": None,
              "rule": "exact_frame_seq", "n_seen": 0, "target_key": None}
    if camera_id is None or capture_batch is None or frame_seq is None:
        return result
    target = frame_key_v2(camera_id, capture_batch, frame_seq)
    if target is None:
        return result
    result["target_key"] = list(target)
    scoped = []
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        obs_camera = observation.get("camera_id")
        obs_batch = observation.get("capture_batch")
        if obs_camera is not None and str(obs_camera) != str(camera_id):
            continue
        if obs_batch is not None and str(obs_batch) != str(capture_batch):
            continue
        scoped.append(observation)
    result["n_seen"] = len(scoped)
    if not scoped:
        result["status"] = NO_OBSERVATIONS
        return result
    matched = []
    # 第 70 轮修正：必须区分「观察没有 v2 身份」与「有身份但不是这一帧」。
    # 前者不能返回 unmatched（那等于把"没有序号"说成"不是同帧"），
    # 必须保持 unknown，让调用方显式回退到 v1 并把 rule 标成 fallback。
    with_seq = 0
    for observation in scoped:
        try:
            observed_seq = int(observation.get("frame_seq"))
        except (TypeError, ValueError):
            continue
        with_seq += 1
        if observed_seq == int(frame_seq):
            matched.append(observation)
    result["n_with_seq"] = with_seq
    if matched:
        result["status"] = MATCHED
        result["observations"] = matched
    elif with_seq == 0:
        result["status"] = UNKNOWN
    else:
        result["status"] = UNMATCHED
    return result


def frame_key(camera_id, run_id, observed_at):
    """整帧身份：相机 + 运行批次 + 采样时刻。

    为什么不用 observation.frame_id：生产里它是
    "{camera}:obj:{track_id}:{now_ms}"，同一帧的每个目标各不相同。
    拿它当整张图片的身份，一次只能命中一个目标，其余目标会被丢掉。

    三个维度缺任一即返回 None —— 身份不全就不猜。
    """
    if not camera_id or not run_id:
        return None
    if observed_at is None:
        return None
    try:
        stamp = round(float(observed_at), 3)
    except (TypeError, ValueError):
        return None
    return (str(camera_id), str(run_id), stamp)


def group_observations_by_frame(observations, *, tol_s=FRAME_TIME_TOL_S):
    """把观察按**整帧**归组：同一相机/运行/采样时刻的多目标合成一帧。

    返回 [(frame_key, [observation, ...]), ...]，按采样时刻升序。

    只在同一 camera_id + run_id 内归组——跨相机、跨运行批次绝不合并，
    否则材料会串用。
    """
    buckets = {}
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        camera = observation.get("camera_id")
        run = observation.get("run_id")
        stamp = observation.get("observed_at")
        if not camera or not run or stamp is None:
            continue
        try:
            value = float(stamp)
        except (TypeError, ValueError):
            continue
        # 按容差归到已有桶，避免浮点抖动把同一帧拆成两帧
        key = None
        for existing in buckets:
            if (existing[0] == str(camera) and existing[1] == str(run)
                    and abs(existing[2] - value) <= tol_s):
                key = existing
                break
        if key is None:
            key = (str(camera), str(run), round(value, 3))
            buckets[key] = []
        buckets[key].append(observation)
    return sorted(buckets.items(), key=lambda item: item[0][2])


def observations_to_frame_facts(observations, frame_bgr=None, *,
                                event_id=None, tol_s=FRAME_TIME_TOL_S):
    """观察 → 逐帧材料记录列表（每帧一份，框来自该帧自己的观察）。

    这是生产用的转换入口：同一帧的多个目标共同关联到同一份 FrameFact，
    不会"只留下数据库最新的一条观察"。

    没有 frames 时只产出元数据（frame 为 None），供账目审计；
    有帧时才可能配对图片。配对不上就保持 frame=None，**不借用其他帧的图**。
    """
    result = []
    for index, (key, group) in enumerate(
            group_observations_by_frame(observations, tol_s=tol_s)):
        camera_id, run_id, stamp = key
        boxes = []
        labels = []
        confidences = []
        facts = []
        obs_ids = []
        for observation in group:
            raw = observation.get("payload")
            if isinstance(raw, str):
                try:
                    import json as _json
                    raw = _json.loads(raw)
                except ValueError:
                    raw = None
            if not isinstance(raw, dict):
                continue
            box = raw.get("bbox")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                boxes.append(tuple(float(v) for v in box))
                labels.append(str(raw.get("cls") or "object"))
                try:
                    confidences.append(float(raw.get("conf") or 0.0))
                except (TypeError, ValueError):
                    confidences.append(0.0)
                cls = str(raw.get("cls") or "object")
                if cls not in facts:
                    facts.append(cls)
            oid = observation.get("observation_id")
            if oid:
                obs_ids.append(str(oid))
        result.append(FrameFact(
            frame_bgr,
            frame_id="frame:%s:%s:%.3f" % (camera_id, run_id, stamp),
            observed_at=stamp,
            boxes_px=boxes, labels=labels, confidences=confidences,
            facts=tuple(facts), camera_id=camera_id, run_id=run_id,
            event_id=event_id, observation_ids=tuple(obs_ids)))
    return result


_MOTION_EPS = 1e-6
_SHIFT_RATIO = 0.5              # 运动占比相对变化 >=50% 视为局部明显变化
_SLOW_ACCUM = 0.20              # 累计慢变化达 0.20 视为一次有效变化


def _total_instances(facts):
    """把 ("person×2", "car×1") 这类事实折算成实例总数。

    解析不出数量时按 1 算（有这一类至少说明有一个）。
    """
    total = 0
    for fact in facts or ():
        text_ = str(fact)
        count = 1
        if "×" in text_:
            tail = text_.rsplit("×", 1)[-1].strip()
            try:
                count = max(1, int(tail))
            except (TypeError, ValueError):
                count = 1
        total += count
    return total


class FrameFact:
    """一帧画面的**逐帧材料记录**。

    第 51 轮：这是贯穿全链的唯一记录 —— 从生产提交、排队、合并、选材、
    handoff 到最终 provider 请求，用的都是同一个 FrameFact 对象，
    不重新编号、不再次截首尾、不另造一份事实。

    **帧身份口径（关键）**：
      生产里的 observation.frame_id 是
      "{camera}:obj:{track_id}:{now_ms}" —— 它是**目标观察 ID**，
      同一帧多个目标各不相同，因此**不能**当整张图片的身份。
      整帧身份由 camera_id + run_id + observed_at 三者确定，
      同一采样时刻的多个目标观察共享同一帧。

    严禁把不同帧的框混用：boxes_px / labels / confidences 必须来自同一帧
    的观察。缺失时如实为空/None，不借用其他帧或未来观察补齐。

    字段：
      frame       —— BGR 帧（numpy 数组）
      frame_id    —— 该帧的稳定标识（观察里的 frame_id，或时间派生）
      observed_at —— 源采样时间（秒）
      boxes_px    —— 该帧的检测框（像素 x1,y1,x2,y2）
      labels      —— 与 boxes_px 等长的类别名
      confidences —— 与 boxes_px 等长的置信度
      facts       —— 该帧的对象事实（如 "person×2"）
      motion      —— 该帧的运动占比（0..1），没有则为 None
      reason      —— 被保留的原因码（见 KEEP_*）
      seq         —— 到达序号（用于稳定排序与审计）
    """

    __slots__ = ("frame", "frame_id", "observed_at", "boxes_px", "labels",
                 "confidences", "facts", "motion", "reason", "seq",
                 "camera_id", "run_id", "event_id", "observation_ids",
                 "box_source", "box_source_pre",
                 "alt_reason", "match_status", "timestamp_kind",
                 "match_delta_ms", "match_rule", "match_n_seen", "quality",
                 "capture_batch", "frame_seq", "frame_seq_source",
                 "source_id_kind", "close_at_stream_end",
                 "close_source", "boxed_frame_objects", "boxed_source",
                 # 第 73 轮（条线 D）：前向沿用的判据来源，必须落库可见
                 "carry_basis", "carry_match_rule", "carry_from_frame_seq")

    def __init__(self, frame, *, frame_id=None, observed_at=None,
                 boxes_px=(), labels=(), confidences=(), facts=(),
                 motion=None, reason=None, seq=0,
                 camera_id=None, run_id=None, event_id=None,
                 observation_ids=()):
        self.frame = frame
        self.frame_id = frame_id
        self.observed_at = observed_at
        self.boxes_px = tuple(boxes_px or ())
        self.labels = tuple(labels or ())
        self.confidences = tuple(confidences or ())
        self.facts = tuple(facts or ())
        self.motion = motion
        self.reason = reason
        self.seq = int(seq or 0)
        # 逐帧身份的其余维度（缺失即 None，不猜）
        self.camera_id = camera_id
        self.run_id = run_id
        self.event_id = event_id
        # 该帧参与的观察 ID（同一帧多个目标 -> 多个 ID）
        self.observation_ids = tuple(observation_ids or ())
        self.box_source = None
        # 第 79 轮：被 handoff 覆盖前的框来源（用于区分 boxed_tail_pixels 路径）
        self.box_source_pre = None
        # 次要原因（例如"既是转折又是结束帧"）
        self.alt_reason = None
        # 第 53 轮：匹配状态要能一路带到请求清单与落库记录。
        # unknown / unmatched / no_objects / confirmed（见 MATCH_* 词表）
        self.match_status = None
        # 采样时间的种类（host_receive / media_relative ...），缺失即 None
        self.timestamp_kind = None
        # 第 54 轮：统一匹配的审计元信息（最近距离毫秒 / 规则 / 参与条数）
        self.match_delta_ms = None
        self.match_rule = None
        self.match_n_seen = None
        # 第 71 轮：v2 序号与其来源（capture_explicit / ledger_lookup / none）
        self.capture_batch = None
        self.frame_seq = None
        self.frame_seq_source = None
        # 第 72 轮：源帧标识的种类（frame_seq_v2 / legacy_time_v1 / None）
        self.source_id_kind = None
        # 第 73 轮：前向沿用（carry_forward_stale）的**判据来源**：
        #   carry_basis        = "frame_seq" / "sample_time_only" / None
        #   carry_match_rule   = 内层统一匹配的规则（exact_frame_seq 等）
        #   carry_from_frame_seq = 被沿用的那次采集的序号（按序号挑时有值）
        self.carry_basis = None
        self.carry_match_rule = None
        self.carry_from_frame_seq = None
        # 第 73 轮：这一帧是不是"流读完时提交的结束帧"（末帧时刻 == t_last）。
        # 读库要能分清它与"闭合之后又出现的新帧"。
        self.close_at_stream_end = None
        # 第 74 轮：关闭源帧的来由与该帧当时检到的对象框数
        self.close_source = None
        self.boxed_frame_objects = None
        # 第 75 轮：这张有框帧是被哪条路径带进来的（incremental / None）
        self.boxed_source = None
        # 自检：框/标签/置信度必须等长，否则本身就是错配的证据。
        if self.boxes_px and len(self.boxes_px) != len(self.labels):
            raise ValueError(
                "boxes_px 与 labels 长度不一致（%d vs %d）：不能把不同帧的"
                "框与标签混用" % (len(self.boxes_px), len(self.labels)))
        if (self.confidences and self.boxes_px
                and len(self.confidences) != len(self.boxes_px)):
            raise ValueError("confidences 与 boxes_px 长度不一致")

    def with_reason(self, reason):
        """同一帧换一个保留原因（用于更新 latest/end 等标记）。

        第 54 轮修复：克隆必须**保留全部来源字段**。此前只带 frame/reason 等
        少数字段，重选一次就把 camera_id/run_id/event_id/observation_ids/
        match_status/timestamp_kind/box_source 全部丢掉：
          - 请求清单里身份变 None、状态退回 unknown/no_objects；
          - 落库映射与 provider 实收对不上。
        """
        clone = FrameFact(self.frame, frame_id=self.frame_id,
                          observed_at=self.observed_at,
                          boxes_px=self.boxes_px, labels=self.labels,
                          confidences=self.confidences, facts=self.facts,
                          motion=self.motion, reason=reason, seq=self.seq,
                          camera_id=self.camera_id, run_id=self.run_id,
                          event_id=self.event_id,
                          observation_ids=self.observation_ids)
        clone.box_source = self.box_source
        clone.alt_reason = self.alt_reason
        clone.match_status = self.match_status
        clone.timestamp_kind = self.timestamp_kind
        clone.match_delta_ms = self.match_delta_ms
        clone.match_rule = self.match_rule
        clone.match_n_seen = self.match_n_seen
        # 第 73 轮：前向沿用的判据来源同样不能在重选时丢
        clone.carry_basis = self.carry_basis
        clone.carry_match_rule = self.carry_match_rule
        clone.carry_from_frame_seq = self.carry_from_frame_seq
        return clone

    def identity(self):
        """帧身份：优先 frame_id，其次采样时间，最后到达序号。"""
        if self.frame_id:
            return ("id", str(self.frame_id))
        if self.observed_at is not None:
            return ("t", round(float(self.observed_at), 6))
        return ("seq", self.seq)

    def as_record(self):
        """可序列化的审计记录（不含像素，避免日志膨胀）。"""
        shape = getattr(self.frame, "shape", None)
        return {"frame_id": self.frame_id,
                "observed_at": self.observed_at,
                "seq": self.seq,
                "reason": self.reason,
                "n_boxes": len(self.boxes_px),
                "labels": list(self.labels),
                "facts": list(self.facts),
                "motion": self.motion,
                "shape": list(shape) if shape is not None else None}


class KeyframeSelector:
    """事件内关键帧选择器：保留锚点、转折与最新状态，淘汰重复材料。

    设计要点：
      - **只读已到达的材料**：select() 只看传入的帧序列，不预读未来；
      - **转折优先**：进入/离开/停止/恢复/明显变化 各保留一帧；
      - **预算内淘汰重复**：池满时先淘汰"无新信号"的重复帧，
        而不是无差别丢中段；
      - **关键材料超预算**：按重要性保留，并在 dropped 里**如实记录**
        被覆盖的帧与原因（不静默声称完整）。
    """

    def __init__(self, *, budget=6):
        self.budget = max(1, int(budget))
        self._anchor = None          # 事件锚点（第一帧）
        self._last = None            # 最近一帧
        self._last_facts = frozenset()
        self._last_motion = None
        self._last_moving = None
        self._slow_accum = 0.0
        self._kept = {}              # identity -> FrameFact（已保留）
        self._dropped = []           # 被淘汰的记录（如实报告）
        self._seq = 0
        # 第 51 轮：预算被关键帧占满时是否发生了"覆盖"（不是静默丢弃）。
        self._overwritten = False
        self._ended = False

    # ---- 信号提取 -------------------------------------------------------

    @staticmethod
    def _fact_set(facts):
        return frozenset(str(f) for f in (facts or ()))

    @staticmethod
    def _is_moving(motion):
        return (motion is not None and float(motion) > _MOTION_EPS)

    def _transition_reason(self, incoming):
        """判断这一帧相对上一帧是不是转折；返回原因码或 None。"""
        facts = self._fact_set(incoming.facts)
        motion = incoming.motion
        moving = self._is_moving(motion)
        # 1) 对象变化：按**实例总数**判进入/离开。
        # 注意不能只看集合差：{"person×2"} -> {"person×1"} 两边互不为子集，
        # 只看 entered 会把它误判成"进入"。
        if self._last is not None and facts != self._last_facts:
            before_n = _total_instances(self._last_facts)
            after_n = _total_instances(facts)
            if after_n > before_n:
                return KEEP_ENTRY
            if after_n < before_n:
                return KEEP_EXIT
            # 总数不变但成员变了（如 person×1 -> car×1）：按类别变化处理，
            # 归到"局部明显变化"，不谎称有进出。
            return KEEP_SHIFT
        # 2) 动/静切换：停止 / 恢复
        if self._last_moving is not None and moving != self._last_moving:
            return KEEP_RESUME if moving else KEEP_STOP
        # 3) 局部明显变化：运动占比相对跳变
        if (motion is not None and self._last_motion is not None
                and float(self._last_motion) > _MOTION_EPS):
            delta = abs(float(motion) - float(self._last_motion)) / float(
                self._last_motion)
            if delta >= _SHIFT_RATIO:
                return KEEP_SHIFT
        # 4) 累计慢变化：每帧小幅变化累加到达阈值
        if motion is not None:
            self._slow_accum += abs(float(motion) - float(
                self._last_motion or 0.0))
            if self._slow_accum >= _SLOW_ACCUM:
                self._slow_accum = 0.0
                return KEEP_SLOW
        return None

    # ---- 主流程 ---------------------------------------------------------

    def offer(self, ff, *, is_end=False):
        """送入一帧（按到达顺序）。返回该帧的处置：'kept' / 'replaced'。

        is_end：事件结束帧（闭合后补投），按 KEEP_END 保留。
        """
        self._seq += 1
        ff.seq = self._seq
        if self._anchor is None:
            ff.reason = KEEP_ONSET
            self._remember(ff, keep=True)
            self._anchor = ff
            self._update_last(ff)
            return "kept"

        # 第 51 轮修正：结束帧若本身也是转折（如最后一帧发生了进入/离开），
        # 必须同时保留转折语义与结束语义——否则"非人物变化在最后一帧"
        # 会被判成纯 end，转折信息丢失。
        transition = self._transition_reason(ff)
        if is_end and transition is not None:
            ff.reason = transition
            ff.alt_reason = KEEP_END
            action = self._remember(ff, keep=True)
            self._update_last(ff)
            self._ended = True
            return action
        reason = KEEP_END if is_end else transition
        if is_end:
            self._ended = True
        if reason is None:
            # 不是转折：只更新 latest（占用一个槽位），旧 latest 让位
            ff.reason = KEEP_LATEST
            action = self._remember(ff, keep=True, latest_slot=True)
            self._update_last(ff)
            return action

        ff.reason = reason
        action = self._remember(ff, keep=True)
        self._update_last(ff)
        return action

    def _update_last(self, ff):
        self._last = ff
        self._last_facts = self._fact_set(ff.facts)
        self._last_motion = ff.motion
        self._last_moving = self._is_moving(ff.motion)

    def _remember(self, ff, *, keep=True, latest_slot=False):
        ident = ff.identity()
        if ident in self._kept:
            self._kept[ident] = ff
            return "replaced"
        if len(self._kept) >= self.budget:
            if not self._evict_one(latest_slot=latest_slot):
                # 第 51 轮修复：保护帧占满预算时，**必须给最新/结束状态让位**。
                # 旧行为是直接丢弃新帧，结果是"能看出怎么开始，看不出结局"，
                # 而且静默——账目里只留一条 budget_exhausted。
                #
                # 但覆盖权只给**关键帧**（entry/exit/stop/resume/end）：
                # 次要帧（shift/latest/slow）没有资格顶掉关键转折。
                # 实测反例：t8 只是运动跳变，却把真正的"进入"t1 覆盖掉了。
                if not self._is_critical(ff.reason):
                    self._dropped.append({"frame": ff.as_record(),
                                          "reason": "budget_exhausted",
                                          "kept_reasons": [
                                              f.reason
                                              for f in self._kept.values()]})
                    return "dropped"
                victim = self._evict_least_critical()
                if victim is None:
                    self._dropped.append({"frame": ff.as_record(),
                                          "reason": "budget_exhausted",
                                          "kept_reasons": [
                                              f.reason
                                              for f in self._kept.values()]})
                    return "dropped"
                self._dropped.append({"frame": victim.as_record(),
                                      "reason": "overwritten_by_newer",
                                      "replaced_by": ff.as_record()})
                self._overwritten = True
        self._kept[ident] = ff
        return "kept"

    #: 可被淘汰的"非关键"原因（转折类不可淘汰）。
    _EVICTABLE = (KEEP_LATEST, KEEP_SLOW, KEEP_SHIFT)

    #: 关键帧类型（不可被普通淘汰，但预算绝对不足时可被"覆盖"并记录）。
    _CRITICAL = (KEEP_ONSET, KEEP_ENTRY, KEEP_EXIT, KEEP_STOP,
                 KEEP_RESUME, KEEP_END)

    def _is_critical(self, reason):
        """该保留原因是否属于不可被次要帧顶掉的关键帧。"""
        return reason in (KEEP_ONSET, KEEP_ENTRY, KEEP_EXIT, KEEP_STOP,
                          KEEP_RESUME, KEEP_END)

    def _evict_least_critical(self):
        """预算被关键帧占满时，挑一个最不关键的让位给最新状态。

        优先级（越靠前越先让位）：
          1. 最早的 entry/exit 等中间转折（保留最新那个更重要）；
          2. 最旧的 shift/slow；
          3. onset（事件起点仍比"没有结局"更有价值，最后才动）。

        返回被淘汰的 FrameFact；没有任何可让位项时返回 None。
        """
        candidates = [(ident, f) for ident, f in self._kept.items()
                      if f.reason != KEEP_END]
        if not candidates:
            return None

        def rank(item):
            reason = item[1].reason
            if reason in (KEEP_ENTRY, KEEP_EXIT, KEEP_STOP, KEEP_RESUME):
                tier = 0
            elif reason in (KEEP_SHIFT, KEEP_SLOW):
                tier = 1
            elif reason == KEEP_LATEST:
                tier = 2
            else:  # onset
                tier = 3
            return (tier, item[1].seq)

        candidates.sort(key=rank)
        pick = candidates[0]
        del self._kept[pick[0]]
        return pick[1]
    def _evict_one(self, *, latest_slot=False):
        """淘汰一帧：先淘汰重复/latest，再淘汰最旧的次要变化。

        关键约束（第 50 轮回放暴露）：**必须给最新状态留位置**。
        此前预算 4 装不下 4 个转折时，最新的"离开"被 budget_exhausted
        挤掉，最终送达的帧停在进入——反而比改前更不了解结局。
        现在：latest 与 shift 可淘汰，entry/exit/stop/resume/onset/end
        保留；并且淘汰时优先动更早的次要帧。
        """
        candidates = [(ident, f) for ident, f in self._kept.items()
                      if f.reason in self._EVICTABLE]
        if not candidates:
            return False
        # 淘汰顺序：latest（最可替代）> shift（次要变化）> slow（累计）
        order = {KEEP_LATEST: 0, KEEP_SHIFT: 1, KEEP_SLOW: 2}
        candidates.sort(key=lambda item: (order.get(item[1].reason, 9),
                                          item[1].seq))
        pick = candidates[0]
        self._dropped.append({"frame": pick[1].as_record(),
                              "reason": "evicted_duplicate"})
        del self._kept[pick[0]]
        return True

    # ---- 输出 -----------------------------------------------------------

    def selected(self):
        """按到达顺序返回已保留的帧（含 reason）。"""
        return sorted(self._kept.values(), key=lambda f: f.seq)

    def report(self):
        """选材账目：候选/保留/替换/预算丢弃原因。"""
        by_reason = {}
        for ff in self._kept.values():
            by_reason[ff.reason] = by_reason.get(ff.reason, 0) + 1
        dropped = list(self._dropped)
        overwritten = [d for d in dropped
                       if d.get("reason") == "overwritten_by_newer"]
        return {"budget": self.budget,
                "n_seen": self._seq,
                "n_kept": len(self._kept),
                "kept_by_reason": by_reason,
                "kept": [ff.as_record() for ff in self.selected()],
                "dropped": dropped,
                # 覆盖状态：关键帧被更新的关键帧替换过（不是"完整保留"）。
                "overwritten": bool(self._overwritten),
                "overwritten_count": len(overwritten),
                "complete": not dropped}

def frames_to_facts(frames, *, camera_id=None, run_id=None, event_id=None,
                    observed_at=None, facts=(), motions=None,
                    boxes_px=(), labels=(), confidences=(), start_seq=0,
                    source_frames=None):
    """把提交的帧整理成逐帧记录。

    第 52 轮：**身份优先来自生产源头**。source_frames 是调用方给出的真实
    源帧描述（每项含 source_id / observed_at / camera_id / run_id / boxes
    / labels / facts / motion），生产入口从帧环拿到真实采样时刻，不需要
    在这里补造。

    兼容旧调用（没有 source_frames）时的纪律：
      - 不再生成 "task:{event}:{index}" 这类会跨提交碰撞的伪身份，改为
        **显式标记无源身份**（frame_id=None），由下游如实当作未知；
      - 多帧时不把任务级 facts 套给每一帧（那是被明令禁止的做法）。

    图片散列只用于核对，不复用为身份。
    """
    frames = [f for f in (frames or ()) if f is not None]
    if not frames:
        return []
    motion_list = list(motions or ())
    sources = list(source_frames or ())
    multi = len(frames) > 1
    result = []
    for index, frame in enumerate(frames):
        motion = motion_list[index] if index < len(motion_list) else None
        source = sources[index] if index < len(sources) else None
        if source is not None:
            # 有真实源头：逐项采用，缺失即 None，不猜
            result.append(FrameFact(
                frame,
                frame_id=source.get("source_id"),
                observed_at=source.get("observed_at"),
                boxes_px=tuple(source.get("boxes") or ()),
                labels=tuple(source.get("labels") or ()),
                confidences=tuple(source.get("confidences") or ()),
                facts=tuple(source.get("facts") or ()),
                motion=source.get("motion", motion),
                camera_id=source.get("camera_id") or camera_id,
                run_id=source.get("run_id") or run_id,
                event_id=event_id,
                observation_ids=tuple(source.get("observation_ids") or ()),
                seq=start_seq + index))
            _last = result[-1]
            _last.match_status = source.get("match_status")
            # 第 71 轮：**事实匹配**的规则/距离/参与条数也必须随记录走。
            # 此前只搬 match_status，match_rule 只在 handoff 取框命中时才被
            # 写回，于是「这一帧用 v2 判定了、只是没有对象」在库里显示
            # rule=None——读的人无法据此证明生产匹配真的走了 v2。
            _last.match_rule = source.get("match_rule")
            _last.match_delta_ms = source.get("match_delta_ms")
            _last.match_n_seen = source.get("match_n_seen")
            _last.timestamp_kind = source.get("timestamp_kind")
            # 第 64 轮：质量元数据随记录走，后续进描述（亮度/红外/低照度）。
            _quality = source.get("quality")
            _last.quality = dict(_quality) if isinstance(_quality, dict) else None
            # 第 69 轮（条线 D）：v2 身份（相机 + 采集批次 + 批次内序号）随记录走。
            _last.capture_batch = source.get("capture_batch")
            _last.frame_seq = source.get("frame_seq")
            # 第 71 轮：序号来源随记录走，读库时能判断这条 v2 身份有多硬。
            _last.frame_seq_source = source.get("frame_seq_source")
            _last.source_id_kind = source.get("source_id_kind")
            _last.close_at_stream_end = source.get("close_at_stream_end")
            _last.close_source = source.get("close_source")
            _last.boxed_frame_objects = source.get("boxed_frame_objects")
            _last.boxed_source = source.get("boxed_source")
            # 第 78 轮：框的来源（observation / source_frame / boxed_tail_pixels）
            # 必须随记录走，否则读库只能看到「有 6 个框」却不知道框从哪来。
            _last.box_source = source.get("box_source")
            _last.box_source_pre = source.get("box_source_pre")
            # 第 73 轮（条线 D）：前向沿用的判据来源也随记录走。
            # p72 只把它放进内存里的 match 字典，payload 里查不到
            # carry_basis —— 等于"加了字段但没落库"，本轮补上搬运。
            _last.carry_basis = source.get("carry_basis")
            _last.carry_match_rule = source.get("carry_match_rule")
            _last.carry_from_frame_seq = source.get("carry_from_frame_seq")
            continue
        if multi:
            frame_facts = ()
            boxes = labels_ = confidences_ = ()
        else:
            frame_facts = tuple(facts or ())
            boxes = tuple(boxes_px or ())
            labels_ = tuple(labels or ())
            confidences_ = tuple(confidences or ())
        result.append(FrameFact(
            frame,
            # 明确"无源身份"：不再用 task:event:index 冒充，避免跨提交碰撞
            frame_id=None,
            observed_at=observed_at,
            boxes_px=boxes, labels=labels_, confidences=confidences_,
            facts=frame_facts, motion=motion,
            camera_id=camera_id, run_id=run_id, event_id=event_id,
            seq=start_seq + index))
    return result


def select_facts(frame_facts, *, budget=3, stage="onset"):
    """对逐帧记录做转折选材，返回 (保留的记录列表, 完整账目)。

    与 p50 的 KeyframeSelector 同源，但**保留记录本体**：
    不返回裸图片，因此身份、事实、保留原因一路不丢。
    """
    selector = KeyframeSelector(budget=budget)
    for item in frame_facts or ():
        selector.offer(item,
                       is_end=(stage == "close"
                               and item is frame_facts[-1]))
    return selector.selected(), selector.report()

class SelectionLedger:
    """跨多次选材的**累计**账目（第 52 轮）。

    为什么需要：KeyframeSelector.report() 只描述"这一次选材"。真实事件会
    经历 onset 提交 → 若干次忙碌合并 → close 提交 → handoff 再裁剪，
    每次都新建选择器。若只保留最后一次的 report，前面的丢弃会被抹成
    dropped=[]、complete=True —— 那是把"损失过"说成"从未损失"。

    这个账目随事件/任务一起走（item["selection_ledger"]），
    每轮选材把候选、保留、覆盖、预算丢弃**累加**进去，永不清零。
    """

    __slots__ = ("rounds", "candidates", "kept", "dropped", "overwritten",
                 "final", "damage", "gaps",
                 "folded_rounds", "folded_dropped",
                 "evicted_materials", "budget_gaps", "detection_drops",
                 "gated_skips")

    def __init__(self):
        self.rounds = []          # 每轮：{stage, n_seen, n_kept, ...}
        self.candidates = 0
        self.kept = 0
        self.dropped = []         # 累计：{reason, frame, round}
        self.overwritten = 0
        self.final = []           # 最终提交的身份与原因
        # 第 58 轮：账目**自身可信度**的非正常标记。
        # 落库连续失败到上限时会置位；一旦置位，即便后续理解成功，
        # 也**不能**写成干净的 complete=True（那会看起来像从未丢过）。
        # 形如 {"kind": "ledger_persist_dropped", "at": <ts>, "detail": ...}
        self.damage = None
        # 第 60 轮（线 C）：**覆盖缺口**。与候选淘汰不同：
        #   dropped = 选材过程中被预算/重复淘汰的候选（正常记账）；
        #   gaps    = 证据**没有被处理**的情形：预算不足未能理解、
        #             材料被有界保留回收、停机时仍有待处理材料。
        # 两者都让 complete=False，但语义不同，报告里必须分开说。
        # 形如 {"kind": "...", "at": ts, "detail": {...}}
        self.gaps = []
        # 第 61 轮（C3）：折叠与回收的**累计审计量**。
        # gaps 会被折叠（本身有上限），所以"总共折叠过多少轮/多少条淘汰"
        # 必须单独用单调计数器保存，否则明细一折叠就查不到了。
        self.folded_rounds = 0
        self.folded_dropped = 0
        # 材料被回收（队列挤出）的次数——按事件作用域可见。
        self.evicted_materials = 0
        # 预算不足导致未能理解的次数。
        self.budget_gaps = 0
        # 第 63 轮：快系统侧检测被丢弃的次数（覆盖受损，事件作用域可见）。
        self.detection_drops = 0
        # 门控跳过的检测次数（静物/无变化时段，第 63 轮）。
        self.gated_skips = 0

    #: rounds / dropped 的保留上限（第 60 轮，线 C 有界保留）。
    #: 长事件可以持续很久，账目若无限增长，内存与落库 payload 都会无界膨胀。
    #: 超限时**保留最近 N 条**并在 gaps 里明确记一次折叠，绝不静默丢。
    MAX_ROUNDS = 64
    MAX_DROPPED = 256

    def _trim_lists(self):
        """超出上限时折叠最旧记录，并登记一次可审计的缺口。"""
        folded_rounds = 0
        if len(self.rounds) > self.MAX_ROUNDS:
            folded_rounds = len(self.rounds) - self.MAX_ROUNDS
            self.rounds = self.rounds[folded_rounds:]
            # 单调累计：明细会被折叠掉，但"总共折叠过多少"必须一直可查
            self.folded_rounds += folded_rounds
            self.gaps.append({"kind": "ledger_rounds_folded",
                              "round": None,
                              "at": None,
                              "detail": {"folded": folded_rounds,
                                         "limit": self.MAX_ROUNDS}})
        folded_dropped = 0
        if len(self.dropped) > self.MAX_DROPPED:
            folded_dropped = len(self.dropped) - self.MAX_DROPPED
            self.dropped = self.dropped[folded_dropped:]
            self.folded_dropped += folded_dropped
            self.gaps.append({"kind": "ledger_dropped_folded",
                              "round": None,
                              "at": None,
                              "detail": {"folded": folded_dropped,
                                         "limit": self.MAX_DROPPED}})
        return folded_rounds, folded_dropped

    def record(self, *, stage, report, kept_frames):
        """把一轮选材结果并入累计账目。"""
        if not report:
            return
        self.rounds.append({
            "stage": stage,
            "n_seen": report.get("n_seen"),
            "n_kept": report.get("n_kept"),
            "budget": report.get("budget"),
            "complete": report.get("complete"),
        })
        self.candidates += int(report.get("n_seen") or 0)
        self.kept = int(report.get("n_kept") or 0)
        if report.get("overwritten"):
            self.overwritten += int(report.get("overwritten_count") or 1)
        for item in report.get("dropped") or ():
            record = item.get("frame") or {}
            self.dropped.append({
                "reason": item.get("reason"),
                "frame_id": record.get("frame_id"),
                "observed_at": record.get("observed_at"),
                "replaced_by": (item.get("replaced_by") or {}).get("frame_id"),
                "round": len(self.rounds),
            })
        self.final = [{"frame_id": (item.get("frame_id")
                                   if isinstance(item, dict)
                                   else getattr(item, "frame_id", None)),
                       "reason": (item.get("reason")
                                  if isinstance(item, dict)
                                  else getattr(item, "reason", None))}
                      for item in (kept_frames or ())]
        # 第 60 轮（线 C）：账目也要有界——长事件可以持续很久，
        # rounds/dropped 无限增长会让内存与落库 payload 无界膨胀。
        # 超限时折叠最旧记录，并在 gaps 里明确记一次（不静默丢）。
        self._trim_lists()

    # ---- 第 56 轮：可从落库记录**恢复**（内存释放 ≠ 事件历史消失）----

    @classmethod
    def from_dict(cls, data):
        """从落库 payload 的 `selection` 段恢复累计账目。

        为什么需要：事件收口后账目会被释放（内存不随已完成事件数增长），
        但同一事件后续的 close / 迟到提交必须**接着**之前的累计，
        不能从 `dropped=[] complete=True` 重新开始——那等于把已发生的
        损失洗掉。落库记录就是事件历史的权威来源，恢复时只读它。

        坏数据（缺字段/类型不对）返回 None，由调用方如实标未知，不猜。
        """
        if not isinstance(data, dict):
            return None
        ledger = cls()
        rounds = data.get("rounds")
        ledger.rounds = [dict(r) for r in rounds if isinstance(r, dict)] \
            if isinstance(rounds, list) else []
        try:
            ledger.candidates = int(data.get("candidates") or 0)
        except (TypeError, ValueError):
            ledger.candidates = 0
        try:
            ledger.kept = int(data.get("kept") or 0)
        except (TypeError, ValueError):
            ledger.kept = 0
        dropped = data.get("dropped")
        ledger.dropped = [dict(d) for d in dropped if isinstance(d, dict)] \
            if isinstance(dropped, list) else []
        try:
            ledger.overwritten = int(data.get("overwritten") or 0)
        except (TypeError, ValueError):
            ledger.overwritten = 0
        final = data.get("final")
        ledger.final = [dict(f) for f in final if isinstance(f, dict)] \
            if isinstance(final, list) else []
        # 第 58 轮：损坏标记必须随恢复一起回来，否则后续成功会把它洗掉。
        damage = data.get("damage")
        ledger.damage = dict(damage) if isinstance(damage, dict) else None
        # 第 60 轮：覆盖缺口也要随恢复一起回来。
        gaps = data.get("gaps")
        ledger.gaps = [dict(g) for g in gaps if isinstance(g, dict)] \
            if isinstance(gaps, list) else []
        for field in ("folded_rounds", "folded_dropped", "evicted_materials",
                      "budget_gaps", "detection_drops", "gated_skips"):
            try:
                setattr(ledger, field, int(data.get(field) or 0))
            except (TypeError, ValueError):
                setattr(ledger, field, 0)
        return ledger

    def merge_from(self, other):
        """把另一份（恢复来的）账目并入本账目，**不重复累计**。

        去重键：(round 序号 + reason + frame_id + observed_at + replaced_by)。
        同一批记录被重复恢复/重复处理时，重复项不会被算两次。
        """
        if other is None:
            return self
        seen = {(d.get("round"), d.get("reason"), d.get("frame_id"),
                 d.get("observed_at"), d.get("replaced_by"))
                for d in self.dropped}
        for item in other.dropped:
            key = (item.get("round"), item.get("reason"), item.get("frame_id"),
                   item.get("observed_at"), item.get("replaced_by"))
            if key in seen:
                continue
            seen.add(key)
            self.dropped.append(dict(item))
        seen_rounds = {(r.get("stage"), r.get("n_seen"), r.get("n_kept"),
                        r.get("budget")) for r in self.rounds}
        for item in other.rounds:
            key = (item.get("stage"), item.get("n_seen"), item.get("n_kept"),
                   item.get("budget"))
            if key in seen_rounds:
                continue
            seen_rounds.add(key)
            self.rounds.append(dict(item))
        self.candidates = max(self.candidates, other.candidates)
        self.kept = max(self.kept, other.kept)
        self.overwritten = max(self.overwritten, other.overwritten)
        if other.final:
            self.final = list(other.final)
        # 第 58 轮：损坏标记只增不减（合并时保留任一侧的受损事实）。
        if getattr(other, "damage", None) and not self.damage:
            self.damage = dict(other.damage)
        # 第 60 轮：覆盖缺口同样只增不减，按 (kind, round, detail) 去重。
        # 第 61 轮（C3）：折叠类 gap 的 round 是 None，若按 (kind, round) 去重，
        # 多次折叠会被**合成一次**，折叠次数就被瞒掉了。
        # 只有带明确轮号的 gap 才按 (kind, round) 去重；无轮号的一律追加。
        if getattr(other, "gaps", None):
            seen = {(g.get("kind"), g.get("round")) for g in self.gaps
                    if g.get("round") is not None}
            for gap in other.gaps:
                if gap.get("round") is not None:
                    key = (gap.get("kind"), gap.get("round"))
                    if key in seen:
                        continue
                    seen.add(key)
                self.gaps.append(dict(gap))
        # 折叠累计量只增不减（可核查"曾经折叠过多少"，见 below）
        self.folded_rounds = max(self.folded_rounds,
                                 int(getattr(other, "folded_rounds", 0) or 0))
        self.folded_dropped = max(self.folded_dropped,
                                  int(getattr(other, "folded_dropped", 0) or 0))
        return self

    def snapshot_for_persist(self):
        """落库前的状态（与 as_dict 一致，仅语义更明确）。"""
        return self.as_dict()
    def as_dict(self):
        """落库用：累计损失 + 最终提交身份 + **自身可信度**。

        第 58 轮：`complete` 的判定必须同时看 `damage`——账目曾被判定
        「落库失败丢弃」时，即便后续理解成功、`dropped` 为空，也不能
        写成干净的 `complete=True`（那会看起来像从未丢过东西）。
        `complete` 只在「无候选淘汰 **且** 无自身损坏」时为 True。
        """
        return {"rounds": list(self.rounds),
                "candidates": self.candidates,
                "kept": self.kept,
                "dropped": list(self.dropped),
                "dropped_count": len(self.dropped),
                "overwritten": self.overwritten,
                # 只要历史上丢过东西、账目自身受损、或存在**覆盖缺口**，
                # 就不允许声称完整（第 60 轮加入 gaps）。
                "complete": ((not self.dropped) and self.damage is None
                             and not self.gaps),
                "damage": dict(self.damage) if self.damage else None,
                "gaps": list(self.gaps),
                "gap_count": len(self.gaps),
                # 第 61 轮（C3）：折叠/回收的累计审计量（明细折叠后仍可查）
                "folded_rounds": self.folded_rounds,
                "folded_dropped": self.folded_dropped,
                "evicted_materials": self.evicted_materials,
                "budget_gaps": self.budget_gaps,
                "detection_drops": self.detection_drops,
                "gated_skips": self.gated_skips,
                "final": list(self.final)}

def image_digest(frame):
    """图片内容散列（只用于**核对**，不作为身份）。

    第 53 轮：请求清单要能对上 provider 实际收到的图，就必须有内容散列。
    但它不能替代源帧身份——同一张图在不同事件里可能是不同来源。
    """
    if frame is None:
        return None
    try:
        import hashlib as _hashlib
        import numpy as _np
        array = _np.asarray(frame)
        return _hashlib.sha256(array.tobytes()).hexdigest()
    except Exception:  # noqa: BLE001
        return None


#: 匹配状态词表：区分"未知""未匹配""已确认无对象"。
MATCH_UNKNOWN = "unknown"          # 没有源帧身份，无法判定
MATCH_UNMATCHED = "unmatched"      # 有源帧身份，但没有对应观察
MATCH_NO_OBJECTS = "no_objects"    # 有对应观察，但观察里没有对象
MATCH_CONFIRMED = "confirmed"      # 有对应观察且含对象事实


def build_request_manifest(panorama_records, crop_entries=(), *,
                           upstream_records=()):
    """构建**最终请求清单**：逐项对应 provider 实际收到的图片。

    为什么不能直接复制 item["frame_facts"]：上游选材清单与最终请求清单
    不是一回事——末端重选会再裁一次，裁图会**替换**末位全景帧。
    用了裁图的请求若仍记为"全是原始全景"，请求与账目就对不上。

    每张最终图片记录：
      kind            原图(panorama) / 裁图(crop)
      index           在该次请求中的位置（0 基）
      sha256          实际送出的图片内容散列（核对用，非身份）
      frame_id        源帧身份（裁图记**父帧**身份）
      t_capture_ms    源帧采样时刻
      timestamp_kind  时间种类
      facts           该源帧的对象事实（没有则空，不借用邻帧）
      n_boxes         该源帧的框数
      observation_ids 该源帧对应观察
      match_status    见 MATCH_* 词表
      branch          分支标签（panorama / crop），供 prompt 逐帧标签
      parent_frame_id 裁图的父帧身份（仅 crop）
      region          裁图区域（仅 crop，归一化或像素，取调用方给的）

    upstream_records 是**上游选材清单**，单独保留，便于区分"选了什么"
    与"最终发了什么"。
    """
    def _image_shape(frame):
        """取图片 (height, width)；取不到返回 (None, None)。

        第 76 轮：落库图片的**尺寸**也要记——请求侧散列是解码像素散列，
        但它可能是**缩过**的副本（_fit_crop 按预算缩长边）。只记 sha 而不记
        尺寸，读库的人无法判断「两个 sha 对不上」到底是数据错还是缩图。
        """
        try:
            shape = getattr(frame, "shape", None)
            if shape is None or len(shape) < 2:
                return None, None
            return int(shape[0]), int(shape[1])
        except (TypeError, ValueError):
            return None, None

    def _record_entry(record, index, kind, *, parent=None, region=None,
                     crop_evidence=None):
        frame = getattr(record, "frame", None)
        facts = tuple(getattr(record, "facts", ()) or ())
        boxes = tuple(getattr(record, "boxes_px", ()) or ())
        status = getattr(record, "match_status", None)
        if status is None:
            # 记录没带匹配状态时按可判定程度推断，不硬说"已确认"
            if getattr(record, "frame_id", None) is None:
                status = MATCH_UNKNOWN
            elif not getattr(record, "observation_ids", ()):
                status = MATCH_UNMATCHED
            elif facts:
                status = MATCH_CONFIRMED
            else:
                status = MATCH_NO_OBJECTS
        entry = {
            "index": index,
            "kind": kind,
            "branch": "crop" if kind == "crop" else "panorama",
            "sha256": image_digest(frame),
            "width": _image_shape(frame)[1],
            "height": _image_shape(frame)[0],
            "frame_id": getattr(record, "frame_id", None),
            "t_capture_ms": (int(round(float(record.observed_at) * 1000.0))
                             if getattr(record, "observed_at", None) is not None
                             else None),
            "timestamp_kind": getattr(record, "timestamp_kind", None)
                              or "host_receive",
            "facts": list(facts),
            "n_boxes": len(boxes),
            "labels": list(getattr(record, "labels", ()) or ()),
            "observation_ids": list(getattr(record, "observation_ids", ()) or ()),
            "match_status": status,
            # 第 54 轮：匹配规则与最近距离一并落库，便于核对"凭什么算同帧"
            "match_rule": getattr(record, "match_rule", None),
            "match_delta_ms": getattr(record, "match_delta_ms", None),
            "match_n_seen": getattr(record, "match_n_seen", None),
            "parent_frame_id": None,
            "region": None,
        }
        if kind == "crop":
            # 第 76 轮：请求侧散列与证据表散列**基准不同**，必须逐个标明，
            # 否则读库的人会以为「两个 sha 对不上」= 数据错。
            #   request 侧 sha256  = 解码后像素字节（BGR8）
            #   evidence 表 sha256 = 落盘 JPEG 文件字节
            # 两者本就不同源；它们之间的正确关系是：
            #   sha256(解码(evidence 文件)) == request 侧 sha256
            # 本轮把这条关系写成字段，并给出 evidence 侧的 id 与散列。
            parent_record = parent if parent is not None else record
            entry["parent_frame_id"] = getattr(parent_record, "frame_id", None)
            entry["parent_t_capture_ms"] = (
                int(round(float(parent_record.observed_at) * 1000.0))
                if getattr(parent_record, "observed_at", None) is not None
                else None)
            entry["region"] = list(region) if region else None
            entry["region_coord_system"] = "xyxy_pixels_of_parent_frame"
            # 散列基准（第 76 轮）：两个 sha 不是同一把尺子，逐个说明。
            entry["sha256_basis"] = "decoded_pixels_bgr8"
            entry["evidence_id"] = crop_evidence.get("evidence_id")
            entry["evidence_sha256"] = crop_evidence.get("evidence_sha256")
            entry["evidence_sha256_basis"] = "stored_jpeg_file_bytes"
            # 第 76 轮：证据侧**编码前**像素散列。有了它，请求侧 sha256
            # 才是可核对而不是只能解释的（JPEG 有损，两者本就不会相等）。
            entry["evidence_pixel_sha256"] = crop_evidence.get(
                "evidence_pixel_sha256")
            entry["evidence_pixel_sha256_basis"] = "pre_encode_array_bgr8"
            entry["evidence_pixel_shape"] = crop_evidence.get(
                "evidence_pixel_shape")
        return entry

    final = []
    for index, record in enumerate(panorama_records or ()):
        final.append(_record_entry(record, index, "panorama"))
    offset = len(final)
    for position, crop in enumerate(crop_entries or ()):
        parent = crop.get("parent")
        region = crop.get("region")
        # 第 76 轮：把证据侧身份与散列一并带进请求清单，便于与 evidence 表
        # 逐个核对（两个 sha 的基准不同，见 _record_entry 里的说明）。
        crop_evidence = {"evidence_id": crop.get("evidence_id"),
                         "evidence_sha256": crop.get("evidence_sha256"),
                         "evidence_pixel_sha256": crop.get(
                             "evidence_pixel_sha256"),
                         "evidence_pixel_shape": crop.get(
                             "evidence_pixel_shape")}
        # 裁图的身份取父帧（它自己不是源帧，是从父帧裁出来的）
        frame = crop.get("image")
        if parent is not None:
            entry = _record_entry(parent, offset + position, "crop",
                                  parent=parent, region=region,
                                  crop_evidence=crop_evidence)
            entry["sha256"] = image_digest(frame)
            entry["width"], entry["height"] = (
                _image_shape(frame)[1], _image_shape(frame)[0])
        else:
            entry = {
                "index": offset + position, "kind": "crop", "branch": "crop",
                "sha256": image_digest(frame), "frame_id": None,
                "t_capture_ms": None, "timestamp_kind": None,
                "facts": [], "n_boxes": 0, "labels": [],
                "observation_ids": [], "match_status": MATCH_UNKNOWN,
                "parent_frame_id": None, "parent_t_capture_ms": None,
                "region": list(region) if region else None,
            }
        if crop.get("change_kind"):
            entry["change_kind"] = crop.get("change_kind")
        if crop.get("position_label"):
            entry["position_label"] = crop.get("position_label")
        if crop.get("novel_vs_anchor") is not None:
            entry["novel_vs_anchor"] = bool(crop.get("novel_vs_anchor"))
        final.append(entry)

    upstream = [
        {"index": index,
         "frame_id": getattr(record, "frame_id", None),
         "t_capture_ms": (int(round(float(record.observed_at) * 1000.0))
                          if getattr(record, "observed_at", None) is not None
                          else None),
         "reason": getattr(record, "reason", None),
         "facts": list(getattr(record, "facts", ()) or ()),
         "n_boxes": len(tuple(getattr(record, "boxes_px", ()) or ())),
         "sha256": image_digest(getattr(record, "frame", None))}
        for index, record in enumerate(upstream_records or ())
    ]
    return {"images": final,
            "upstream": upstream,
            "n_images": len(final),
            "n_panorama": sum(1 for e in final if e["kind"] == "panorama"),
            "n_crop": sum(1 for e in final if e["kind"] == "crop"),
            "complete": True}


def _box_iou_px(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def build_coverage_package(frame_records, *, budget=None, grid_config=None):
    """基于块级防致盲感知器把多帧序列打包为「真实全景底图 + 原分辨率变化局部特写」。

    - 绝不拼白底假图：每张裁图都直接源自原始帧，保证证据同源；
    - 静止重复帧直接跳过，不重复占用模型图片预算；
    - 全局均匀光照跳变刷新底图锚点（不生成虚假变化裁图）；
    - 超出裁剪预算时先降级裁图边长，再按优先级淘汰，并把未覆盖区域完整放入
      `dropped_regions` 供调用方写入 SelectionLedger 显式缺口账本。
    """
    records = [r for r in (frame_records or ())
               if getattr(r, "frame", None) is not None]
    if len(records) <= 1:
        return {
            "panorama_records": list(records),
            "crop_entries": [],
            "dropped_regions": [],
            "skipped_static_frames": 0,
            "deduped_regions": 0,
            "degraded": False,
            "regions_total": 0,
            "regions_covered": 0,
        }

    from .l1_change_grid import (
        ChangeGridConfig,
        ChangeGridDetector,
        crop_change_region,
    )

    raw_cfg = (dict(grid_config) if isinstance(grid_config, dict)
               else dict(getattr(budget, "compaction_cfg", None) or {}))
    allowed_cfg = {
        k: v for k, v in raw_cfg.items()
        if k in ("cell_size", "ssim_threshold", "pixel_diff_threshold",
                 "min_changed_pixels", "enable_staggered")
    }
    cfg = ChangeGridConfig(**allowed_cfg)
    detector = ChangeGridDetector(cfg)

    max_frames = max(1, int(getattr(budget, "max_frames", 3) or 3))
    panorama_records = [records[0]]
    detector.update(records[0].frame)
    detector.set_event_anchor(records[0].frame)

    skipped_static = 0
    deduped = 0
    candidates = []  # (score, frame_idx, rec, region)

    for idx, rec in enumerate(records[1:], start=1):
        cmap = detector.update(rec.frame)
        if cmap.is_global_illumination:
            if len(panorama_records) < max_frames:
                panorama_records.append(rec)
            detector.set_event_anchor(rec.frame)
            continue
        if not cmap.has_change:
            skipped_static += 1
            continue
        for region in cmap.regions:
            score = (
                (100.0 if region.novel_vs_anchor else 0.0)
                + (20.0 if region.change_kind in ("appeared", "disappeared") else 0.0)
                + float(region.peak_ssim_diff) * 100.0
                + float(region.peak_pixel_diff)
            )
            matched_idx = None
            for ci, (prev_score, prev_idx, _prev_rec, prev_reg) in enumerate(candidates):
                if (prev_reg.change_kind == region.change_kind
                        and _box_iou_px(prev_reg.box_px, region.box_px) >= 0.65):
                    matched_idx = ci
                    break
            if matched_idx is not None:
                deduped += 1
                if (score, idx) >= (candidates[matched_idx][0], candidates[matched_idx][1]):
                    candidates[matched_idx] = (score, idx, rec, region)
            else:
                candidates.append((score, idx, rec, region))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    crop_cap = max(1, int(getattr(budget, "max_change_crops", 4) or 4))
    full_side = int(getattr(budget, "crop_max_side", 512) or 512)
    degrade_side = int(getattr(budget, "degrade_crop_side", 256) or 256)
    degraded = len(candidates) > crop_cap
    effective_side = (min(full_side, degrade_side)
                      if (degraded and full_side > 0) else full_side)

    kept = candidates[:crop_cap]
    dropped = candidates[crop_cap:]

    crop_entries = []
    for _score, _idx, rec, region in kept:
        crop_bgr, meta = crop_change_region(
            rec.frame, region, max_side=effective_side)
        crop_entries.append({
            "image": crop_bgr,
            "parent": rec,
            "region": meta["region_px"],
            "region_norm": meta["region_norm"],
            "position_label": meta["position_label"],
            "change_kind": meta["change_kind"],
            "novel_vs_anchor": meta["novel_vs_anchor"],
            "kind": "change_crop",
            "meta": meta,
        })

    dropped_regions = [
        {
            "frame_id": getattr(rec, "frame_id", None),
            "observed_at": getattr(rec, "observed_at", None),
            "region_px": list(region.box_px),
            "region_norm": list(region.box_norm),
            "change_kind": region.change_kind,
            "peak_ssim_diff": round(float(region.peak_ssim_diff), 5),
            "peak_pixel_diff": round(float(region.peak_pixel_diff), 2),
            "reason": "change_region_budget_exceeded",
        }
        for _score, _idx, rec, region in dropped
    ]

    return {
        "panorama_records": panorama_records,
        "crop_entries": crop_entries,
        "dropped_regions": dropped_regions,
        "skipped_static_frames": skipped_static,
        "deduped_regions": deduped,
        "degraded": degraded,
        "regions_total": len(candidates),
        "regions_covered": len(kept),
    }


def render_coverage_prompt_note(package):
    """把覆盖打包结果渲染为给 L3 的简明中文说明；无裁图与跳过帧时返回空串。"""
    if not isinstance(package, dict):
        return ""
    crops = package.get("crop_entries") or ()
    panos = package.get("panorama_records") or ()
    skipped = int(package.get("skipped_static_frames") or 0)
    if not crops and skipped <= 0:
        return ""
    kind_labels = {
        "appeared": "新出现",
        "disappeared": "已消失",
        "changed": "有变化",
    }
    if not crops:
        return "（其余 %d 帧与底图相比无新变化，已跳过重复传输。）" % (skipped,)
    parts = []
    start_idx = len(panos) + 1
    for offset, crop in enumerate(crops):
        pos = crop.get("position_label") or "局部"
        kind = kind_labels.get(crop.get("change_kind"), "有变化")
        parts.append("图 %d：%s，%s" % (start_idx + offset, pos, kind))
    detail = "；".join(parts)
    if len(panos) == 1:
        lead = "图 1 为事件全景底图"
    else:
        lead = "前 %d 张为事件全景底图" % (len(panos),)
    return "（%s；其余 %d 张为后续帧原分辨率变化特写：%s。请结合底图与各处特写描述完整变化。）" % (
        lead, len(crops), detail)

#: 同帧匹配规则标识（落库可核对）。
MATCH_RULE_EXACT_MS = "exact_ms"

#: match_source_frame 的结果状态（与 MATCH_* 词表互补）。
MATCHED = "matched"
UNMATCHED = "unmatched"
UNKNOWN = "unknown"
NO_OBSERVATIONS = "no_observations"


def timestamp_key(value):
    """采样时刻的**唯一对应键**：毫秒整数。

    依据（可验证）：同一帧的多条目标观察由同一次采样产生，共享同一个
    now_s 值（convergence_detection 里 now_s = now_ms / 1000.0），
    因此它们在毫秒粒度上**完全相等**，不需要"±容差"这种猜测。
    相邻但不同的采样（哪怕只差 1ms）会得到不同的键，不会被当成同一帧。
    """
    if value is None:
        return None
    try:
        return int(round(float(value) * 1000.0))
    except (TypeError, ValueError):
        return None


#: 匹配规则标识（v2：相机+采集批次+批次内序号，时间不参与）。
MATCH_RULE_FRAME_SEQ = "exact_frame_seq"

#: 退化规则标识：任一侧没有 v2 身份时，只能退回 v1 毫秒键匹配。
#: 出现这个值就说明那一次匹配**仍在靠时间**，验收时不能当成 v2 已收口。
MATCH_RULE_FALLBACK_MS = "fallback_exact_ms"


def match_source_frame(observations, *, camera_id=None, run_id=None,
                       observed_at=None, capture_batch=None, frame_seq=None,
                       allow_v1_fallback=True):
    """**统一**源帧匹配：事实与框必须共用这一次结果。

    第 70 轮（条线 D）：生产匹配收到源帧身份 v2 ——
    **相机 + 采集批次 + 批次内序号**，时间退出唯一键。

    - 给了 capture_batch + frame_seq，且观察里带 frame_seq：按 v2 三元组
      严格相等匹配（rule=exact_frame_seq），**完全不看时间**；
    - v2 任一侧缺失（旧库观察、合成适配器、环里已挤出该帧）时才退回 v1
      毫秒键，并把 rule 标成 fallback_exact_ms —— 那是"仍在靠时间"的
      诚实标注，不是 v2 收口。

    为什么 v1 还留着：历史库与合成用例里没有采集序号，直接让它们
    unmatched 会把"没有身份"误报成"没有观察"。回退必须显式可见。

    为什么不再用"±20ms 邻近窗口"：容差匹配会把源帧之后的邻近观察算成同一帧，
    于是框、对象事实可能各自落进不同的邻近组（历史上两处容差还不同：0.02
    与 0.05），出现"事实来自一帧、框来自另一帧"的串用。

    返回 dict：
      status        matched / unmatched / no_observations / unknown
      observations  命中的观察列表（matched 时是该帧全部目标）
      delta_ms      最近一组观察与目标时刻的最小差（毫秒，便于审计）
      rule          规则标识（exact_frame_seq / fallback_exact_ms / exact_ms）
      n_seen        参与比较的观察条数
      target_ms     目标时刻毫秒键（v2 命中时为 None，时间不参与）
      target_key    v2 身份三元组（v1 命中时为 None）
    """
    if capture_batch is not None and frame_seq is not None:
        v2 = match_source_frame_v2(
            observations, camera_id=camera_id, capture_batch=capture_batch,
            frame_seq=frame_seq)
        if v2["status"] == NO_OBSERVATIONS:
            # 第 71 轮：**一条观察都没有**时，判定依据仍是 v2 身份
            # （相机+采集批次+序号）：结论是「这一帧没有观察」，不是
            # 「靠采样时刻没匹配上」。标 exact_frame_seq，避免落库退回
            # exact_ms 让读的人以为时间还在承担身份。
            return {"status": NO_OBSERVATIONS, "observations": [],
                    "delta_ms": None, "rule": MATCH_RULE_FRAME_SEQ,
                    "n_seen": 0,
                    "target_key": v2.get("target_key"),
                    "target_ms": None}
        if v2["status"] in (MATCHED, UNMATCHED) and v2.get("n_with_seq"):
            # 至少有一条观察真的带序号：此时 v2 的结论才是权威的。
            # 一条序号都没有 → unknown，落到下面显式回退 v1。
            return {"status": v2["status"], "observations": v2["observations"],
                    "delta_ms": None, "rule": MATCH_RULE_FRAME_SEQ,
                    "n_seen": v2["n_seen"],
                    "target_key": v2.get("target_key"),
                    "target_ms": None}
        if not allow_v1_fallback:
            return {"status": v2["status"], "observations": [],
                    "delta_ms": None, "rule": MATCH_RULE_FRAME_SEQ,
                    "n_seen": v2["n_seen"],
                    "target_key": v2.get("target_key"), "target_ms": None}

    result = {"status": UNKNOWN, "observations": [],
              "delta_ms": None,
              "rule": (MATCH_RULE_FALLBACK_MS if capture_batch is not None
                       or frame_seq is not None else MATCH_RULE_EXACT_MS),
              "n_seen": 0, "target_ms": timestamp_key(observed_at)}
    target_key = result["target_ms"]
    if target_key is None:
        # 没有源帧采样时刻：无法判定，不猜
        return result

    scoped = []
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        obs_camera = observation.get("camera_id")
        obs_run = observation.get("run_id")
        if camera_id is not None and obs_camera is not None \
                and str(obs_camera) != str(camera_id):
            continue
        if run_id is not None and obs_run is not None \
                and str(obs_run) != str(run_id):
            continue
        scoped.append(observation)
    result["n_seen"] = len(scoped)
    if not scoped:
        result["status"] = NO_OBSERVATIONS
        return result

    matched = []
    nearest = None
    for observation in scoped:
        key = timestamp_key(observation.get("observed_at"))
        if key is None:
            continue
        delta = abs(key - target_key)
        if delta == 0:
            matched.append(observation)
        if nearest is None or delta < nearest:
            nearest = delta
    result["delta_ms"] = nearest
    if matched:
        result["status"] = MATCHED
        result["observations"] = matched
    else:
        # 有观察，但没有一条属于这一帧：如实未匹配（含最近距离，便于审计）
        result["status"] = UNMATCHED
    return result
