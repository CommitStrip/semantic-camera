"""vus_adapter.py —— VUS 观察适配与版本合同（收敛设计 §4.2 / 砖 3）。

边界：

- VUS 负责变化观察、关键帧和预算；本模块只把它们翻译为 Observation，
  不复制 SmartPipeline，也不把关键帧/运动伪造成语义事件；
- 适配器只依赖 vus 的公开对象：FrameSource + SmartPipeline；
- 固定提交 `af36fa4` 是接口合同的一部分：运行前校验源码身份，不符即拒绝；
- 时间诚实：实时源的 timestamp 是主机读帧时间，标 host_receive，绝不冒充
  相机采集时刻；
- 文件分析（媒体时钟）：时间 = 锚点 + 媒体偏移。锚点可信（显式给出或来自
  我们自己录像器的分段文件名）标 media_attested，否则锚点只是分析开始的
  墙钟，标 media_relative；媒体偏移始终另存（media_offset_s），不被改写。
"""

from __future__ import annotations

import inspect
import subprocess
import time
from pathlib import Path

from .observation import Observation

#: 已验证的 VUS 源码提交（收敛设计 §4.2 / 冻结记录）。
VUS_TESTED_COMMIT = "af36fa45655cc7f33f8fdb4b73ec8133e5aac418"


class VusContractError(RuntimeError):
    """VUS 缺失、版本不符或接口不兼容。"""


def _module_source_root(module):
    path = Path(inspect.getsourcefile(module) or "")
    if not path.is_file():
        raise VusContractError("无法定位 VUS 源码：%s" % (module,))
    return path.parent.parent


def vus_source_commit(module=None):
    """读取 VUS 检出 HEAD；非 git 检出返回 None（调用方决定是否拒绝）。"""
    if module is None:
        import vus
        module = vus
    root = _module_source_root(module)
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def verify_vus_contract(module=None, *, expected_commit=VUS_TESTED_COMMIT):
    """校验 VUS 身份与必需接口：开发态 git 提交，发行态随包清单。

    失败即拒绝启动，不回退 cv2 假适配，也不静默接受无身份来源。
    """
    if module is None:
        from .vus_runtime import ensure_vus_importable
        module, info = ensure_vus_importable(expected_commit)
        commit = info["commit"]
    else:
        commit = vus_source_commit(module)
        if commit is None:
            raise VusContractError(
                "VUS 不是 git 检出，无法证明源码身份（要求 %s）"
                % (expected_commit[:12],))
        if commit != expected_commit:
            raise VusContractError(
                "VUS 源码提交不符：实际 %s，要求 %s"
                % (commit[:12], expected_commit[:12]))
    from vus.smart_pipeline import SmartPipeline
    if not callable(getattr(SmartPipeline, "process_frame", None)):
        raise VusContractError("VUS SmartPipeline 缺少 process_frame")
    return {"commit": commit, "version": getattr(module, "__version__", None)}


def translate_vus_event(*, camera_id, run_id, event, frame_id, observed_at,
                        sub=0, time_kind="host_receive", media_offset_s=None):
    """单条 VUS 事件 → Observation 的纯映射（不依赖 VUS 运行环境）。

    未知类型、缺失时间直接拒绝；绝不把未知信号猜成语义。
    """
    etype = event.get("type")
    if etype in ("motion_start", "motion", "motion_end"):
        kind = "motion"
    elif etype == "keyframe":
        kind = "change"
    else:
        raise VusContractError("未知 VUS 事件类型: %r" % (etype,))
    if not isinstance(observed_at, (int, float)) or observed_at <= 0:
        raise VusContractError("VUS 观察时间必须映射为正数: %r" % (observed_at,))
    payload = {key: value for key, value in event.items() if key != "t"}
    payload["vus_event_type"] = etype
    return Observation.build(
        camera_id=camera_id, run_id=run_id, kind=kind,
        observed_at=float(observed_at), frame_id=frame_id,
        time_kind=time_kind, media_offset_s=media_offset_s, payload=payload,
        sub=sub)


#: 允许按相机覆盖的 VUS SmartPipeline 参数（与 VUS af36fa4 构造函数一致）。
VUS_TUNABLE_KEYS = {
    "fast_scale": (float, 0.05, 1.0),
    "motion_thresh": (int, 1, 255),
    "min_area_ratio": (float, 0.0, 1.0),
    "semantic_gate_ratio": (float, 0.0, 1.0),
    "motion_confirm_frames": (int, 1, 100),
    "motion_window": (int, 1, 100),
    "keyframe_interval_hz": (float, 0.01, 30.0),
    "keyframe_diff": (float, 0.0, 255.0),
    "phash_threshold": (int, 0, 64),
    "hist_threshold": (float, 0.0, 1.0),
    "dedup_threshold": (int, 0, 64),
}


def validate_pipeline_config(config):
    """校验按相机的 VUS 参数；None/空 → None（用 VUS 默认）。"""
    if not config:
        return None
    if not isinstance(config, dict):
        raise VusContractError("cameras[].vus 必须为对象")
    clean = {}
    for key, value in config.items():
        spec = VUS_TUNABLE_KEYS.get(key)
        if spec is None:
            raise VusContractError("cameras[].vus 含未知参数: %r" % (key,))
        kind, low, high = spec
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise VusContractError("cameras[].vus.%s 必须为数字" % (key,))
        if kind is int and int(value) != value:
            raise VusContractError("cameras[].vus.%s 必须为整数" % (key,))
        if not low <= value <= high:
            raise VusContractError("cameras[].vus.%s 超出范围 %s..%s"
                                   % (key, low, high))
        clean[key] = kind(value)
    return clean


class VusObservationAdapter:
    """把 VUS 流式事件翻译为 Observation（每条事件一条，不合并语义）。

    VUS 的 motion_start/motion/keyframe/motion_end 都是**原始观察信号**，
    这里逐条映射，绝不把 keyframe 解释成事件。
    """

    def __init__(self, *, camera_id, run_id, pipeline=None, source=None,
                 expected_commit=VUS_TESTED_COMMIT, clock=time.time,
                 pipeline_config=None, media_anchor=None,
                 media_time_kind=None):
        from .vus_runtime import ensure_vus_importable
        vus, _info = ensure_vus_importable(expected_commit)
        if source is None:
            raise VusContractError("VUS 适配器必须显式提供 FrameSource")
        if pipeline is None:
            from vus.smart_pipeline import SmartPipeline
            # VUS 默认参数是为讲座/长视频调的；监控场景（夜间噪点、树影、
            # 远处小目标）需按相机校准。只透传 VUS 认识的键，未知键拒绝，
            # 防止拼错的参数被静默忽略。
            pipeline = SmartPipeline(validate_pipeline_config(
                pipeline_config))
        self.camera_id = camera_id
        self.run_id = run_id
        self.source = source
        self.pipeline = pipeline
        self._clock = clock
        # 第 70 轮：**采集侧**分配的批次内递增源序号（v2 源帧身份的一部分）。
        # 它在读帧时立刻分配并随观察写进 payload，下游直接用这个值，
        # 不再按采样时刻事后编号（那样时间仍在履行唯一性）。
        self._frame_seq = 0
        #: 最近一次 read_frame() 的采集源序号（None = 该帧没有 v2 身份）。
        self.last_frame_seq = None
        self._source_anchor = None
        self._wall_anchor = None
        self._reanchors = 0
        self._prev_small_color = None
        # 媒体时钟（文件分析）：源时间戳是媒体偏移，观察时间 = 锚点 + 偏移。
        if (media_anchor is None) != (media_time_kind is None):
            raise VusContractError("媒体锚点与时间类型必须同时给出")
        if media_time_kind is not None and media_time_kind not in (
                "media_attested", "media_relative"):
            raise VusContractError("未知媒体时间类型: %r" % (media_time_kind,))
        self.media_anchor = (float(media_anchor)
                             if media_anchor is not None else None)
        self.media_time_kind = media_time_kind
        #: 文件读完（不是读失败）：分析模式据此结束运行。
        self.exhausted = False
        # 连接代次准入闸（第 12 轮）：重连后旧连接的迟到帧不得进入下游。
        # 默认每个适配器自己持有一个闸；同相机的多个适配器可显式共享。
        from .frame_generation import FrameGenerationGuard
        self._generation_guard = FrameGenerationGuard()
        self._guard_generation = int(getattr(source, "generation", 0) or 0)
        self._generation_guard.note_generation(self.camera_id,
                                               self._guard_generation)
        self._rejected_frames = 0

    @property
    def media_mode(self):
        return self.media_anchor is not None

    def _media_offset(self, source_ts):
        try:
            offset = float(source_ts)
        except (TypeError, ValueError):
            raise VusContractError("媒体时间戳无效: %r" % (source_ts,))
        if offset < 0 or offset != offset:
            raise VusContractError("媒体时间戳为负或非数: %r" % (source_ts,))
        return offset

    def _map_time(self, source_ts):
        """把 VUS 源时间轴映射为真实墙钟（保持间隔，文件 0 起点也合法）。

        文件回放快于实时时，媒体时间轴会跑到墙钟前面；此时必须重新锚定，
        否则观察时间会落在未来，落库时延出现负值（已实测复现）。重新锚定
        保留后续间隔，并计数供审计，绝不静默把时间钳到未来。
        """
        if not isinstance(source_ts, (int, float)):
            source_ts = 0.0
        now = float(self._clock())
        if self._source_anchor is None:
            self._source_anchor = float(source_ts)
            self._wall_anchor = now
        mapped = self._wall_anchor + (float(source_ts) - self._source_anchor)
        if mapped > now:
            self._source_anchor = float(source_ts)
            self._wall_anchor = now
            self._reanchors += 1
            mapped = now
        return mapped if mapped > 0 else now

    def read_frame(self):
        """读一帧并返回 (ok, frame_bgr, observations, mapped_ts)。

        检测需要原始帧；事件只需要观察。两条消费面共用同一帧与同一时间，
        避免各自再读一次流造成身份漂移。
        """
        ok, frame, timestamp = self.source.read()
        if not ok:
            if self.media_mode and getattr(self.source, "exhausted", False):
                self.exhausted = True
            # 读失败时如果连接已换过代（重连中/重连失败），把该相机标成
            # 失败态，期间不再接受任何帧——**不回退使用旧连接缓存帧**。
            guard = getattr(self, "_generation_guard", None)
            if guard is not None:
                try:
                    source_gen = int(getattr(self.source, "generation", 0) or 0)
                    if source_gen != self._guard_generation:
                        guard.mark_failed(self.camera_id)
                except Exception:  # noqa: BLE001
                    pass
            return False, None, [], None
        # 代次准入：换了代就先重新登记，然后判定这一帧是否属于当前代。
        generation = int(getattr(self.source, "generation", 0) or 0)
        guard = getattr(self, "_generation_guard", None)
        if guard is not None:
            if generation != self._guard_generation:
                guard.note_generation(self.camera_id, generation)
                self._guard_generation = generation
            if not guard.accept(self.camera_id, generation,
                                frame_seq=self._frame_seq):
                # 旧代次迟到帧 / 重复投递：消费掉但不进下游。
                self._rejected_frames = getattr(self, "_rejected_frames", 0) + 1
                return False, None, [], None
        events = list(self.pipeline.process_frame(frame, timestamp))
        if self.media_mode:
            frame_offset = self._media_offset(timestamp)
            mapped_ts = self.media_anchor + frame_offset
        else:
            mapped_ts = self._map_time(timestamp)
        # frame_id 带代次：跨重连的帧可区分（与上面的准入闸配合）。
        frame_id = "%s:%s:g%d:f%d" % (self.camera_id, self.run_id,
                                      generation, self._frame_seq)
        # 第 70 轮：采集序号在此**一次性**分配，并在下面写进每条观察的
        # payload（capture_batch / frame_seq）。同一帧的多条观察共享同一序号；
        # 序号由读帧顺序决定，与采样时刻无关。
        capture_seq = self._frame_seq
        self._frame_seq += 1
        self.last_frame_seq = capture_seq
        fast_size = getattr(self.pipeline, "fast_small_size", None)
        # 实时流首帧抑制 VUS 自举 keyframe，避免静态画面开机产生空白事件。
        if capture_seq == 0 and not self.media_mode:
            events = [
                ev for ev in events
                if not (isinstance(ev, dict) and ev.get("type") == "keyframe")
            ]
        # 极轻彩色通道兜底：仅在 VUS 未报运动时用降采样彩图检测等亮异色目标。
        try:
            import cv2
            import numpy as np
            from .l1_change_grid import fast_color_delta

            if isinstance(frame, np.ndarray) and frame.ndim == 3 and frame.shape[2] >= 3:
                fh, fw = frame.shape[:2]
                if fast_size and len(fast_size) == 2 and fast_size[0] and fast_size[1]:
                    # SmartPipeline.fast_small_size 为 (H, W)
                    sh, sw = int(fast_size[0]), int(fast_size[1])
                else:
                    scale = float(getattr(self.pipeline, "fast_scale", 0.25) or 0.25)
                    sw = max(16, int(round(fw * scale)))
                    sh = max(16, int(round(fh * scale)))
                small_color = cv2.resize(
                    frame[:, :, :3], (sw, sh), interpolation=cv2.INTER_AREA)
                has_motion = any(
                    isinstance(ev, dict) and ev.get("type") in (
                        "motion_start", "motion", "motion_end")
                    for ev in events
                )
                prev_small = self._prev_small_color
                if (not has_motion and prev_small is not None
                        and prev_small.shape == small_color.shape):
                    hit, ratio = fast_color_delta(
                        prev_small, small_color, thresh=25, min_area_ratio=0.003)
                    if hit and ratio < 0.55:
                        diff = cv2.absdiff(prev_small, small_color)
                        max_ch = np.maximum(
                            np.maximum(diff[:, :, 0], diff[:, :, 1]),
                            diff[:, :, 2])
                        ys, xs = np.nonzero(max_ch > 25)
                        if ys.size > 0:
                            x1, x2 = int(xs.min()), int(xs.max()) + 1
                            y1, y2 = int(ys.min()), int(ys.max()) + 1
                            bw = max(1, x2 - x1)
                            bh = max(1, y2 - y1)
                            events.append({
                                "type": "motion",
                                "t": timestamp,
                                "ratio": float(ratio),
                                "motion": float(ratio),
                                "boxes": [{
                                    "bbox": [x1, y1, bw, bh],
                                    "x": x1, "y": y1,
                                    "w": bw, "h": bh,
                                }],
                                "source": "color_delta",
                            })
                            fast_size = fast_size or (sh, sw)
                self._prev_small_color = small_color
        except Exception:  # noqa: BLE001
            pass
        observations = []
        counts = {}
        # 语义门控：把"有意义的运动"与"原地抖动/光线变化"分开。
        # 只在**运动类**事件上判：change 事件是画面级变化信号，仍按原样
        # 记录（它们不直接开车件），这里过滤的是会触发事件的那些。
        gate = getattr(self, "trajectory_gate", None)
        if gate is None:
            from .gate import TrajectoryGate
            gate = TrajectoryGate()
            self.trajectory_gate = gate
        gate_skips = []
        for event in events:
            # 运动事件先过语义门：整片亮度跳变、原地抖动不往下游送，
            # 否则列表会被树枝/窗帘/天光的噪声事件淹没。
            if isinstance(event, dict) and event.get("type") in (
                    "motion_start", "motion", "motion_end"):
                boxes = event.get("boxes") or ()
                try:
                    ratio = float(event.get("ratio") or 0.0)
                except (TypeError, ValueError):
                    ratio = 0.0
                gh, gw = (fast_size or (16, 16))
                meaningful, why = gate.judge(list(boxes), ratio,
                                             int(gw), int(gh))
                if not meaningful:
                    gate_skips.append(why)
                    continue
            if (isinstance(event, dict) and event.get("boxes")
                    and fast_size and "fast_size" not in event):
                # 运动框是 VUS 小图像素坐标；带上小图尺寸，下游才能把框换算
                # 成画面网格（误报学习按“变化发生在哪儿”比对情形）。
                event = dict(event)
                event["fast_size"] = [int(fast_size[0]), int(fast_size[1])]
            etype = event.get("type")
            kind = ("motion" if etype in
                    ("motion_start", "motion", "motion_end") else "change")
            sub = counts.get(kind, 0)
            counts[kind] = sub + 1
            # 第 70 轮：v2 身份字段随观察落库（payload 是观察自带的原始事实，
            # 不是下游另算的派生值）。
            if isinstance(event, dict):
                event = dict(event)
            else:
                event = {"type": str(event)}
            event.setdefault("capture_batch", self.run_id)
            event.setdefault("frame_seq", capture_seq)
            if self.media_mode:
                offset = self._media_offset(event.get("t", timestamp))
                observations.append(translate_vus_event(
                    camera_id=self.camera_id, run_id=self.run_id,
                    event=event, frame_id=frame_id,
                    observed_at=self.media_anchor + offset, sub=sub,
                    time_kind=self.media_time_kind, media_offset_s=offset))
                continue
            observations.append(translate_vus_event(
                camera_id=self.camera_id, run_id=self.run_id, event=event,
                frame_id=frame_id,
                observed_at=self._map_time(event.get("t", timestamp)),
                sub=sub))
        if gate_skips:
            # 只统计计数，不刷屏：排查时看得到"拦了多少、为什么拦"。
            self._gate_skipped = getattr(self, "_gate_skipped", 0) + len(gate_skips)
            self._gate_skip_reasons = gate_skips[-1]
        return True, frame, observations, mapped_ts

    def read(self):
        """兼容面：只返回 (ok, observations)。"""
        ok, _frame, observations, _ts = self.read_frame()
        return ok, observations

    def close(self):
        close = getattr(self.source, "close", None)
        if callable(close):
            close()
