"""observation.py —— 新运行时的原始观察契约（收敛设计 §4.3）。

Observation 是"某个时刻的原始输入"：来源身份、时间与证据身份。它是不可变
事实，不携带任何模型判断——kind 只声明原始信号的类型（帧差变化、运动、
对象、人工），绝不把 frame-difference 称为语义判断；语义判断只存在于
DescriptionVersion（阶段 2）。

身份稳定性（收敛设计 §4.3 "稳定 observation_id"）：有 frame_id 时，
observation_id 由（camera, run, frame, kind, sub, object_ref）派生；无 frame_id
时，观察时间（observed_at）必须进入身份，否则同一运行内不同时刻的真实观察会
碰撞并被幂等去重丢弃。payload 不进入身份——同一帧的 payload 修正不伪造新事实；
同一帧同类多区域/多人工标注由 sub 区分，object 观察的 object_ref 参与身份，
避免同一帧多个对象互相碰撞。

时间诚实（收敛设计 §7 时间口径）：time_kind 声明 observed_at 的来源。
host_receive=主机收到帧的时刻（实时流的可证口径，source.py stats 同名
约定）；source_capture=适配器显式证明的相机采集时刻。未证明采集时刻的
适配器禁止声明 source_capture。

录像文件分析使用媒体时钟：media_offset_s（帧在文件内的偏移）始终记录；
observed_at = 起点 + 偏移。起点可信（显式给定、或本系统分段录像文件名）
时标 media_attested；起点不可知时以分析开始时刻作锚点、标
media_relative——此时 observed_at 只用于排序与间隔，不代表真实发生时刻。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field

#: kind 白名单：change=帧差/画面变化，motion=运动区域，object=检测器对象，
#: manual=人工标注。新增 kind 必须先扩展本契约与投影器测试。
KINDS = ("change", "motion", "object", "manual")

#: 时间来源白名单（见模块 docstring 的诚实口径）。
TIME_KINDS = ("host_receive", "source_capture", "media_attested",
              "media_relative")

#: 媒体时钟类：observed_at 由"起点 + 文件内偏移"得出。
MEDIA_TIME_KINDS = ("media_attested", "media_relative")

#: 身份哈希算法版本前缀：派生规则变更时递增，避免新旧 id 混淆。
_ID_ALGO_VERSION = "obs-v2"


def observation_identity(camera_id, run_id, frame_id, kind, sub,
                         observed_at=None, object_ref=None):
    """由身份字段派生稳定 observation_id（与 payload 无关）。

    有 frame_id 时帧身份即源身份；无 frame_id 时必须提供有限正 observed_at，
    以时间参与身份，避免同运行不同时刻的观察碰撞。
    """
    if frame_id is None:
        if not isinstance(observed_at, (int, float)) or not math.isfinite(
                observed_at) or observed_at <= 0:
            raise ValueError("无 frame_id 的观察必须有有限正 observed_at")
        source_identity = ["time", float(observed_at)]
    else:
        source_identity = ["frame", frame_id]
    blob = json.dumps([_ID_ALGO_VERSION, camera_id, run_id, source_identity,
                       kind, sub, object_ref], ensure_ascii=False,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class Observation:
    """一条原始观察。字段为收敛设计 §4.3 的最小合同。

    build() 是生产构造入口（自动派生 id 并全量校验）；直接构造留给历史
    导入器等已有显式身份的路径，__post_init__ 同样全量校验。
    """

    observation_id: str
    camera_id: str
    run_id: str
    kind: str
    observed_at: float
    frame_id: str | None = None
    time_kind: str = "host_receive"
    payload: dict = field(default_factory=dict)
    evidence_refs: tuple = ()
    object_ref: str | None = None
    sub: int = 0
    media_offset_s: float | None = None

    def __post_init__(self):
        if not self.observation_id or not isinstance(self.observation_id, str):
            raise ValueError("observation_id 必须是非空字符串")
        if not self.camera_id or not self.run_id:
            raise ValueError("camera_id/run_id 必须非空")
        if self.kind not in KINDS:
            raise ValueError("kind 必须是 %s 之一: %r" % (KINDS, self.kind))
        if self.time_kind not in TIME_KINDS:
            raise ValueError("time_kind 必须是 %s 之一: %r"
                             % (TIME_KINDS, self.time_kind))
        if not isinstance(self.observed_at, (int, float)) or not math.isfinite(
                self.observed_at) or self.observed_at <= 0:
            raise ValueError("observed_at 必须是有限正数（epoch 秒）: %r"
                             % (self.observed_at,))
        if self.frame_id is not None and (
                not isinstance(self.frame_id, str) or not self.frame_id):
            raise ValueError("frame_id 必须是非空字符串或 None")
        if not isinstance(self.sub, int) or self.sub < 0:
            raise ValueError("sub 必须是非负整数（同帧同类多观察的序号）")
        if not isinstance(self.payload, dict):
            raise ValueError("payload 必须是 JSON 对象（dict）")
        # 构造期即验证可序列化：不把不可落库的观察放进系统。
        try:
            json.dumps(self.payload, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("payload 必须可 JSON 序列化: %s" % (exc,))
        for ref in self.evidence_refs:
            if not isinstance(ref, str) or not ref:
                raise ValueError("evidence_refs 每项必须是非空证据身份: %r"
                                 % (ref,))
        if self.object_ref is not None and not isinstance(self.object_ref, str):
            raise ValueError("object_ref 必须是字符串或 None")
        if self.media_offset_s is not None and (
                isinstance(self.media_offset_s, bool)
                or not isinstance(self.media_offset_s, (int, float))
                or not math.isfinite(self.media_offset_s)
                or self.media_offset_s < 0):
            raise ValueError("media_offset_s 必须是非负有限数或 None")
        if self.time_kind in MEDIA_TIME_KINDS and self.media_offset_s is None:
            raise ValueError("媒体时钟观察必须带 media_offset_s")

    @classmethod
    def build(cls, *, camera_id, run_id, kind, observed_at,
              frame_id=None, time_kind="host_receive", payload=None,
              evidence_refs=(), object_ref=None, sub=0,
              media_offset_s=None):
        """生产构造入口：派生稳定身份并全量校验。"""
        return cls(
            observation_id=observation_identity(
                camera_id, run_id, frame_id, kind, sub,
                observed_at=observed_at, object_ref=object_ref),
            camera_id=camera_id, run_id=run_id, kind=kind,
            observed_at=observed_at, frame_id=frame_id,
            time_kind=time_kind, payload=payload or {},
            evidence_refs=tuple(evidence_refs), object_ref=object_ref,
            sub=sub, media_offset_s=media_offset_s,
        )

    def payload_json(self):
        """payload 的规范 JSON（稳定键序，供存储/审计）。"""
        return json.dumps(self.payload, ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"))
